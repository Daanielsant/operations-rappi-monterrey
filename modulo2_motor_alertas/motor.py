"""Motor de decisión: convierte el pronóstico por zona en alertas accionables.

Reglas (justificadas con el histórico en calibracion.py):
  1. Evalúa solo si se pronostica lluvia >= 1 mm/h en las próximas 3 horas.
  2. Proyecta el ratio: ratio base (zona, hora) x factor de la zona x ajuste por intensidad.
  3. Nivel de riesgo según ese ratio proyectado. Los cortes son el ratio promedio en horas
     pico de la tabla de rangos de lluvia del Módulo 1:
       BAJO     ratio <= 1.52          (sin lluvia)                 -> sin alerta
       MEDIO    1.52 < ratio <= 1.68   (hasta el nivel de llovizna)  -> alerta con aumento
       ALTO     1.68 < ratio <= 2.40   (hasta lluvia moderada)       -> alerta con aumento
       CRÍTICO  ratio > 2.40           (más que lluvia moderada)     -> alerta con aumento
  4. Aumento = pago normal de la zona y hora x % del nivel (MEDIO 14 %, ALTO 33 %, CRÍTICO 55 %).
     El % es la mediana de lo pagado con lluvia, sobre el pago normal, en el tramo de la gráfica
     P5 que llevó el ratio a ese resultado (calibracion.TRAMO_DE_AUMENTO_POR_NIVEL).
  5. Activa el incentivo 1 hora antes de la lluvia y lo mantiene hasta que termina (en el
     histórico, la primera hora sin lluvia ya tiene el ratio normal: x1.01).
  6. No repite la alerta del mismo evento salvo que el riesgo o el aumento suban.

Ejecutar desde la raíz del repo:
  python modulo2_motor_alertas/motor.py                               # pronóstico real
  python modulo2_motor_alertas/motor.py --alertas                      # próxima alerta de cada zona (7 días)
  python modulo2_motor_alertas/motor.py --zonas                        # 14 zonas numeradas, con y sin lluvia (7 días)
  python modulo2_motor_alertas/motor.py --zona 2                       # evalúa la zona nº 2 de esa lista
"""

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import pandas as pd

from calibracion import (UMBRAL_LLUVIA_MM, Calibracion, calibrar,
                         intensidad)
from registro import RUTA_BD, cargar_estado, conectar, historial, programadas, programar, registrar, vaciar
from clima import (HORAS_MAXIMAS, HORAS_PRONOSTICO, ZONA_HORARIA, ErrorClima, mensaje_error_clima,
                   pronostico_por_zona)

VENTANA_HORAS = 3               # horizonte de decisión: hora actual + 3 siguientes
ANTICIPACION_MIN = 60           # el incentivo se activa 1 h antes de la lluvia
ANTICIPACION_ENVIO_H = 3        # --alertas programa el envío 3 h antes de la lluvia (= la ventana)
HORAS_EXTRA_DESPUES = 0         # sin hora extra: al parar la lluvia el ratio vuelve a lo normal (x1.01)
# El incentivo se paga solo en las horas que lo necesitan (nivel MEDIO o más): si sigue lloviendo en
# hora valle y el ratio queda BAJO, se corta (pagar ahí sería el gasto ineficiente de P4).
MEMORIA_HORAS = 6               # memoria del agente: no repite la misma zona si la lluvia empieza a <= 6 h
                                # de una ya avisada (separa almuerzo 12-14 h de cena 19-21 h). Configurable.
OLVIDO_HORAS = 24               # eventos más viejos que esto (o que la memoria, si es mayor) se olvidan
SUBIDA_AUMENTO_PARA_REENVIAR = 5  # MXN

NIVELES = {"BAJO": 0, "MEDIO": 1, "ALTO": 2, "CRÍTICO": 3}
HORAS_EVENTOS = 168             # con --zonas / --zona se revisan los próximos 7 días
HORAS_PICO = {12, 13, 14, 19, 20, 21}


@dataclass
class Alerta:
    zona: str
    nivel: str
    inicio_lluvia: str
    fin_lluvia: str
    horas_hasta_lluvia: int
    precipitacion_mm: float
    intensidad: str             # rango de la lluvia en la hora crítica: moderada o fuerte
    probabilidad_pct: int
    hora_critica: str
    ratio_base: float
    ratio_proyectado: float
    pago_normal: int
    pago_recomendado: int
    activar_en_min: int
    mantener_hasta: str
    detalle_horas: list = field(default_factory=list)  # hora por hora dentro de la ventana


# Cortes del nivel = ratio promedio en horas pico de la tabla de rangos de lluvia (Módulo 1),
# usados como límite superior de cada nivel: sin lluvia 1.52 · llovizna 1.68 · moderada 2.40
CORTES_NIVEL = (("BAJO", 1.52), ("MEDIO", 1.68), ("ALTO", 2.40))


def nivel_por_ratio(ratio: float) -> str:
    """Nivel de riesgo según el ratio con lluvia (proyectado, después del factor).

    <= 1.52 BAJO (como un día sin lluvia: no alerta) · <= 1.68 MEDIO · <= 2.40 ALTO · > 2.40 CRÍTICO
    """
    for nivel, tope in CORTES_NIVEL:
        if ratio <= tope:
            return nivel
    return "CRÍTICO"


def sensibilidad_zona(zona: str, cal: Calibracion) -> dict:
    """Qué tanto le pega la lluvia a la zona comparada con la ciudad (factores del Módulo 1).

    alta: su factor es igual o mayor que el de la ciudad con lluvia fuerte (×1.83): una lluvia
    moderada le pega como una fuerte al resto. media: igual o mayor que el de la ciudad con lluvia
    moderada (×1.58). normal: por debajo. No cambia el nivel: lo explica.
    """
    factor = float(cal.factor_lluvia[zona])
    fuerte, moderada = cal.factor_intensidad["fuerte"], cal.factor_intensidad["moderada"]
    nivel = "alta" if factor >= fuerte else "media" if factor >= moderada else "normal"
    return {"nivel": nivel, "factor": round(factor, 2), "factor_ciudad": round(moderada, 2)}


