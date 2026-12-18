"""Pruebas del mapeo de zonas y del armado de la tabla de clima (sin llamar a la API)."""

import sys
from pathlib import Path

import pandas as pd
from shapely.geometry import Point

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from clima import a_tabla, pronostico_por_zona, resumir_por_zona  # noqa: E402
from zonas import (  # noqa: E402
    Zona, cargar_zonas, puntos_de_consulta, reparar_poligono, zona_de_coordenada,
)

CUADRADO = "POLYGON ((0 0, 10 0, 10 10, 0 10, 0 0))"


def test_wkt_completo_no_se_marca_como_reparado():
    poligono, reparado = reparar_poligono(CUADRADO)
    assert not reparado
    assert poligono.area == 100


def test_wkt_truncado_se_cierra_y_contiene_el_centro():
    truncado = "POLYGON ((0 0, 10 0, 10 10, 0 10, 0"  # cortado a mitad de coordenada
    poligono, reparado = reparar_poligono(truncado, centro=Point(5, 5))
    assert reparado
    assert poligono.is_valid
    assert poligono.contains(Point(5, 5))


def test_wkt_truncado_usa_envolvente_si_el_cierre_deja_fuera_el_centro():
    # El cierre directo (8,2)->(0,0) deja el centro (7,4) afuera; la envolvente lo incluye.
    truncado = "POLYGON ((0 0, 10 0, 10 10, 8 2, 1"
    poligono, reparado = reparar_poligono(truncado, centro=Point(7, 4))
    assert reparado
    assert poligono.contains(Point(7, 4))


def test_las_14_zonas_cargan_validas_y_contienen_su_centro():
    zonas = cargar_zonas()
    info = pd.read_excel(Path(__file__).resolve().parents[2] / "data" / "rappi_delivery_case_data.xlsx",
                         sheet_name="ZONE_INFO").set_index("ZONE")
    assert len(zonas) == 14
    for zona in zonas:
        c = info.loc[zona.nombre]
        assert zona.poligono.is_valid, zona.nombre
        assert zona.poligono.contains(Point(c["LONGITUDE_CENTER"], c["LATITUDE_CENTER"])), zona.nombre
    assert {z.nombre for z in zonas if z.reparado} == {"Santiago", "Carretera Nacional"}


def test_todos_los_puntos_de_consulta_caen_en_su_propia_zona():
    zonas = cargar_zonas()
    for zona in zonas:
        puntos = puntos_de_consulta(zona)
        assert 1 <= len(puntos) <= 5
        for lat, lon in puntos:
            assert zona_de_coordenada(lat, lon, zonas) == zona.nombre


def test_coordenada_fuera_de_todas_las_zonas_devuelve_none():
    zonas = [Zona("A", reparar_poligono(CUADRADO)[0], False)]
    assert zona_de_coordenada(lat=50, lon=50, zonas=zonas) is None


def test_tabla_asigna_la_zona_pedida_aunque_la_celda_de_la_api_caiga_fuera():
    zonas = [Zona("A", reparar_poligono(CUADRADO)[0], False)]
    respuestas = [
        {"latitude": 5, "longitude": 5,  # celda dentro de A
         "hourly": {"time": ["2026-01-01T12:00"], "precipitation": [2.0], "precipitation_probability": [80]}},
        {"latitude": 50, "longitude": 50,  # celda fuera de todo
         "hourly": {"time": ["2026-01-01T12:00"], "precipitation": [None], "precipitation_probability": [None]}},
    ]
    detalle = a_tabla(respuestas, ["A", "A"], zonas)
    assert detalle["zona"].tolist() == ["A", "A"]
    assert detalle["celda_misma_zona"].tolist() == [True, False]
    assert detalle["precipitacion_mm"].tolist() == [2.0, 0.0]

    resumen = resumir_por_zona(detalle)
    assert resumen.loc[0, "precipitacion_max_mm"] == 2.0
    assert resumen.loc[0, "precipitacion_prom_mm"] == 1.0
    assert resumen.loc[0, "probabilidad_max_pct"] == 80
    assert resumen.loc[0, "puntos"] == 2


@pytest.mark.parametrize("horas", [0, 385])
def test_horas_fuera_de_rango_se_rechazan(horas):
    with pytest.raises(ValueError, match="--horas"):
        pronostico_por_zona(horas=horas)


