"""Pruebas de la API del agente (pronóstico de prueba y base temporal: sin internet ni Telegram)."""

import sys
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

RAIZ = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(RAIZ / "modulo2_motor_alertas"), str(RAIZ / "modulo3_agente_telegram")]

import api  # noqa: E402
from zonas import cargar_zonas  # noqa: E402


def pronostico(lluvia: dict, inicio: str = "2026-12-17 11:00", horas: int = 36) -> pd.DataFrame:
    """lluvia: {zona: {(día, hora): mm}}; el resto de zonas sin lluvia."""
    filas = []
    for zona in (z.nombre for z in cargar_zonas()):
        for h in range(horas):
            hora = pd.Timestamp(inicio) + pd.Timedelta(hours=h)
            mm = lluvia.get(zona, {}).get((hora.day, hora.hour), 0.0)
            filas.append({"zona": zona, "hora": hora, "precipitacion_max_mm": mm, "precipitacion_prom_mm": mm,
                          "probabilidad_max_pct": 85 if mm > 0 else 5, "puntos": 1})
    return pd.DataFrame(filas)


SANTIAGO_CENA = {"Santiago": {(17, 19): 3.0}, "Centro": {(17, 19): 0.5}}


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    def preparar(lluvia=SANTIAGO_CENA, ahora="2026-12-17 11:00"):
        monkeypatch.setattr(api, "RUTA_BD", tmp_path / "alertas.db")
        monkeypatch.setattr(api, "pronostico_por_zona", lambda horas: (pronostico(lluvia), None))
        monkeypatch.setattr(api, "hora_monterrey", lambda: pd.Timestamp(ahora))
        return TestClient(api.app)
    return preparar


def test_demo_devuelve_la_proxima_alerta_lista_para_el_llm(cliente):
    r = cliente().get("/alertas", params={"modo": "demo"})
    assert r.status_code == 200
    [a] = r.json()["alertas"]
    assert (a["zona"], a["nivel"], a["envio"]) == ("Santiago", "CRÍTICO", "2026-12-17 16:00")
    assert a["aumento_mxn"] == a["pago_recomendado"] - a["pago_normal"] > 0
    assert (a["aviso"], a["pagar_desde"], a["pagar_hasta"]) == ("18:00", "19:00", "20:00")
    assert set(a["contexto_historico"]) == {"horas_similares", "pedidos_con_lluvia", "ratio_con_lluvia", "ratio_sin_lluvia",
                                            "pct_saturadas_con_lluvia", "pct_saturadas_sin_lluvia"}
    assert a["contexto_historico"]["horas_similares"] > 0
    assert isinstance(a["zonas_secundarias"], list)
    assert "Santiago" in a["mensaje_respaldo"] and f"{a['pago_normal']} → {a['pago_recomendado']} MXN" in a["mensaje_respaldo"]


def test_hora_solo_devuelve_lo_que_llueve_en_las_proximas_3_horas(cliente):
    assert cliente(ahora="2026-12-17 11:00").get("/alertas", params={"modo": "hora"}).json()["alertas"] == []
    [a] = cliente(ahora="2026-12-17 17:00").get("/alertas", params={"modo": "hora"}).json()["alertas"]
    assert a["zona"] == "Santiago"


def test_una_alerta_enviada_no_se_vuelve_a_entregar(cliente):
    c = cliente()
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    assert c.get("/alertas", params={"modo": "demo"}).json()["alertas"]  # consultar no la marca como enviada
    r = c.post("/alertas/enviadas", json={"alertas": [a]})
    assert r.status_code == 200 and r.json() == {"registradas": 1}
    assert c.get("/alertas", params={"modo": "demo"}).json()["alertas"] == []
    assert c.get("/alertas", params={"modo": "hora"}).json()["alertas"] == []


def test_la_corrida_de_cada_hora_programa_las_alertas_de_la_semana(cliente):
    c = cliente(ahora="2026-12-17 11:00")
    assert c.get("/alertas", params={"modo": "hora"}).json()["alertas"] == []  # todavía no vence
    con = api.conectar(api.RUTA_BD)
    [fila] = [dict(f) for f in con.execute("SELECT zona, programada_para FROM alertas_programadas")]
    assert fila == {"zona": "Santiago", "programada_para": "2026-12-17 16:00"}  # 3 h antes de la lluvia de las 19:00