def aumento_por_nivel(nivel: str, cal: Calibracion, pago_normal: float) -> int:
    """MXN extra por pedido: pago normal de la zona y hora x % del nivel (gráfica P5). BAJO: 0."""
    return round(pago_normal * cal.porcentaje_por_nivel.get(nivel, 0) / 100)


def detalle_ventana(zona: str, ventana: pd.DataFrame, cal: Calibracion) -> list[dict]:
    """Hora por hora de la ventana: lluvia, ratio sin y con lluvia, factor y aumento recomendado."""
    detalle = []
    for hora, mm in zip(ventana["hora"], ventana["precipitacion_max_mm"]):
        base = float(cal.ratio_base[(zona, hora.hour)])
        factor = (float(cal.factor_lluvia[zona]) * cal.ajuste_intensidad.get(intensidad(mm), 1.0)
                  if mm >= UMBRAL_LLUVIA_MM else 1.0)
        pago = round(float(cal.pago_normal[(zona, hora.hour)]))
        aumento = aumento_por_nivel(nivel_por_ratio(base * factor), cal, pago) if factor > 1.0 else 0
        detalle.append({"hora": f"{hora:%H:%M}", "tipo": "Pico" if hora.hour in HORAS_PICO else "Valle",
                        "lluvia_mm": round(float(mm), 1), "ratio_sin_lluvia": round(base, 2),
                        "factor": round(factor, 2), "ratio_con_lluvia": round(base * factor, 2),
                        "aumento_mxn": aumento, "pago_normal": pago})
    return detalle


def evaluar_zona(zona: str, pronostico_zona: pd.DataFrame, cal: Calibracion,
                 ahora: pd.Timestamp) -> Alerta | None:
    """Alerta de una zona, o None si no hay lluvia relevante o el riesgo es BAJO."""
    inicio_ventana = ahora.floor("h")
    ventana = pronostico_zona[(pronostico_zona["hora"] >= inicio_ventana) &
                              (pronostico_zona["hora"] <= inicio_ventana + pd.Timedelta(hours=VENTANA_HORAS))]
    lluvia = ventana[ventana["precipitacion_max_mm"] >= UMBRAL_LLUVIA_MM]
    if lluvia.empty:
        return None

    # ratio proyectado = ratio base (zona, hora) x factor de lluvia de la zona x ajuste por intensidad
    rangos = [intensidad(mm) for mm in lluvia["precipitacion_max_mm"]]
    factores = [float(cal.factor_lluvia[zona]) * cal.ajuste_intensidad.get(r, 1.0) for r in rangos]
    bases = [float(cal.ratio_base[(zona, h.hour)]) for h in lluvia["hora"]]
    proyectados = [b * f for b, f in zip(bases, factores)]
    i = max(range(len(proyectados)), key=proyectados.__getitem__)
    nivel = nivel_por_ratio(proyectados[i])
    if nivel == "BAJO":
        return None  # llueve, pero el ratio queda como en un día normal (p. ej. de madrugada)

    hora_critica = lluvia["hora"].iloc[i]
    pago_normal = round(float(cal.pago_normal[(zona, hora_critica.hour)]))
    aumento_alerta = aumento_por_nivel(nivel, cal, pago_normal)

    detalle = detalle_ventana(zona, ventana, cal)

    # Incentivo solo entre la primera y la última hora que lo necesitan; se activa 1 h antes.
    horas_pagadas = [h for h, d in zip(ventana["hora"], detalle) if d["aumento_mxn"] > 0]
    primera, ultima = min(horas_pagadas), max(horas_pagadas)
    activar = primera - pd.Timedelta(minutes=ANTICIPACION_MIN)
    for h, d in zip(ventana["hora"], detalle):
        if d["aumento_mxn"] > 0:
            d["incentivo"] = f"+{d['aumento_mxn']} MXN"
        elif h == activar.floor("h"):
            d["incentivo"] = "aviso, sin pago"
        elif primera < h < ultima:
            d["incentivo"] = "mantener"
        else:
            d["incentivo"] = "sin incentivo"

    inicio, fin = lluvia["hora"].min(), lluvia["hora"].max()
    return Alerta(
        zona=zona,
        nivel=nivel,
        inicio_lluvia=f"{inicio:%Y-%m-%d %H:%M}",
        fin_lluvia=f"{fin + pd.Timedelta(hours=1):%Y-%m-%d %H:%M}",
        horas_hasta_lluvia=max(0, int((inicio - inicio_ventana) / pd.Timedelta(hours=1))),
        precipitacion_mm=round(float(lluvia["precipitacion_max_mm"].max()), 1),
        intensidad=rangos[i],
        probabilidad_pct=int(lluvia["probabilidad_max_pct"].max()),
        hora_critica=f"{hora_critica:%H:%M}",
        ratio_base=round(bases[i], 2),
        ratio_proyectado=round(proyectados[i], 2),
        pago_normal=pago_normal,
        pago_recomendado=pago_normal + aumento_alerta,
        activar_en_min=max(0, int((activar - ahora) / pd.Timedelta(minutes=1))),
        mantener_hasta=f"{ultima + pd.Timedelta(hours=1 + HORAS_EXTRA_DESPUES):%H:%M}",
        detalle_horas=detalle,
    )


MAX_SECUNDARIAS = 3
SEPARADOR = "-" * 90  # separa cada bloque de la salida en consola