# --- Falla de Open-Meteo: mensaje claro en lugar de un error técnico ---------------------

import requests  # noqa: E402

import clima  # noqa: E402
import motor  # noqa: E402


@pytest.fixture(autouse=True)
def sin_esperas(monkeypatch):
    """Los reintentos a Open-Meteo esperan entre intentos; en las pruebas no se espera."""
    esperas = []
    monkeypatch.setattr(clima.time, "sleep", esperas.append)
    return esperas


class RespuestaOk:
    def raise_for_status(self):
        pass

    def json(self):
        return {"hourly": {}}


class RespuestaError:
    def __init__(self, codigo):
        self.status_code = codigo

    def raise_for_status(self):
        raise requests.exceptions.HTTPError(response=self)


def _get_con_secuencia(monkeypatch, secuencia):
    """requests.get devuelve (o lanza) cada elemento de `secuencia` en orden; cuenta las llamadas."""
    llamadas = []

    def get(*args, **kwargs):
        llamadas.append(1)
        efecto = secuencia[min(len(llamadas), len(secuencia)) - 1]
        if isinstance(efecto, Exception):
            raise efecto
        return efecto
    monkeypatch.setattr(clima.requests, "get", get)
    return llamadas


@pytest.mark.parametrize("falla", [requests.exceptions.Timeout(), requests.exceptions.ConnectionError(),
                                   RespuestaError(503)])
def test_una_falla_pasajera_de_open_meteo_se_reintenta(monkeypatch, sin_esperas, falla):
    llamadas = _get_con_secuencia(monkeypatch, [falla, RespuestaOk()])
    assert clima.pedir_pronostico([(25.67, -100.31)]) == [{"hourly": {}}]
    assert len(llamadas) == 2 and sin_esperas == [clima.ESPERAS_REINTENTO[0]]


def test_si_open_meteo_sigue_fallando_se_rinde_tras_3_intentos(monkeypatch, sin_esperas):
    llamadas = _get_con_secuencia(monkeypatch, [requests.exceptions.Timeout()])
    with pytest.raises(clima.ErrorClima, match="no respondió en 15 segundos tras 3 intentos"):
        clima.pedir_pronostico([(25.67, -100.31)])
    assert len(llamadas) == 3 and sin_esperas == list(clima.ESPERAS_REINTENTO)


def test_un_error_de_la_peticion_no_se_reintenta(monkeypatch):
    llamadas = _get_con_secuencia(monkeypatch, [RespuestaError(400)])
    with pytest.raises(clima.ErrorClima, match="error 400"):
        clima.pedir_pronostico([(25.67, -100.31)])
    assert len(llamadas) == 1  # 4xx = la petición está mal: repetirla da lo mismo


@pytest.mark.parametrize("falla, motivo", [
    (requests.exceptions.Timeout(), "no respondió en 15 segundos"),
    (requests.exceptions.ConnectionError(), "no hay conexión"),
])
def test_falla_de_red_da_un_error_claro(monkeypatch, falla, motivo):
    def get_que_falla(*args, **kwargs):
        raise falla
    monkeypatch.setattr(clima.requests, "get", get_que_falla)
    with pytest.raises(clima.ErrorClima, match=motivo):
        clima.pedir_pronostico([(25.67, -100.31)])


def test_error_http_de_open_meteo_da_un_error_claro(monkeypatch):
    class Respuesta:
        status_code = 503

        def raise_for_status(self):
            raise requests.exceptions.HTTPError(response=self)
    monkeypatch.setattr(clima.requests, "get", lambda *a, **k: Respuesta())
    with pytest.raises(clima.ErrorClima, match="error 503"):
        clima.pedir_pronostico([(25.67, -100.31)])


def test_motor_sin_open_meteo_termina_con_mensaje_y_codigo_1(monkeypatch, capsys):
    def get_que_falla(*args, **kwargs):
        raise requests.exceptions.ConnectionError()
    monkeypatch.setattr(clima.requests, "get", get_que_falla)
    monkeypatch.setattr(sys, "argv", ["motor.py"])
    with pytest.raises(SystemExit) as salida:
        motor.main()
    assert salida.value.code == 1
    error = capsys.readouterr().err
    assert "No se pudo obtener el pronóstico de Open-Meteo" in error