def test_reloj_simulado_antes_del_envio_no_entrega_y_dice_cual_sigue(cliente):
    r = cliente().get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 15:00"}).json()
    assert (r["reloj"], r["alertas"]) == ("2026-12-17 15:00", [])
    assert r["proxima_programada"] == {"zona": "Santiago", "envio": "2026-12-17 16:00"}


def test_reloj_simulado_entrega_todas_las_que_ya_vencieron(cliente):
    lluvia = {**SANTIAGO_CENA, "San Pedro": {(17, 21): 3.0}}  # envíos: Santiago 16:00, San Pedro 18:00
    c = cliente(lluvia=lluvia)
    solo_santiago = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()
    assert [a["zona"] for a in solo_santiago["alertas"]] == ["Santiago"]
    ambas = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 18:00"}).json()
    assert {a["zona"] for a in ambas["alertas"]} == {"Santiago", "San Pedro"}
    assert ambas["proxima_programada"] is None


def test_reloj_simulado_vacio_salta_al_proximo_envio(cliente):
    r = cliente().get("/alertas", params={"modo": "demo", "ahora": ""}).json()
    assert r["reloj"] == "2026-12-17 16:00" and [a["zona"] for a in r["alertas"]] == ["Santiago"]


@pytest.mark.parametrize("params", [{"modo": "hora", "ahora": "2026-12-17 16:00"},
                                    {"modo": "demo", "ahora": "mañana"}])
def test_reloj_simulado_solo_en_demo_y_con_fecha_valida(cliente, params):
    assert cliente().get("/alertas", params=params).status_code == 422


def test_la_memoria_del_agente_se_configura_desde_n8n(cliente):
    c = cliente()
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    a["inicio_lluvia"] = "2026-12-17 15:00"  # ya se avisó a Santiago por una lluvia 4 h antes
    c.post("/alertas/enviadas", json={"alertas": [a]})
    assert c.get("/alertas", params={"modo": "demo"}).json()["alertas"] == []  # memoria de 6 h: no repite
    assert c.get("/alertas", params={"modo": "demo", "memoria_horas": 2}).json()["alertas"]
    assert c.get("/alertas", params={"modo": "demo", "memoria_horas": 0}).status_code == 422


def test_sin_lluvia_no_hay_alertas(cliente):
    assert cliente(lluvia={}).get("/alertas", params={"modo": "demo"}).json()["alertas"] == []


def test_modo_invalido_responde_422(cliente):
    assert cliente().get("/alertas", params={"modo": "otro"}).status_code == 422


def test_si_open_meteo_falla_responde_503_con_el_motivo(cliente, monkeypatch):
    c = cliente()
    def falla(horas):
        raise api.ErrorClima("sin conexión")
    monkeypatch.setattr(api, "pronostico_por_zona", falla)
    r = c.get("/alertas", params={"modo": "hora"})
    assert r.status_code == 503 and r.json()["detail"]


def test_datos_llm_trae_los_datos_listos_para_leer(cliente):
    # Santiago: lluvia hoy a las 19:00 (CRÍTICO); el reloj marca las 11:00
    [a] = cliente().get("/alertas", params={"modo": "demo"}).json()["alertas"]
    d = a["datos_llm"]
    assert (d["zona"], d["nivel"], d["dia"], d["lluvia_desde"], d["lluvia_hasta"]) == (
        "Santiago", "CRÍTICO", "hoy", "19:00", "20:00")
    assert (d["pago_normal"], d["pago_recomendado"], d["aumento_mxn"]) == (
        a["pago_normal"], a["pago_recomendado"], a["pago_recomendado"] - a["pago_normal"])
    assert (d["aviso"], d["pagar_desde"], d["pagar_hasta"]) == ("18:00", "19:00", "20:00")
    assert d["pedidos_por_repartidor_con_lluvia"] == round(a["ratio_proyectado"], 1)
    assert d["pedidos_por_repartidor_normal"] == round(a["ratio_base"], 1)
    assert d["probabilidad_baja"] is False  # 85 %
    assert set(d["historico"]) == {"horas_similares", "pct_saturadas_con_lluvia", "pct_saturadas_sin_lluvia"}
    assert "detalle_horas" not in d and "mensaje_respaldo" not in d


def test_dia_de_la_lluvia_en_palabras(cliente):
    # el mensaje se redacta a la hora de envío (18-12 16:00, 3 h antes): para quien lo lee es "hoy"
    [a] = cliente(lluvia={"Santiago": {(18, 19): 3.0}}).get("/alertas", params={"modo": "demo"}).json()["alertas"]
    assert a["datos_llm"]["dia"] == "hoy"
    hoy = pd.Timestamp("2026-12-17 16:00")
    assert api.dia_en_palabras(pd.Timestamp("2026-12-18 01:00"), hoy) == "mañana"
    assert api.dia_en_palabras(pd.Timestamp("2026-12-20 13:00"), hoy) == "el dom 20-12"