def evaluar(resumen: pd.DataFrame, cal: Calibracion, ahora: pd.Timestamp) -> tuple[list[Alerta], list[dict]]:
    """Devuelve (alertas ordenadas por riesgo, zonas secundarias a monitorear).

    Zonas secundarias: sin alerta todavía, pero con algo de lluvia en la ventana que, si subiera a
    1 mm/h, las llevaría a alerta (MEDIO o más). Se listan las 3 que quedarían con el ratio más alto,
    con la hora y la lluvia que las pone cerca.
    """
    alertas, potenciales = [], {}
    inicio_ventana = ahora.floor("h")
    fin_ventana = inicio_ventana + pd.Timedelta(hours=VENTANA_HORAS)
    for zona, filas in resumen.groupby("zona"):
        alerta = evaluar_zona(zona, filas, cal, ahora)
        if alerta:
            alertas.append(alerta)
            continue
        en_ventana = filas[(filas["hora"] >= inicio_ventana) & (filas["hora"] <= fin_ventana)]
        con_lluvia = en_ventana[en_ventana["precipitacion_max_mm"] > 0]
        if con_lluvia.empty:
            continue
        factor_1mm = float(cal.factor_lluvia[zona]) * cal.ajuste_intensidad.get("moderada", 1.0)
        ratio, hora, mm = max(((float(cal.ratio_base[(zona, h.hour)]) * factor_1mm, h, m)
                               for h, m in zip(con_lluvia["hora"], con_lluvia["precipitacion_max_mm"])),
                              key=lambda x: x[0])
        if nivel_por_ratio(ratio) != "BAJO":  # solo las que con 1 mm/h tendrían alerta
            potenciales[zona] = {"zona": zona, "hora": f"{hora:%H:%M}", "lluvia_mm": round(float(mm), 1),
                                 "ratio_con_1mm": round(ratio, 2), "nivel_con_1mm": nivel_por_ratio(ratio)}
    alertas.sort(key=lambda a: (NIVELES[a.nivel], a.ratio_proyectado), reverse=True)
    secundarias = sorted(potenciales.values(), key=lambda s: s["ratio_con_1mm"], reverse=True)[:MAX_SECUNDARIAS]
    return alertas, secundarias


# --- Deduplicación -------------------------------------------------------------------------

def filtrar_nuevas(alertas: list[Alerta], estado: dict, ahora: pd.Timestamp,
                   memoria_horas: int = MEMORIA_HORAS) -> tuple[list[Alerta], dict]:
    """Separa las alertas que hay que enviar y actualiza el estado (memoria del agente).

    Si ya se avisó a la misma zona por una lluvia que empieza a `memoria_horas` o menos de la
    nueva, no se repite: solo se reenvía si el nivel sube o el aumento sube 5 MXN o más.
    Los eventos de hace más de 24 h (o de la memoria, si es mayor) se olvidan.
    """
    limite = ahora - pd.Timedelta(hours=max(OLVIDO_HORAS, memoria_horas))
    estado = {zona: [e for e in eventos if pd.Timestamp(e["inicio_lluvia"]) >= limite]
              for zona, eventos in estado.items()}

    nuevas = []
    for alerta in alertas:
        inicio = pd.Timestamp(alerta.inicio_lluvia)
        eventos = estado.setdefault(alerta.zona, [])
        previo = next((e for e in eventos
                       if abs(pd.Timestamp(e["inicio_lluvia"]) - inicio) <= pd.Timedelta(hours=memoria_horas)),
                      None)
        if previo:
            subio_nivel = NIVELES[alerta.nivel] > NIVELES[previo["nivel"]]
            subio_aumento = alerta.pago_recomendado - previo["pago_recomendado"] >= SUBIDA_AUMENTO_PARA_REENVIAR
            if not (subio_nivel or subio_aumento):
                continue
            eventos.remove(previo)
        eventos.append({"inicio_lluvia": alerta.inicio_lluvia, "nivel": alerta.nivel,
                        "pago_recomendado": alerta.pago_recomendado})
        nuevas.append(alerta)
    return nuevas, {z: e for z, e in estado.items() if e}


# --- Salida --------------------------------------------------------------------------------

def lineas_secundarias(secundarias: list[dict]) -> list[str]:
    """Zonas sin alerta todavía, con la lluvia que las deja cerca y el nivel que tendrían con 1 mm/h."""
    if not secundarias:
        return ["Zonas secundarias a monitorear: ninguna"]
    return [f"Zonas secundarias a monitorear (sin alerta todavía; podrían alertar si la lluvia sube a "
            f"{UMBRAL_LLUVIA_MM:.0f} mm/h):"] + [
        f"  {s['zona']}: {s['lluvia_mm']} mm/h a las {s['hora']} → con {UMBRAL_LLUVIA_MM:.0f} mm/h sería "
        f"{s['nivel_con_1mm']} (ratio ~{s['ratio_con_1mm']})" for s in secundarias]


def formatear(alerta: Alerta, secundarias: list[dict], detalle: bool = True) -> str:
    cuando = "en la próxima hora" if alerta.horas_hasta_lluvia <= 1 else f"en las próximas {alerta.horas_hasta_lluvia} horas"
    accion = "de inmediato" if alerta.activar_en_min == 0 else f"en los próximos {alerta.activar_en_min} min"
    return "\n".join([
        f"Zona: {alerta.zona}",
        f"Precipitación esperada: {alerta.precipitacion_mm} mm/hr {cuando} "
        f"({alerta.inicio_lluvia[-5:]}-{alerta.fin_lluvia[-5:]}, probabilidad {alerta.probabilidad_pct} %)",
        f"Riesgo: {alerta.nivel} (ratio proyectado ~{alerta.ratio_proyectado} a las {alerta.hora_critica} basado en histórico; "
        f"sin lluvia ~{alerta.ratio_base}; lluvia {alerta.intensidad})",
        f"Acción recomendada: aumentar +{alerta.pago_recomendado - alerta.pago_normal} MXN por pedido "
        f"(earnings de {alerta.pago_normal} a {alerta.pago_recomendado} MXN) "
        f"{accion} y mantener hasta las {alerta.mantener_hasta}",
        *reparto_por_hora(alerta),
        *lineas_secundarias(secundarias),
    ] + (tabla_por_hora(alerta) if detalle else []))


