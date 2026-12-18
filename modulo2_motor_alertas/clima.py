"""Pronóstico horario de precipitación por zona usando Open-Meteo.

Flujo:
  1. Genera puntos de consulta dentro de cada polígono (zonas.py).
  2. Pide el pronóstico de todos los puntos en UNA sola llamada a Open-Meteo.
  3. Asigna cada respuesta a la zona del punto pedido (decidida con los polígonos).
  4. Resume por zona y hora: precipitación máxima y promedio, y probabilidad máxima.

Ejecutar desde la raíz del repo:
  python modulo2_motor_alertas/clima.py               # próximas 6 horas
  python modulo2_motor_alertas/clima.py --horas 120   # próximos 5 días
"""

import argparse
import sys
import time

import pandas as pd
import requests

from zonas import Zona, cargar_zonas, puntos_de_consulta, zona_de_coordenada

URL_OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
ZONA_HORARIA = "America/Monterrey"
HORAS_PRONOSTICO = 6
HORAS_MAXIMAS = 384  # Open-Meteo pronostica hasta 16 días
TIMEOUT_SEGUNDOS = 15
# Open-Meteo a veces tarda o responde 5xx por unos segundos: se reintenta 2 veces, esperando 2 s y 5 s.
ESPERAS_REINTENTO = (2, 5)

class ErrorClima(Exception):
    """Open-Meteo no devolvió el pronóstico (sin red, timeout o error del servicio)."""


def mensaje_error_clima(error: ErrorClima) -> str:
    return (f"No se pudo obtener el pronóstico de Open-Meteo: {error}.\n"
            "Revisa la conexión a internet y vuelve a intentar en unos minutos.")


class _FallaPasajera(Exception):
    """Falla que puede desaparecer al reintentar: timeout, sin conexión o error 5xx del servicio."""


def _pedir_una_vez(parametros: dict):
    try:
        respuesta = requests.get(URL_OPEN_METEO, params=parametros, timeout=TIMEOUT_SEGUNDOS)
        respuesta.raise_for_status()
        return respuesta.json()
    except requests.exceptions.Timeout as error:
        raise _FallaPasajera(f"el servicio no respondió en {TIMEOUT_SEGUNDOS} segundos") from error
    except requests.exceptions.ConnectionError as error:
        raise _FallaPasajera("no hay conexión con el servicio") from error
    except requests.exceptions.HTTPError as error:
        codigo = error.response.status_code
        if codigo >= 500:
            raise _FallaPasajera(f"el servicio respondió con error {codigo}") from error
        raise ErrorClima(f"el servicio respondió con error {codigo}") from error  # 4xx: no se reintenta
    except (requests.exceptions.RequestException, ValueError) as error:
        raise ErrorClima("la respuesta del servicio no se pudo leer") from error


def pedir_pronostico(puntos: list[tuple[float, float]], horas: int = HORAS_PRONOSTICO,
                     fecha: str | None = None) -> list[dict]:
    """Llama a Open-Meteo con varias coordenadas a la vez. Devuelve una respuesta por punto.

    Con `fecha` (AAAA-MM-DD) pide las 24 horas de ese día en vez de las próximas `horas`: para un
    día que ya pasó, Open-Meteo devuelve la lluvia que cayó (su análisis horario).
    """
    parametros = {
        "latitude": ",".join(str(lat) for lat, _ in puntos),
        "longitude": ",".join(str(lon) for _, lon in puntos),
        "hourly": "precipitation,precipitation_probability",
        "timezone": ZONA_HORARIA,
        **({"start_date": fecha, "end_date": fecha} if fecha else {"forecast_hours": horas}),
    }
    intentos = len(ESPERAS_REINTENTO) + 1
    for intento in range(intentos):
        try:
            datos = _pedir_una_vez(parametros)
            break
        except _FallaPasajera as falla:
            if intento == intentos - 1:  # último intento: se avisa cuántas veces se probó
                raise ErrorClima(f"{falla} tras {intentos} intentos") from falla.__cause__
            time.sleep(ESPERAS_REINTENTO[intento])
    # Con una sola coordenada la API devuelve un objeto; con varias, una lista.
    return datos if isinstance(datos, list) else [datos]