def test_mensaje_de_respaldo_es_corto_y_empieza_por_la_accion(cliente):
    [a] = cliente().get("/alertas", params={"modo": "demo"}).json()["alertas"]
    # recomendación numerada por franja (pico o valle) con earnings y aviso; al final, las zonas a vigilar
    lineas = a["mensaje_respaldo"].splitlines()
    assert lineas[:6] == [
        "<b>CRÍTICO · Santiago · jue 17-12</b>",
        "",
        "Recomendamos lo siguiente para la operación de Rappi en la zona:",
        "",
        f"Para la franja de las 19:00 a 20:00 que es hora <b>PICO</b> (probabilidad de lluvia 85 %), subir el earnings <b>+{a['aumento_mxn']} MXN</b> "
        f"({a['pago_normal']} → {a['pago_recomendado']} MXN). Avisar a las 18:00.",
        ""]
    assert lineas[6].startswith("<b>Vigilar:</b> ") and len(lineas) == 7


def test_probabilidad_baja_agrega_un_aviso(cliente, monkeypatch):
    c = cliente()
    original = api.pronostico_por_zona
    def baja(horas):
        r, _ = original(horas)
        r["probabilidad_max_pct"] = 10
        return r, None
    monkeypatch.setattr(api, "pronostico_por_zona", baja)
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    assert a["datos_llm"]["probabilidad_baja"] is True
    assert "hora <b>PICO</b> (probabilidad de lluvia 10 %)" in a["mensaje_respaldo"]


def test_vigilar_agrupa_las_zonas_por_nivel():
    d = {"zonas_secundarias": [{"zona": "A", "nivel_con_1mm": "CRÍTICO"}, {"zona": "B", "nivel_con_1mm": "ALTO"},
                               {"zona": "C", "nivel_con_1mm": "CRÍTICO"}]}
    assert api.texto_vigilar(d["zonas_secundarias"]) == "A y C → CRÍTICO; B → ALTO"
    assert api.texto_vigilar([]) == ""


def test_sin_saturacion_historica_no_se_menciona_marzo():
    d = {"zona": "Z", "nivel": "MEDIO", "dia": "hoy", "lluvia_desde": "10:00", "lluvia_hasta": "11:00", "franja": "valle", "fecha": "jue 17-12",
         "precipitacion_mm": 1.1, "probabilidad_pct": 60, "probabilidad_baja": False, "pago_normal": 55,
         "pago_recomendado": 63, "aumento_mxn": 8, "aviso": "09:00", "pagar_desde": "10:00", "pagar_hasta": "11:00",
         "pedidos_por_repartidor_normal": 1.1, "pedidos_por_repartidor_con_lluvia": 1.6,
         "historico": {"horas_similares": 4, "pct_saturadas_con_lluvia": 0, "pct_saturadas_sin_lluvia": 0},
         "sensibilidad": {"nivel": "normal", "factor": 1.4, "factor_ciudad": 1.6,
                          "frase": "con lluvia se satura igual que el resto de la ciudad"},
         "vigilar": ""}
    texto = api.mensaje_respaldo(d)
    assert "marzo" not in texto and "Vigilar" not in texto and "Zona:" not in texto
    assert texto.splitlines()[-1] == ("Para la franja de las 10:00 a 11:00 que es hora <b>VALLE</b> (probabilidad de lluvia 60 %), subir el earnings "
                                      "<b>+8 MXN</b> (55 → 63 MXN). Avisar a las 09:00.")
    assert api.mensaje_respaldo({**d, "zona": "A<B"}).startswith("<b>MEDIO · A&lt;B · jue 17-12</b>")  # HTML seguro


@pytest.fixture
def sin_mapa_base(monkeypatch):
    import mapa
    monkeypatch.setattr(mapa, "agregar_fondo", lambda ax: None)  # sin internet: solo polígonos