def reparto_por_hora(alerta: Alerta) -> list[str]:
    """Cada hora de la ventana con su rango, el incentivo y el earnings total por pedido."""
    filas = ["Incentivo por hora:", f"  {'Hora':<13} {'Incentivo':<16} Earnings por pedido"]
    ultimo = 0  # en una hora "mantener" sigue el último incentivo pagado
    for d in alerta.detalle_horas:
        inicio = pd.Timestamp(f"2000-01-01 {d['hora']}")
        rango = f"{inicio:%H:%M}-{inicio + pd.Timedelta(hours=1):%H:%M}"
        pago = d.get("pago_normal", alerta.pago_normal)
        ultimo = d["aumento_mxn"] or ultimo
        extra = ultimo if d["incentivo"] == "mantener" else d["aumento_mxn"]
        etiqueta = f"mantener +{extra} MXN" if d["incentivo"] == "mantener" else d["incentivo"]
        total = f"{pago} + {extra} = {pago + extra} MXN" if extra > 0 else f"{pago} MXN"
        filas.append(f"  {rango:<13} {etiqueta:<16} {total}")
    if any(d["incentivo"] == "aviso, sin pago" for d in alerta.detalle_horas):
        filas.append("  Aviso: 1 h antes se avisa a los repartidores para que se conecten; el incentivo se paga "
                     "solo en las horas con +MXN.")
    return filas


def tabla_por_hora(alerta: Alerta) -> list[str]:
    """Detalle hora por hora de la ventana: muestra por qué la hora pico pesa más."""
    return tabla_de_detalle(alerta.detalle_horas)


HORAS_ALREDEDOR_TABLA = 2  # --zona: la tabla muestra 2 h antes y 2 h después de la lluvia de la zona


def tabla_de_zona(zona: str, nivel: str, hora_clave, ahora: pd.Timestamp,
                  resumen: pd.DataFrame, cal: Calibracion) -> str:
    """Tabla hora por hora de --zona: de 2 h antes a 2 h después de la lluvia (sin lluvia: la ventana actual)."""
    if hora_clave is not None:
        desde = hora_clave - pd.Timedelta(hours=HORAS_ALREDEDOR_TABLA)
        hasta = hora_clave + pd.Timedelta(hours=HORAS_ALREDEDOR_TABLA)
        rango = f"de {HORAS_ALREDEDOR_TABLA} h antes a {HORAS_ALREDEDOR_TABLA} h después de la lluvia de las {hora_clave:%H:%M}"
    else:
        desde, hasta, rango = ahora.floor("h"), ahora.floor("h") + pd.Timedelta(hours=VENTANA_HORAS), "ventana evaluada"
    filas = resumen[(resumen["zona"] == zona) & (resumen["hora"] >= desde) & (resumen["hora"] <= hasta)]
    tabla = tabla_de_detalle(detalle_ventana(zona, filas, cal))
    if not tabla:
        return ""
    return "\n".join([f"Detalle por hora de {zona} (riesgo {nivel}, {rango}):"] + tabla[2:])


def estado_ratio(ratio: float) -> str:
    """Estado del ratio con las reglas del caso (< 0.5, 0.9-1.2, > 1.8) y los tramos intermedios del Módulo 1."""
    if ratio < 0.5:
        return "Sobre-oferta"
    if ratio < 0.9:
        return "Baja demanda"
    if ratio <= 1.2:
        return "Saludable"
    if ratio <= 1.8:
        return "Riesgo de saturación"
    return "Saturación"


def tabla_de_detalle(detalle_horas: list[dict]) -> list[str]:
    if not detalle_horas:
        return []
    filas = ["", "Detalle por hora (misma zona, ventana evaluada):",
             f"  {'Hora':<6} {'Tipo':<7} {'Lluvia':>9} {'Ratio sin lluvia':>17}  {'Estado sin lluvia':<21} "
             f"{'Factor':>7} {'Ratio con lluvia':>17} {'Aumento recomendado':>20}"]
    for d in detalle_horas:
        aumento = f"+{d['aumento_mxn']} MXN" if d["aumento_mxn"] > 0 else "—"
        filas.append(f"  {d['hora']:<6} {d['tipo']:<7} {str(d['lluvia_mm']) + ' mm/h':>9} "
                     f"{d['ratio_sin_lluvia']:>17.2f}  {estado_ratio(d['ratio_sin_lluvia']):<21} "
                     f"{'×' + format(d['factor'], '.2f'):>7} {d['ratio_con_lluvia']:>17.2f} {aumento:>20}")
    filas.append("  Estado sin lluvia (reglas del caso): Sobre-oferta < 0.5 · Baja demanda 0.5-0.9 · Saludable 0.9-1.2 · "
                 "Riesgo de saturación 1.2-1.8 · Saturación > 1.8.")
    filas.append("  Factor: cuánto multiplica la lluvia el ratio (factor de la zona × ajuste por intensidad); "
                 f"×1.00 si llueve menos de {UMBRAL_LLUVIA_MM} mm/h.")
    return filas


# --- Lluvias reales próximas ----------------------------------------------------------------