def a_tabla(respuestas: list[dict], zonas_solicitadas: list[str], zonas: list[Zona]) -> pd.DataFrame:
    """Convierte las respuestas en una tabla (zona, punto, hora, mm, probabilidad).

    La zona es la del punto pedido, que por construcción está dentro de su polígono.
    La API responde con la celda más cercana de su cuadrícula (~1-2 km); en zonas chicas
    el centro de esa celda puede caer en una zona vecina (p. ej. Independencia -> Centro).
    Por eso no se reasigna la zona con la coordenada de la API: se deja registrado en
    'celda_misma_zona' para poder auditarlo.
    """
    filas = []
    for i, (resp, zona) in enumerate(zip(respuestas, zonas_solicitadas)):
        zona_celda = zona_de_coordenada(resp["latitude"], resp["longitude"], zonas)
        horario = resp["hourly"]
        for hora, mm, prob in zip(horario["time"], horario["precipitation"],
                                  horario["precipitation_probability"]):
            filas.append({
                "zona": zona,
                "punto": i,
                "celda_misma_zona": zona_celda == zona,
                "lat_api": resp["latitude"],
                "lon_api": resp["longitude"],
                "hora": pd.Timestamp(hora),
                "precipitacion_mm": mm or 0.0,
                "probabilidad_pct": prob or 0,
            })
    return pd.DataFrame(filas)


def resumir_por_zona(detalle: pd.DataFrame) -> pd.DataFrame:
    """Una fila por zona y hora. Se usa el máximo para no subestimar la lluvia en ninguna parte de la zona."""
    return (detalle.groupby(["zona", "hora"], as_index=False)
            .agg(precipitacion_max_mm=("precipitacion_mm", "max"),
                 precipitacion_prom_mm=("precipitacion_mm", "mean"),
                 probabilidad_max_pct=("probabilidad_pct", "max"),
                 puntos=("punto", "nunique")))


def pronostico_por_zona(horas: int = HORAS_PRONOSTICO) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Punto de entrada: devuelve (resumen por zona y hora, detalle por punto)."""
    if not 1 <= horas <= HORAS_MAXIMAS:
        raise ValueError(f"--horas debe estar entre 1 y {HORAS_MAXIMAS}")

    return _consultar(horas=horas)


def lluvia_del_dia(fecha: str) -> pd.DataFrame:
    """Lluvia hora por hora de un día (AAAA-MM-DD) por zona: la que cayó, para el resumen diario."""
    resumen, _ = _consultar(fecha=fecha)
    return resumen


def _consultar(horas: int = HORAS_PRONOSTICO, fecha: str | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    zonas = cargar_zonas()
    puntos, zonas_solicitadas = [], []
    for zona in zonas:
        for punto in puntos_de_consulta(zona):
            puntos.append(punto)
            zonas_solicitadas.append(zona.nombre)

    respuestas = pedir_pronostico(puntos, horas, fecha)
    detalle = a_tabla(respuestas, zonas_solicitadas, zonas)
    return resumir_por_zona(detalle), detalle


def imprimir(resumen: pd.DataFrame, detalle: pd.DataFrame) -> None:
    """Hasta 12 horas: tabla hora por hora. Más horas: resumen por zona."""
    print("Fuente: Open-Meteo")
    print(f"Puntos consultados: {detalle['punto'].nunique()} en {resumen['zona'].nunique()} zonas "
          f"(celdas de la API dentro de su misma zona: "
          f"{detalle.drop_duplicates('punto')['celda_misma_zona'].sum()})")
    inicio, fin = resumen["hora"].min(), resumen["hora"].max()
    print(f"Periodo: {inicio:%Y-%m-%d %H:%M} a {fin:%Y-%m-%d %H:%M} (hora de Monterrey)\n")

    if resumen["hora"].nunique() <= 12:
        tabla = resumen.pivot(index="zona", columns="hora", values="precipitacion_max_mm")
        tabla.columns = [c.strftime("%H:%M") for c in tabla.columns]
        print("Precipitación máxima pronosticada por zona (mm/h):")
        print(tabla.to_string())
        return

    con_lluvia = resumen[resumen["precipitacion_max_mm"] > 0]
    por_zona = (resumen.groupby("zona")
                .agg(mm_max=("precipitacion_max_mm", "max"),
                     horas_con_lluvia=("precipitacion_max_mm", lambda s: int((s > 0).sum())))
                .sort_values("mm_max", ascending=False))
    primera = con_lluvia.groupby("zona")["hora"].min().dt.strftime("%Y-%m-%d %H:%M")
    por_zona["primera_hora_con_lluvia"] = primera.reindex(por_zona.index).fillna("-")
    print("Resumen por zona:")
    print(por_zona.to_string())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pronóstico horario de precipitación por zona.")
    parser.add_argument("--horas", type=int, default=HORAS_PRONOSTICO,
                        help=f"horas hacia adelante a consultar (1 a {HORAS_MAXIMAS}, por defecto {HORAS_PRONOSTICO})")
    args = parser.parse_args()
    try:
        resumen, detalle = pronostico_por_zona(args.horas)
    except ValueError as error:
        parser.error(str(error))
    except ErrorClima as error:
        print(mensaje_error_clima(error), file=sys.stderr)
        sys.exit(1)
    imprimir(resumen, detalle)