def test_cada_alerta_trae_la_url_de_su_mapa(cliente, sin_mapa_base):
    c = cliente()
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    assert a["url_mapa"].startswith("http://testserver/mapa?") and "zona=Santiago" in a["url_mapa"]
    r = c.get(a["url_mapa"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n" and len(r.content) > 10_000


def test_mapa_de_zona_inexistente_responde_404(cliente, sin_mapa_base):
    assert cliente().get("/mapa", params={"zona": "Narnia", "nivel": "ALTO"}).status_code == 404


def _enviar_alertas_del_dia(c, monkeypatch, observada: dict, cierre: str = "2026-12-17 23:30") -> dict:
    """Envía cada alerta a su hora (11:00 y 16:00) y pide el resumen al cierre con la lluvia que cayó."""
    for reloj in ("2026-12-17 11:00", "2026-12-17 16:00"):
        alertas = c.get("/alertas", params={"modo": "demo", "ahora": reloj}).json()["alertas"]
        c.post("/alertas/enviadas", json={"alertas": alertas})
    monkeypatch.setattr(api, "hora_monterrey", lambda: pd.Timestamp(cierre))
    monkeypatch.setattr(api, "lluvia_del_dia", lambda fecha: pronostico(observada, inicio=f"{fecha} 00:00", horas=24))
    return c.get("/resumen-diario", params={"fecha": "2026-12-17"}).json()


def test_resumen_diario_compara_lo_proyectado_con_la_lluvia_que_cayo(cliente, monkeypatch):
    c = cliente(lluvia={**SANTIAGO_CENA, "San Pedro": {(17, 13): 3.0}})
    r = _enviar_alertas_del_dia(c, monkeypatch, observada={"Santiago": {(17, 19): 3.0}, "La Fe": {(17, 20): 3.0}})
    por_zona = {a["zona"]: a for a in r["alertas"]}
    assert set(por_zona) == {"Santiago", "San Pedro"}
    assert por_zona["Santiago"]["resultado"] == "se cumplió"
    assert por_zona["Santiago"]["lluvia_observada_mm"] == 3.0
    assert por_zona["Santiago"]["nivel_observado"] == por_zona["Santiago"]["nivel"]
    assert por_zona["San Pedro"]["resultado"] == "llovió menos"
    assert (por_zona["San Pedro"]["lluvia_observada_mm"], por_zona["San Pedro"]["nivel_observado"]) == (0.0, "BAJO")
    [sin] = r["sin_alerta"]
    assert (sin["zona"], sin["hora"], sin["lluvia_mm"]) == ("La Fe", "20:00", 3.0) and sin["nivel"] != "BAJO"
    m = r["mensaje"]
    # el earnings pagado vs el que pedía la lluvia que cayó (misma regla del motor)
    stgo, sp = por_zona["Santiago"], por_zona["San Pedro"]
    assert (stgo["cobertura"], stgo["aumento_necesario_mxn"]) == ("cubrió", stgo["aumento_mxn"])
    assert (sp["cobertura"], sp["aumento_necesario_mxn"]) == ("sobró", 0)
    assert m.startswith("<b>RESUMEN · jue 17-12</b>\n2 alertas · acertadas 1 · casi no llovió 1\n")
    assert (f"<b>Santiago</b> (CRÍTICO): acertó · el earnings cubrió la demanda (+{stgo['aumento_mxn']} MXN)"
            in m)
    assert f"<b>San Pedro</b> (ALTO): casi no llovió · sobraron +{sp['aumento_mxn']} MXN" in m
    assert "sin aviso" not in m.lower()  # el mensaje solo habla de las alertas enviadas
    assert "ratio" not in m.lower() and "mm/h" not in m and "pedidos/repartidor" not in m
    assert "demanda estimada con el histórico" in m


def test_resumen_de_un_dia_que_aun_no_termina_queda_pendiente(cliente, monkeypatch):
    c = cliente()
    r = _enviar_alertas_del_dia(c, monkeypatch, observada={}, cierre="2026-12-17 12:00")
    [a] = r["alertas"]
    assert (a["zona"], a["resultado"]) == ("Santiago", "pendiente")  # la lluvia es a las 19:00
    assert "<b>Santiago</b> (CRÍTICO): la lluvia de las 19:00 aún no llega" in r["mensaje"]


def test_resumen_sin_eventos_lo_dice_en_una_linea(cliente, monkeypatch):
    monkeypatch.setattr(api, "lluvia_del_dia", lambda fecha: pronostico({}, inicio=f"{fecha} 00:00", horas=24))
    r = cliente(ahora="2026-12-18 07:00").get("/resumen-diario").json()  # sin fecha: el día anterior completo
    assert (r["fecha"], r["alertas"], r["sin_alerta"]) == ("2026-12-17", [], [])
    assert "Sin alertas ni lluvias que afectaran la operación" in r["mensaje"]


def test_resumen_con_fecha_invalida_responde_422(cliente):
    assert cliente().get("/resumen-diario", params={"fecha": "ayer"}).status_code == 422


def test_el_mensaje_y_el_mapa_muestran_la_sensibilidad_de_la_zona(cliente, sin_mapa_base):
    c = cliente()
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    assert a["datos_llm"]["sensibilidad"] == {  # Santiago: los números quedan para justificar, el texto es simple
        "nivel": "alta", "factor": 2.46, "factor_ciudad": 1.58,
        "frase": "muy sensible a la lluvia, se satura mucho más rápido que el resto de la ciudad"}
    assert "×" not in a["mensaje_respaldo"]
    assert "sensibilidad=alta" in a["url_mapa"]
    r = c.get(a["url_mapa"].replace("http://testserver", ""))
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"


def test_el_mapa_nombra_todas_las_zonas(monkeypatch):
    import mapa
    nombres = []
    monkeypatch.setattr(mapa, "agregar_fondo", lambda ax: None)
    original = mapa.plt.Axes.annotate
    monkeypatch.setattr(mapa.plt.Axes, "annotate",
                        lambda self, texto, *args, **kw: nombres.append(texto) or original(self, texto, *args, **kw))
    mapa.dibujar_mapa("Santiago", "CRÍTICO", ["Centro"], "Lluvia hoy", sensibilidad="alta")
    assert len(nombres) == 14 and "Santiago" in nombres and "Guadalupe" in nombres


def test_no_se_envia_una_alerta_cuya_lluvia_ya_termino(cliente):
    # Santiago llueve el 17-12 de 19:00 a 20:00: con el reloj en el 18-12 ya no tiene sentido avisar
    r = cliente().get("/alertas", params={"modo": "demo", "ahora": "2026-12-18 10:00"}).json()
    assert r["alertas"] == []


def test_un_evento_ya_registrado_nunca_se_reenvia_aunque_pase_la_memoria(cliente):
    c = cliente()
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    c.post("/alertas/enviadas", json={"alertas": [a]})
    item = (pd.Timestamp(a["envio"]), api.Alerta(**{k: v for k, v in a.items() if k in api.CAMPOS_ALERTA}), [])
    # dos días después la memoria de 24 h ya lo olvidó, pero el historial lo tiene: no se repite
    assert api.sin_repetir([item], pd.Timestamp("2026-12-19 18:00")) == []
    mas_grave = (item[0], api.replace(item[1], nivel="CRÍTICO" if a["nivel"] != "CRÍTICO" else a["nivel"]), [])
    if a["nivel"] != "CRÍTICO":  # solo una subida de nivel vuelve a salir
        assert api.sin_repetir([mas_grave], pd.Timestamp("2026-12-19 18:00")) == [mas_grave]


def test_registrar_dos_veces_la_misma_alerta_no_la_duplica(cliente):
    c = cliente()
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    assert c.post("/alertas/enviadas", json={"alertas": [a]}).json() == {"registradas": 1}
    assert c.post("/alertas/enviadas", json={"alertas": [a]}).json() == {"registradas": 0}
    con = api.conectar(api.RUTA_BD)
    assert con.execute("SELECT COUNT(*) FROM alertas").fetchone()[0] == 1


def test_no_se_envia_una_alerta_cuyo_pago_ya_termino_aunque_siga_lloviendo(cliente):
    # San Pedro llueve de 14:00 a 17:00, pero el incentivo solo se paga hasta `mantener_hasta`:
    # con el reloj en ese momento la acción ya venció y avisar no sirve (caso real del 20-12 a las 17:00)
    c = cliente(lluvia={"San Pedro": {(17, h): 3.0 for h in (14, 15, 16)}})
    [a] = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 11:00"}).json()["alertas"]
    assert a["zona"] == "San Pedro" and a["fin_lluvia"] > f"2026-12-17 {a['mantener_hasta']}"
    tarde = c.get("/alertas", params={"modo": "demo", "ahora": f"2026-12-17 {a['mantener_hasta']}"}).json()
    assert tarde["alertas"] == []


def test_si_open_meteo_falla_el_resumen_sale_igual_sin_la_comparacion(cliente, monkeypatch):
    c = cliente()
    alertas = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()["alertas"]
    c.post("/alertas/enviadas", json={"alertas": alertas})  # Santiago, CRÍTICO, lluvia 19:00

    def falla(fecha):
        raise api.ErrorClima("el servicio no respondió en 15 segundos tras 3 intentos")
    monkeypatch.setattr(api, "lluvia_del_dia", falla)
    monkeypatch.setattr(api, "hora_monterrey", lambda: pd.Timestamp("2026-12-18 07:00"))
    r = c.get("/resumen-diario")
    assert r.status_code == 200  # el resumen sale igual, con lo que hay en alertas.db
    d = r.json()
    assert d["comparado_con_lluvia_real"] is False and d["sin_alerta"] == []
    [a] = d["alertas"]
    assert (a["zona"], a["resultado"]) == ("Santiago", "sin comparar")
    m = d["mensaje"]
    assert m.startswith("<b>RESUMEN · jue 17-12</b>\n1 alerta enviada")
    assert f"<b>Santiago</b> (CRÍTICO): lluvia 19:00 · se pagaron +{a['aumento_mxn']} MXN" in m
    assert "No se pudo comparar con la lluvia real" in m and "se cumplió" not in m


def test_si_open_meteo_falla_y_no_hubo_alertas_no_afirma_que_no_llovio(cliente, monkeypatch):
    def falla(fecha):
        raise api.ErrorClima("sin conexión")
    monkeypatch.setattr(api, "lluvia_del_dia", falla)
    m = cliente(ahora="2026-12-18 07:00").get("/resumen-diario").json()["mensaje"]
    assert "Sin alertas enviadas." in m and "No se pudo comparar con la lluvia real" in m
    assert "Sin alertas ni lluvias" not in m


def test_resumen_con_fecha_y_hora_simula_el_reloj_y_resume_el_dia_anterior(cliente, monkeypatch):
    # demo: "2026-12-18 7:00" = como si fueran las 7:00 del 18 -> resumen completo del 17 (no "pendiente")
    c = cliente()
    alertas = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()["alertas"]
    c.post("/alertas/enviadas", json={"alertas": alertas})  # Santiago, lluvia el 17 a las 19:00
    monkeypatch.setattr(api, "lluvia_del_dia",
                        lambda fecha: pronostico({"Santiago": {(17, 19): 3.0}}, inicio=f"{fecha} 00:00", horas=24))
    d = c.get("/resumen-diario", params={"fecha": "2026-12-18 7:00"}).json()  # el reloj real sigue en el 17 11:00
    assert d["fecha"] == "2026-12-17"
    [a] = d["alertas"]
    assert (a["zona"], a["resultado"]) == ("Santiago", "se cumplió")


def test_si_todas_las_alertas_se_cumplieron_el_resumen_lo_celebra(cliente, monkeypatch):
    c = cliente()  # solo Santiago, y la lluvia cae como se pronosticó
    m = _enviar_alertas_del_dia(c, monkeypatch, observada={"Santiago": {(17, 19): 3.0}})["mensaje"]
    assert m.startswith("😊🎉 <b>RESUMEN · jue 17-12</b>\n<b>Se cumplieron las métricas esperadas</b>\n")


def test_si_alguna_alerta_no_se_cumplio_el_resumen_no_celebra(cliente, monkeypatch):
    c = cliente(lluvia={**SANTIAGO_CENA, "San Pedro": {(17, 13): 3.0}})  # San Pedro: llovió menos
    m = _enviar_alertas_del_dia(c, monkeypatch, observada={"Santiago": {(17, 19): 3.0}})["mensaje"]
    assert m.startswith("<b>RESUMEN") and "😊" not in m and "Se cumplieron" not in m



def test_si_llovio_mas_el_resumen_dice_cuanto_earnings_falto():
    cal = api._calibracion()
    enviada = {"zona": "Santiago", "nivel": "MEDIO", "inicio_lluvia": "2026-12-17 19:00",
               "fin_lluvia": "2026-12-17 20:00", "precipitacion_mm": 1.0, "ratio_proyectado": 1.6,
               "pago_normal": 70, "aumento_mxn": 10}
    lluvia = pronostico({"Santiago": {(17, 19): 3.0}}, inicio="2026-12-17 00:00", horas=24)
    d = api.resumen_del_dia(pd.Timestamp("2026-12-17"), pd.Timestamp("2026-12-18 07:00"), lluvia, [enviada], cal)
    [a] = d["alertas"]
    necesario = api.aumento_por_nivel(a["nivel_observado"], cal, 70)
    assert a["resultado"] == "fue más fuerte" and a["cobertura"] == "faltó" and a["aumento_necesario_mxn"] == necesario
    assert (f"<b>Santiago</b> (MEDIO): llovió más, quedó {a['nivel_observado']} · el earnings se quedó corto, "
            f"faltaron +{necesario - 10} MXN") in d["mensaje"]


def test_el_resumen_no_muestra_lluvias_sin_aviso():
    sin = [{"zona": "Santiago", "hora": "19:00", "lluvia_mm": 2.0, "nivel": "CRÍTICO"}]
    m = api.mensaje_resumen(pd.Timestamp("2026-12-20"), {"alertas": [], "sin_alerta": sin})
    assert "sin aviso" not in m.lower() and "Santiago" not in m


GRUPO = {"Santiago": {(17, 19): 3.0}, "Carretera Nacional": {(17, 19): 3.0}, "San Pedro": {(17, 19): 3.0}}


def test_zonas_con_mismo_nivel_lluvia_aviso_y_pago_van_en_un_solo_mensaje(cliente):
    r = cliente(lluvia=GRUPO).get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()
    assert len(r["alertas"]) == 3  # las alertas siguen siendo una por zona
    por_nivel = {m["nivel"]: m for m in r["mensajes"]}
    assert set(por_nivel) == {"CRÍTICO", "ALTO"}  # Santiago y Carretera Nacional comparten todo; San Pedro es ALTO
    grupo = por_nivel["CRÍTICO"]
    assert grupo["zonas"] == ["Santiago", "Carretera Nacional"]
    assert [a["zona"] for a in grupo["alertas"]] == ["Santiago", "Carretera Nacional"]
    m = grupo["mensaje_respaldo"]
    # la franja y el aviso se comparten: van una sola vez; debajo, una línea por zona con su earnings
    assert m.startswith("<b>CRÍTICO · 2 zonas · jue 17-12</b>\n"
                        "Recomendamos lo siguiente para la operación de Rappi en cada zona.\n"
                        "Para la franja de las 19:00 a 20:00 que es hora <b>PICO</b>, avisar a las 18:00:\n")
    assert m.count("Para la franja") == 1
    assert "\n\n<b>Zona 1. Santiago:</b>" in m and "\n\n<b>Zona 2. Carretera Nacional:</b>" in m  # espacio entre zonas
    for i, a in enumerate(grupo["alertas"], start=1):
        assert (f"<b>Zona {i}. {a['zona']}:</b> subir el earnings <b>+{a['aumento_mxn']} MXN</b> "
                f"({a['pago_normal']} → {a['pago_recomendado']} MXN), probabilidad de lluvia 85 %.") in m
    assert "Zonas:" not in m and "Por qué" not in m
    assert "zona=Santiago%2CCarretera+Nacional" in grupo["url_mapa"]
    assert grupo["datos_llm"]["zonas"][0]["zona"] == "Santiago"


def test_una_zona_sola_mantiene_su_mensaje_de_siempre(cliente):
    r = cliente().get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()
    [m] = r["mensajes"]
    [a] = r["alertas"]
    assert m["zonas"] == ["Santiago"] and m["mensaje_respaldo"] == a["mensaje_respaldo"]
    assert m["url_mapa"] == a["url_mapa"] and m["datos_llm"] == a["datos_llm"]


def test_un_mensaje_agrupado_registra_cada_zona_con_su_earnings(cliente):
    c = cliente(lluvia=GRUPO)
    r = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()
    grupo = next(m for m in r["mensajes"] if m["nivel"] == "CRÍTICO")
    assert c.post("/alertas/enviadas", json={"alertas": grupo["alertas"]}).json() == {"registradas": 2}
    con = api.conectar(api.RUTA_BD)
    filas = con.execute("SELECT zona, aumento_mxn FROM alertas ORDER BY zona").fetchall()
    con.close()
    assert [(f["zona"], f["aumento_mxn"]) for f in filas] == sorted((a["zona"], a["aumento_mxn"]) for a in grupo["alertas"])
    otra = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()
    assert [m["zonas"] for m in otra["mensajes"]] == [["San Pedro"]]  # el grupo ya enviado no se repite


def test_el_mapa_acepta_varias_zonas(cliente, sin_mapa_base):
    c = cliente()
    ok = c.get("/mapa", params={"zona": "Santiago,Carretera Nacional", "nivel": "CRÍTICO"})
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/png"
    assert c.get("/mapa", params={"zona": "Santiago,Narnia", "nivel": "CRÍTICO"}).status_code == 404


SANTIAGO_DOBLE = {"Santiago": {(17, 15): 3.0, (17, 19): 3.0}}  # valle (ALTO) y cena (CRÍTICO) el mismo día


def test_las_lluvias_del_mismo_dia_de_una_zona_van_en_un_solo_mensaje(cliente):
    c = cliente(lluvia=SANTIAGO_DOBLE)
    r = c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 12:00"}).json()
    # sale 3 h antes de la primera lluvia del día y ya lleva la segunda
    assert [(a["zona"], a["inicio_lluvia"]) for a in r["alertas"]] == [("Santiago", "2026-12-17 15:00"),
                                                                       ("Santiago", "2026-12-17 19:00")]
    [m] = r["mensajes"]
    assert (m["zonas"], m["nivel"], len(m["alertas"])) == (["Santiago"], "CRÍTICO", 2)
    valle, pico = m["alertas"]
    t = m["mensaje_respaldo"]
    assert t.splitlines()[:7] == [  # la hora pico va primero
        "<b>CRÍTICO · Santiago · jue 17-12</b>",
        "",
        "Recomendamos lo siguiente para la operación de Rappi en la zona:",
        "",
        f"1. Para la franja de las 19:00 a 20:00 que es hora <b>PICO</b> (probabilidad de lluvia 85 %), subir el earnings <b>+{pico['aumento_mxn']} MXN</b> "
        f"({pico['pago_normal']} → {pico['pago_recomendado']} MXN). Avisar a las 18:00.",
        "",
        f"2. Para la franja de las 15:00 a 16:00 que es hora <b>VALLE</b> (probabilidad de lluvia 85 %), subir el earnings <b>+{valle['aumento_mxn']} MXN</b> "
        f"({valle['pago_normal']} → {valle['pago_recomendado']} MXN). Avisar a las 14:00."]
    assert [x["franja"] for x in m["datos_llm"]["lluvias"]] == ["valle", "pico"]
    assert "zona=Santiago&" in m["url_mapa"]
    # se registran las 2 lluvias, cada una con su earnings, y a las 16:00 ya no se repite
    assert c.post("/alertas/enviadas", json={"alertas": m["alertas"]}).json() == {"registradas": 2}
    assert c.get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()["mensajes"] == []


def test_el_mensaje_del_dia_vigila_maximo_3_zonas():
    sec = [{"zona": z, "nivel_con_1mm": n} for z, n in
           [("A", "MEDIO"), ("B", "CRÍTICO"), ("C", "ALTO"), ("D", "CRÍTICO"), ("E", "ALTO")]]
    alertas = [{"zonas_secundarias": sec[:3]}, {"zonas_secundarias": sec[3:]}]
    assert [s["zona"] for s in api._vigilar_del_dia(alertas, "Santiago")] == ["B", "D", "C"]


def test_el_mapa_muestra_lo_que_se_espera_de_pedidos_y_ratio(cliente, sin_mapa_base):
    c = cliente()
    [a] = c.get("/alertas", params={"modo": "demo"}).json()["alertas"]
    ctx = a["contexto_historico"]
    assert ctx["pedidos_con_lluvia"] > 0  # pedidos por hora en lluvias parecidas de marzo
    espera = (f"Se espera: ~{ctx['pedidos_con_lluvia']} pedidos/h · ratio {a['datos_llm']['pedidos_por_repartidor_con_lluvia']} "
              f"(normal {a['datos_llm']['pedidos_por_repartidor_normal']})")
    from urllib.parse import parse_qs, urlparse
    assert parse_qs(urlparse(a["url_mapa"]).query)["espera"] == [espera]
    r = c.get(a["url_mapa"].replace("http://testserver", ""))
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"


def test_ningun_mensaje_pasa_el_limite_del_pie_de_foto_de_telegram(cliente):
    import re
    todas = {z.nombre: {(17, 19): 3.0} for z in cargar_zonas()}  # las 14 zonas con lluvia a la misma hora
    r = cliente(lluvia=todas).get("/alertas", params={"modo": "demo", "ahora": "2026-12-17 16:00"}).json()
    assert sum(len(m["zonas"]) for m in r["mensajes"]) == len(r["alertas"])  # ninguna zona se pierde
    for m in r["mensajes"]:
        visible = re.sub(r"</?b>", "", m["mensaje_respaldo"])  # Telegram no cuenta las etiquetas
        assert len(visible) <= 1024 and len(m["zonas"]) <= api.MAX_ZONAS_POR_MENSAJE