def episodio_de_lluvia(filas: pd.DataFrame, hora: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Horas seguidas con lluvia (> 0 mm/h) alrededor de `hora`: devuelve (inicio, fin)."""
    llueve = filas.set_index("hora")["precipitacion_max_mm"] > 0
    inicio = fin = hora
    while llueve.get(inicio - pd.Timedelta(hours=1), False):
        inicio -= pd.Timedelta(hours=1)
    while llueve.get(fin + pd.Timedelta(hours=1), False):
        fin += pd.Timedelta(hours=1)
    return inicio, fin + pd.Timedelta(hours=1)


FRANJAS_PICO = (("Almuerzo", (12, 13, 14)), ("Cena", (19, 20, 21)))


def _franja_de(hora: pd.Timestamp) -> str | None:
    return next((nombre for nombre, horas in FRANJAS_PICO if hora.hour in horas), None)


def _fila_zona(zona: str, filas: pd.DataFrame, franja: str | None, hora_clave) -> dict:
    """Datos de una fila de la lista: episodio de lluvia, reparto pico/valle y lluvia más fuerte."""
    if hora_clave is None:
        return {"zona": zona, "franja": None, "mm_max": 0.0, "hora_clave": None, "hora_pico": None,
                "lluvia_desde": None, "lluvia_hasta": None, "horas_lluvia": 0, "horas_umbral": 0}
    desde, hasta = episodio_de_lluvia(filas, hora_clave)
    if franja in ("Almuerzo", "Cena"):
        # lluvia más fuerte dentro de la franja pico de ese día
        tramo = filas[(filas["hora"].dt.date == hora_clave.date()) &
                      (filas["hora"].map(_franja_de) == franja)]
    else:
        tramo = filas[(filas["hora"] >= desde) & (filas["hora"] < hasta)]
    mm = tramo["precipitacion_max_mm"]  # franja pico de ese día, o el episodio si es valle o llovizna
    return {"zona": zona, "franja": franja, "mm_max": round(float(mm.max()), 1),
            "hora_clave": hora_clave, "hora_pico": tramo.loc[mm.idxmax(), "hora"],
            "lluvia_desde": desde, "lluvia_hasta": hasta,
            "horas_lluvia": int((mm > 0).sum()), "horas_umbral": int((mm >= UMBRAL_LLUVIA_MM).sum())}


def zonas_a_evaluar(resumen: pd.DataFrame) -> list[dict]:
    """Lista numerada para elegir qué evaluar, priorizando la lluvia en hora pico.

    Hora clave: primera hora con >= 1 mm/h dentro de cada franja pico (almuerzo 12-14 h,
    cena 19-21 h); una zona con lluvia en las dos franjas aparece dos veces.
    Orden: franjas pico, luego lluvia >= 1 mm/h solo en valle, luego llovizna y al final sin lluvia.
    """
    pico, valle, llovizna, sin_lluvia = [], [], [], []
    for zona, filas in resumen.groupby("zona"):
        filas = filas.sort_values("hora").reset_index(drop=True)
        mm = filas["precipitacion_max_mm"]
        if mm.max() <= 0:
            sin_lluvia.append(_fila_zona(zona, filas, None, None))
            continue
        sobre_umbral = filas.loc[mm >= UMBRAL_LLUVIA_MM, "hora"]
        if sobre_umbral.empty:
            llovizna.append(_fila_zona(zona, filas, None, filas.loc[mm.idxmax(), "hora"]))
            continue
        vistas = set()
        for hora in sobre_umbral:
            franja = _franja_de(hora)
            if franja and (hora.date(), franja) not in vistas:
                vistas.add((hora.date(), franja))
                pico.append(_fila_zona(zona, filas, franja, hora))
        if not vistas:
            valle.append(_fila_zona(zona, filas, "Valle", sobre_umbral.iloc[0]))
    for grupo in (pico, valle, llovizna):
        grupo.sort(key=lambda z: (z["hora_clave"], -z["mm_max"]))
    sin_lluvia.sort(key=lambda z: z["zona"])
    zonas = pico + valle + llovizna + sin_lluvia
    for numero, z in enumerate(zonas, start=1):
        z["numero"] = numero
    return zonas


def ahora_para_zona(zona: dict, ahora_real: pd.Timestamp) -> pd.Timestamp:
    """Reloj para evaluar una zona: 1 h antes de su hora clave (o ahora, si ya pasó o no llueve)."""
    if zona["hora_clave"] is None:
        return ahora_real
    return max(zona["hora_clave"] - pd.Timedelta(minutes=ANTICIPACION_MIN), ahora_real)


def resultado_zona(zona: str, resumen: pd.DataFrame, cal: Calibracion, ahora: pd.Timestamp) -> str:
    """Una línea con el riesgo de la zona elegida en la ventana, con o sin lluvia."""
    inicio = ahora.floor("h")
    filas = resumen[(resumen["zona"] == zona) & (resumen["hora"] >= inicio) &
                    (resumen["hora"] <= inicio + pd.Timedelta(hours=VENTANA_HORAS))]
    if filas.empty:
        return f"Resultado para {zona}: sin pronóstico para la ventana evaluada."
    mm_max = round(float(filas["precipitacion_max_mm"].max()), 1)
    ratios = []
    for hora, mm in zip(filas["hora"], filas["precipitacion_max_mm"]):
        factor = (float(cal.factor_lluvia[zona]) * cal.ajuste_intensidad.get(intensidad(mm), 1.0)
                  if mm >= UMBRAL_LLUVIA_MM else 1.0)
        ratios.append((float(cal.ratio_base[(zona, hora.hour)]) * factor, hora))
    ratio, hora = max(ratios, key=lambda x: x[0])
    base = float(cal.ratio_base[(zona, hora.hour)])
    if mm_max < UMBRAL_LLUVIA_MM:
        lluvia = "sin lluvia" if mm_max <= 0 else f"solo llovizna de {mm_max} mm/h"
        return (f"Resultado para {zona}: sin alerta ({lluvia} en las próximas {VENTANA_HORAS} h; "
                f"ratio esperado ~{ratio:.2f} a las {hora:%H:%M}). No requiere acción, sin incentivo.")
    # Igual que la alerta: solo cuentan las horas con >= 1 mm/h (las demás no cambian el ratio).
    con_lluvia = filas[filas["precipitacion_max_mm"] >= UMBRAL_LLUVIA_MM]
    ratio, hora = max(((float(cal.ratio_base[(zona, h.hour)]) * float(cal.factor_lluvia[zona]) *
                        cal.ajuste_intensidad.get(intensidad(mm), 1.0), h)
                       for h, mm in zip(con_lluvia["hora"], con_lluvia["precipitacion_max_mm"])),
                      key=lambda x: x[0])
    base = float(cal.ratio_base[(zona, hora.hour)])
    nivel = nivel_por_ratio(ratio)
    titulo = f"Resultado para {zona}: {nivel}"
    if nivel == "BAJO":
        return (f"{titulo}, sin alerta: llueve {mm_max} mm/h pero el ratio proyectado ~{ratio:.2f} "
                f"queda como en un día sin lluvia.")
    pago = round(float(cal.pago_normal[(zona, hora.hour)]))
    aumento = aumento_por_nivel(nivel, cal, pago)
    return (f"{titulo} (ratio proyectado ~{ratio:.2f} a las {hora:%H:%M}, con lluvia de {mm_max} mm/h). "
            f"Aumento recomendado: +{aumento} MXN por pedido (de {pago} a {pago + aumento} MXN).")


DIAS = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


def fecha_corta(t: pd.Timestamp) -> str:
    return f"{DIAS[t.weekday()]} {t:%d-%m %H:%M}"


def rango_corto(desde: pd.Timestamp, hasta: pd.Timestamp) -> str:
    if hasta - desde <= pd.Timedelta(hours=24) and (hasta.date() == desde.date() or hasta.hour == 0):
        return f"{fecha_corta(desde)}-{hasta:%H:%M}"
    return f"{fecha_corta(desde)} a {fecha_corta(hasta)}"


def solo_zona_elegida(alertas: list[Alerta], zona: str) -> tuple[list[Alerta], list[str]]:
    """Separa la alerta de la zona elegida de las demás zonas con alerta en la misma ventana."""
    propias = [a for a in alertas if a.zona == zona]
    otras = [a.zona for a in alertas if a.zona != zona]
    return propias, otras


def imprimir_zonas(zonas: list[dict], horas: int, ahora_real: pd.Timestamp) -> None:
    print(f"Zonas a evaluar con el pronóstico de Open-Meteo (próximas {horas} horas)\n")
    print(f" {'Nº':>4}  {'Zona':<21} {'Franja':<10} {'Llueve':<24} {'Horas con lluvia en la franja':<31} "
          f"Lluvia más fuerte (hora)")
    for z in zonas:
        pico = f"{z['mm_max']} mm/h" + (f" ({fecha_corta(z['hora_pico'])})" if z["hora_pico"] is not None else "")
        llueve = rango_corto(z["lluvia_desde"], z["lluvia_hasta"]) if z["lluvia_desde"] is not None else "—"
        reparto = (f"{z['horas_lluvia']} h con lluvia ({z['horas_umbral']} h ≥ {UMBRAL_LLUVIA_MM:g} mm/h)"
                   if z["lluvia_desde"] is not None else "—")
        print(f" [{z['numero']:>2}]  {z['zona']:<21} {z['franja'] or '—':<10} {llueve:<24} {reparto:<31} {pico}")
    print(f"\nFranja: hora pico con lluvia de {UMBRAL_LLUVIA_MM} mm/h o más que se evalúa (Almuerzo 12-14 h, "
          f"Cena 19-21 h); Valle si solo llueve fuera de la hora pico.")
    print("Llueve: horas seguidas con lluvia en la zona (de inicio a fin).")
    print(f"Horas con lluvia en la franja: horas de esa franja con lluvia y, entre paréntesis, cuántas llegan a "
          f"{UMBRAL_LLUVIA_MM:g} mm/h (solo esas cambian el ratio; el resto es llovizna).")
    print("Lluvia más fuerte (hora): el máximo pronosticado en esa franja y la hora en que ocurre.")


def elegir_zona(zonas: list[dict]) -> dict | None:
    """Pide por teclado el número de la zona a evaluar (solo en una terminal interactiva)."""
    if not zonas or not sys.stdin.isatty():
        return None
    respuesta = input("\nNúmero de la zona a evaluar (Enter para salir): ").strip()
    if not respuesta:
        return None
    elegida = next((z for z in zonas if str(z["numero"]) == respuesta), None)
    if elegida is None:
        print(f"No existe la zona {respuesta}.")
    return elegida


def proximas_alertas(resumen: pd.DataFrame, cal: Calibracion,
                     ahora_real: pd.Timestamp) -> tuple[list[tuple], list[str]]:
    """Todas las lluvias que alertan en cada zona, en todo el pronóstico (valle y pico).

    Recorre las horas con lluvia >= 1 mm/h de cada zona en orden. Cada una se evalúa 1 h antes
    (igual que --zona); si alerta, cubre hasta el fin de esa lluvia y la siguiente lluvia de la
    zona se evalúa aparte (sin volver a contar las horas ya cubiertas).
    El envío se programa 3 h antes de la lluvia (o ahora, si falta menos), y el aviso de
    activación se cuenta desde ese envío.
    Devuelve ([(hora de envío, alerta, zonas secundarias)], zonas sin alerta).
    """
    desde = ahora_real.floor("h")
    encontradas, sin_alerta = [], []
    for zona, filas in resumen.groupby("zona"):
        horas = filas.loc[(filas["precipitacion_max_mm"] >= UMBRAL_LLUVIA_MM) & (filas["hora"] >= desde), "hora"]
        cubierto_hasta, propias = desde, []
        for hora in sorted(horas):
            if hora < cubierto_hasta:
                continue  # ya es parte de una alerta anterior de la zona
            # la lluvia ya cubierta no se vuelve a contar en la ventana de esta evaluación
            vista = resumen.copy()
            vista.loc[(vista["zona"] == zona) & (vista["hora"] < cubierto_hasta), "precipitacion_max_mm"] = 0.0
            evaluada = max(hora - pd.Timedelta(minutes=ANTICIPACION_MIN), ahora_real)
            alertas, secundarias = evaluar(vista, cal, evaluada)
            alerta = next((a for a in alertas if a.zona == zona), None)
            if alerta is None:
                continue
            envio = max(desde, hora - pd.Timedelta(hours=ANTICIPACION_ENVIO_H))
            activar = evaluada + pd.Timedelta(minutes=alerta.activar_en_min)
            alerta = replace(alerta, activar_en_min=max(0, int((activar - envio) / pd.Timedelta(minutes=1))))
            propias.append((envio, alerta, secundarias))
            cubierto_hasta = pd.Timestamp(alerta.fin_lluvia)
        encontradas += propias
        if not propias:
            sin_alerta.append(zona)
    encontradas.sort(key=lambda e: (e[0], -NIVELES[e[1].nivel], -e[1].ratio_proyectado))
    return encontradas, sorted(sin_alerta)


def nivel_de_lluvia(mm: float) -> str:
    """Nombre del rango de lluvia (tabla de rangos del Módulo 1)."""
    if mm <= 0:
        return "sin lluvia"
    if mm < UMBRAL_LLUVIA_MM:
        return "llovizna"
    return f"lluvia {intensidad(mm)}"


def imprimir_proximas_alertas(encontradas: list[tuple], sin_alerta: list[str], horas: int,
                              lluvia_max: dict[str, float] | None = None) -> None:
    print(f"Todas las lluvias que alertan en cada zona (Open-Meteo, próximas {horas} horas), en hora pico y valle. "
          f"Cada alerta queda programada para enviarse {ANTICIPACION_ENVIO_H} h antes de su lluvia "
          f"(tabla alertas_programadas de {RUTA_BD.name}).")
    for envio, alerta, secundarias in encontradas:
        print(SEPARADOR)
        print(f"Envío: {envio:%Y-%m-%d %H:%M}")
        print(formatear(alerta, secundarias, detalle=False))
    print(SEPARADOR)
    if not encontradas:
        print(f"Sin alertas: ninguna zona tiene lluvia de {UMBRAL_LLUVIA_MM} mm/h o más con el ratio por encima "
              f"de un pico normal sin lluvia en el pronóstico.")
    if sin_alerta:
        periodo = f"los próximos {horas // 24} días" if horas % 24 == 0 else f"las próximas {horas} horas"
        lluvia_max = lluvia_max or {}
        zonas = [f"{z} (máx {lluvia_max.get(z, 0.0):.1f} mm/h, {nivel_de_lluvia(lluvia_max.get(z, 0.0))})"
                 for z in sin_alerta]
        print(f"Zonas sin ninguna alerta en {periodo} (lluvia más fuerte pronosticada):")
        for linea in zonas:
            print(f"  {linea}")
        print(SEPARADOR)


def imprimir_historial(limite: int = 20) -> None:
    if not RUTA_BD.exists():
        print(f"Todavía no hay alertas registradas ({RUTA_BD.name} no existe).")
        return
    con = conectar(RUTA_BD)
    filas = historial(con, limite)
    futuras = programadas(con, limite)
    con.close()
    if futuras:
        print(f"Alertas programadas en {RUTA_BD.name} (se envían {ANTICIPACION_ENVIO_H} h antes de la lluvia):\n")
        print(f" {'Envío':<17} {'Zona':<21} {'Nivel':<8} {'Lluvia':<17} {'Activar':>7} {'Hasta':>6} "
              f"{'Aumento':>8} {'Pago':>12}")
        for f in futuras:
            print(f" {f['programada_para']:<17} {f['zona']:<21} {f['nivel']:<8} {f['inicio_lluvia']:<17} "
                  f"{f['activar_a']:>7} {f['mantener_hasta']:>6} {'+' + str(f['aumento_mxn']) + ' MXN':>8} "
                  f"{str(f['pago_normal']) + ' → ' + str(f['pago_recomendado']):>12}")
        print()
    if not filas:
        print(f"Alertas enviadas en {RUTA_BD.name}: ninguna todavía (las envía la corrida de cada hora, motor.py sin opciones).")
        return
    print(f"Últimas {len(filas)} alertas enviadas en {RUTA_BD.name} (la más reciente primero):\n")
    print(f" {'Enviada':<17} {'Zona':<21} {'Nivel':<8} {'Lluvia':<17} {'mm/h':>5} {'Ratio':>6} {'Aumento':>8} {'Pago':>12}")
    for f in filas:
        print(f" {f['enviada_en']:<17} {f['zona']:<21} {f['nivel']:<8} {f['inicio_lluvia']:<17} "
              f"{f['precipitacion_mm']:>5} {f['ratio_proyectado']:>6} {'+' + str(f['aumento_mxn']) + ' MXN':>8} "
              f"{str(f['pago_normal']) + ' → ' + str(f['pago_recomendado']):>12}")


# --- Ejecución -----------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Motor de alertas operacionales por lluvia.")
    parser.add_argument("--horas", type=int, default=None,
                        help=f"horas de pronóstico a consultar (por defecto {HORAS_PRONOSTICO}; "
                             f"{HORAS_EVENTOS} con --zonas o --zona)")
    parser.add_argument("--alertas", action="store_true",
                        help="muestra todas las lluvias que alertan en cada zona (7 días), ordenadas por hora de envío, "
                             "y las programa en alertas.db para enviarse 3 h antes")
    parser.add_argument("--zonas", "--eventos", dest="zonas", action="store_true",
                        help="lista las 14 zonas numeradas (con y sin lluvia) y permite elegir una para evaluarla")
    parser.add_argument("--zona", "--evento", dest="zona", type=int, default=None,
                        help="evalúa la zona con ese número (ver --zonas): 1 h antes de su lluvia, o ahora si no llueve")
    parser.add_argument("--reiniciar", action="store_true", help="vacía las tablas de alertas.db (enviadas y programadas) antes de correr")
    parser.add_argument("--historial", action="store_true", help="muestra las últimas alertas registradas en alertas.db")
    parser.add_argument("--json", action="store_true", help="imprime las alertas nuevas en JSON (para el Módulo 3)")
    parser.add_argument("--memoria-horas", type=int, default=MEMORIA_HORAS,
                        help=f"memoria del agente: no repite la misma zona si la lluvia empieza a esta cantidad de "
                             f"horas o menos de una ya avisada (por defecto {MEMORIA_HORAS})")
    args = parser.parse_args()

    if args.memoria_horas < 1:
        parser.error("--memoria-horas debe ser 1 o más")
    if args.reiniciar:  # antes que todo: vale con --alertas, --historial o --zona
        con = conectar(RUTA_BD)
        vaciar(con)  # vacía las tablas; no borra el archivo (la API puede estar usándolo)
        con.close()

    if args.historial:
        imprimir_historial()
        return

    usa_eventos = args.zonas or args.zona is not None
    if usa_eventos and args.alertas:
        parser.error("--alertas no se combina con --zonas ni --zona")
    horas = args.horas or (HORAS_EVENTOS if usa_eventos or args.alertas else HORAS_PRONOSTICO)
    if usa_eventos or args.alertas:
        horas = min(horas, HORAS_MAXIMAS)

    try:
        resumen, _ = pronostico_por_zona(horas)
    except ValueError as error:
        parser.error(str(error))
    except ErrorClima as error:
        print(mensaje_error_clima(error), file=sys.stderr)
        sys.exit(1)

    ahora_real = pd.Timestamp.now(tz=ZONA_HORARIA).tz_localize(None)
    ahora = ahora_real
    etiqueta = "Open-Meteo"

    if args.alertas:  # quedan programadas (tabla alertas_programadas), no cuentan como enviadas
        encontradas, sin_alerta = proximas_alertas(resumen, calibrar(), ahora_real)
        con = conectar(RUTA_BD)
        programar(con, [(envio, a) for envio, a, _ in encontradas], ahora_real)
        con.close()
        if args.json:
            print(json.dumps({"alertas": [{**asdict(a), "envio": f"{envio:%Y-%m-%d %H:%M}",
                                           "zonas_secundarias": sec} for envio, a, sec in encontradas],
                              "sin_alerta": sin_alerta}, ensure_ascii=False, indent=2))
        else:
            lluvia_max = resumen.groupby("zona")["precipitacion_max_mm"].max().to_dict()
            imprimir_proximas_alertas(encontradas, sin_alerta, horas, lluvia_max)
        return

    zona_elegida = None
    if usa_eventos:
        zonas = zonas_a_evaluar(resumen)
        if args.zona is not None:
            zona_elegida = next((z for z in zonas if z["numero"] == args.zona), None)
            if zona_elegida is None:
                parser.error(f"no existe la zona {args.zona}; hay {len(zonas)} (ver --zonas)")
        else:
            imprimir_zonas(zonas, horas, ahora_real)
            zona_elegida = elegir_zona(zonas)
            if zona_elegida is None:
                return
            print()
        ahora = ahora_para_zona(zona_elegida, ahora_real)
        etiqueta = (f"Open-Meteo, zona nº {zona_elegida['numero']} ({zona_elegida['zona']}" + (f", {zona_elegida['franja']}" if zona_elegida['franja'] else "") + "), "
                    f"evaluada como si fuera {fecha_corta(ahora)}")

    cal = calibrar()
    alertas, secundarias = evaluar(resumen, cal, ahora)
    otras_con_alerta = []
    if zona_elegida is not None:  # --zona solo revisa: muestra la zona elegida y no registra nada en alertas.db
        alertas, otras_con_alerta = solo_zona_elegida(alertas, zona_elegida["zona"])
        nuevas = alertas
    else:  # corrida real: se registran como enviadas las alertas que no se repiten
        con = conectar(RUTA_BD)
        memoria = args.memoria_horas
        nuevas, _ = filtrar_nuevas(alertas, cargar_estado(con, ahora, max(OLVIDO_HORAS, memoria)), ahora, memoria)
        registrar(con, nuevas, ahora, etiqueta)
        con.close()

    if args.json:
        print(json.dumps({"alertas": [asdict(a) for a in nuevas], "zonas_secundarias": secundarias},
                         ensure_ascii=False, indent=2))
        return

    print(f"Evaluado: {ahora:%Y-%m-%d %H:%M} | Fuente: {etiqueta} | Ventana: próximas {VENTANA_HORAS} horas")
    if zona_elegida is not None and not alertas:  # sin alerta: se explica por qué, con su tabla por hora
        print(SEPARADOR)
        texto = resultado_zona(zona_elegida["zona"], resumen, cal, ahora)
        print(texto)
        tabla = tabla_de_zona(zona_elegida["zona"], "BAJO" if ": BAJO" in texto else "sin alerta",
                              zona_elegida["hora_clave"], ahora, resumen, cal)
        if tabla:
            print("\n" + tabla)
    elif not alertas:
        print(SEPARADOR)
        print(f"Sin alertas: ninguna zona tiene lluvia de {UMBRAL_LLUVIA_MM} mm/h o más con el ratio por encima "
              f"de un pico normal sin lluvia en la ventana.")
        if secundarias:
            print("\n".join(lineas_secundarias(secundarias)))
    if zona_elegida is not None:  # --zona: solo la tabla hora por hora (el mensaje completo está en --alertas)
        for alerta in alertas:
            print(SEPARADOR)
            print(tabla_de_zona(alerta.zona, alerta.nivel, zona_elegida["hora_clave"], ahora, resumen, cal))
        print(SEPARADOR)
        return
    for alerta in nuevas:
        print(SEPARADOR)
        print(formatear(alerta, secundarias))
    repetidas = len(alertas) - len(nuevas)
    if repetidas or otras_con_alerta:
        print(SEPARADOR)
    if repetidas:
        print(f"{repetidas} alerta(s) ya enviada(s) para el mismo evento; no se repiten.")
    if otras_con_alerta:
        print(f"Otras zonas con alerta en esta misma ventana: {', '.join(otras_con_alerta)} "
              f"(elige su número en --zonas para ver su detalle).")
    print(SEPARADOR)

if __name__ == "__main__":
    main()
