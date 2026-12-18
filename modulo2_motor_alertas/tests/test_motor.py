"""Pruebas de las reglas del motor con una calibración controlada (sin dataset ni API)."""

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from calibracion import Calibracion, calibrar  # noqa: E402
import motor  # noqa: E402
from motor import (  # noqa: E402
    ahora_para_zona, evaluar, filtrar_nuevas, formatear, nivel_por_ratio, resultado_zona, sensibilidad_zona,
    zonas_a_evaluar,
)

AHORA = pd.Timestamp("2026-03-10 11:00")


def calibracion_juguete() -> Calibracion:
    horas = range(24)
    base = {("A", h): (1.5 if h in (12, 13, 14) else 0.3) for h in horas}
    base.update({("B", h): 1.0 for h in horas})
    return Calibracion(
        ratio_base=pd.Series(base),
        factor_lluvia=pd.Series({"A": 2.0, "B": 1.1}),
        pago_normal=pd.Series({(z, h): 60.0 for z in ("A", "B") for h in horas}),
        porcentaje_por_nivel={"MEDIO": 14, "ALTO": 33, "CRÍTICO": 55},
    )


def pronostico(mm_por_zona: dict, inicio: pd.Timestamp = AHORA, horas: int = 6, lluvia_desde: int = 1) -> pd.DataFrame:
    filas = []
    for zona, mm in mm_por_zona.items():
        for h in range(horas):
            filas.append({"zona": zona, "hora": inicio + pd.Timedelta(hours=h),
                          "precipitacion_max_mm": mm if lluvia_desde <= h <= lluvia_desde + 2 else 0.0,
                          "probabilidad_max_pct": 80})
    return pd.DataFrame(filas)


@pytest.mark.parametrize("ratio, nivel", [(1.0, "BAJO"), (1.52, "BAJO"), (1.53, "MEDIO"), (1.68, "MEDIO"),
                                          (1.69, "ALTO"), (2.40, "ALTO"), (2.41, "CRÍTICO"), (4.73, "CRÍTICO")])
def test_nivel_de_riesgo_sale_del_ratio_proyectado(ratio, nivel):
    # cortes = ratio promedio en horas pico de la tabla de rangos del Módulo 1, como límite superior:
    # <= 1.52 BAJO / <= 1.68 MEDIO / <= 2.40 ALTO / > 2.40 CRÍTICO
    assert nivel_por_ratio(ratio) == nivel


@pytest.mark.parametrize("mm, nivel, aumento", [(1.6, "MEDIO", 8), (2.0, "ALTO", 20), (3.0, "CRÍTICO", 33)])
def test_el_aumento_es_un_porcentaje_del_pago_normal_segun_el_nivel(mm, nivel, aumento):
    # pago normal 60 MXN: MEDIO 60 x 14 % = 8, ALTO 60 x 33 % = 20, CRÍTICO 60 x 55 % = 33
    # zona B: base 1.0; su factor de lluvia = mm (sin ajuste por intensidad) -> ratio proyectado = mm
    cal = calibracion_juguete()
    cal = Calibracion(**{**cal.__dict__, "factor_lluvia": pd.Series({"A": 2.0, "B": mm})})
    [alerta], _ = evaluar(pronostico({"B": 2.0}), cal, AHORA)
    assert alerta.nivel == nivel
    assert alerta.pago_recomendado - alerta.pago_normal == aumento


def test_el_aumento_depende_del_pago_normal_de_cada_zona():
    # mismo nivel (CRÍTICO), distinto pago normal -> distinto aumento: 60 x 55 % = 33 y 80 x 55 % = 44
    cal = calibracion_juguete()
    pago = pd.Series({**cal.pago_normal.to_dict(), **{("B", h): 80.0 for h in range(24)}})
    cal = Calibracion(**{**cal.__dict__, "pago_normal": pago, "factor_lluvia": pd.Series({"A": 3.0, "B": 3.0})})
    alertas, _ = evaluar(pronostico({"A": 2.0, "B": 2.0}), cal, AHORA)
    aumentos = {a.zona: (a.pago_normal, a.pago_recomendado) for a in alertas}
    assert aumentos == {"A": (60, 93), "B": (80, 124)}


def test_lluvia_bajo_el_umbral_no_alerta():
    alertas, _ = evaluar(pronostico({"A": 0.9}), calibracion_juguete(), AHORA)
    assert alertas == []


def test_lluvia_fuerte_en_pico_alerta_critico_con_accion_concreta():
    alertas, _ = evaluar(pronostico({"A": 5.0}), calibracion_juguete(), AHORA)
    [a] = alertas
    assert (a.zona, a.nivel, a.ratio_proyectado) == ("A", "CRÍTICO", 3.0)
    assert (a.pago_normal, a.pago_recomendado) == (60, 93)
    assert (a.inicio_lluvia, a.fin_lluvia, a.mantener_hasta) == ("2026-03-10 12:00", "2026-03-10 15:00", "15:00")  # hasta que termina la lluvia
    assert a.activar_en_min == 0  # la lluvia empieza en 1 h: activar ya


def test_lluvia_fuera_de_la_ventana_de_3_horas_no_alerta():
    alertas, _ = evaluar(pronostico({"A": 5.0}, lluvia_desde=4), calibracion_juguete(), AHORA)
    assert alertas == []


def test_zona_con_llovizna_cerca_de_alertar_queda_como_secundaria():
    # B: llovizna 0.5 mm/h (sin alerta); con 1 mm/h su ratio sería 1.0 x 2.0 = 2.0 -> ALTO
    cal = calibracion_juguete()
    cal = Calibracion(**{**cal.__dict__, "factor_lluvia": pd.Series({"A": 2.0, "B": 2.0})})
    alertas, secundarias = evaluar(pronostico({"A": 5.0, "B": 0.5}), cal, AHORA)
    assert [a.zona for a in alertas] == ["A"]
    assert secundarias == [{"zona": "B", "hora": "12:00", "lluvia_mm": 0.5,
                            "ratio_con_1mm": 2.0, "nivel_con_1mm": "ALTO"}]


def test_el_mensaje_explica_por_que_vigilar_cada_zona_secundaria():
    cal = calibracion_juguete()
    cal = Calibracion(**{**cal.__dict__, "factor_lluvia": pd.Series({"A": 2.0, "B": 2.0})})
    [a], secundarias = evaluar(pronostico({"A": 5.0, "B": 0.5}), cal, AHORA)
    texto = formatear(a, secundarias, detalle=False)
    assert ("Zonas secundarias a monitorear (sin alerta todavía; podrían alertar si la lluvia sube a 1 mm/h):\n"
            "  B: 0.5 mm/h a las 12:00 → con 1 mm/h sería ALTO (ratio ~2.0)") in texto


def test_mismo_evento_no_se_repite_y_se_reenvia_si_sube_el_riesgo():
    cal = calibracion_juguete()
    alertas, _ = evaluar(pronostico({"A": 5.0}), cal, AHORA)
    nuevas, estado = filtrar_nuevas(alertas, {}, AHORA)
    assert len(nuevas) == 1

    # Siguiente corrida: el pronóstico movió el inicio 1 h -> mismo evento, no se repite.
    alertas2, _ = evaluar(pronostico({"A": 5.0}, lluvia_desde=2), cal, AHORA)
    nuevas2, estado = filtrar_nuevas(alertas2, estado, AHORA)
    assert nuevas2 == []

    # Si sube el nivel (estaba en MEDIO), se reenvía.
    estado["A"][0]["nivel"] = "MEDIO"
    nuevas3, _ = filtrar_nuevas(alertas2, estado, AHORA)
    assert len(nuevas3) == 1


def test_eventos_de_mas_de_24_horas_se_olvidan():
    alertas, _ = evaluar(pronostico({"A": 5.0}), calibracion_juguete(), AHORA)
    estado = {"A": [{"inicio_lluvia": "2026-03-08 12:00", "nivel": "ALTO", "pago_recomendado": 90}]}
    nuevas, estado = filtrar_nuevas(alertas, estado, AHORA)
    assert len(nuevas) == 1
    assert [e["inicio_lluvia"] for e in estado["A"]] == ["2026-03-10 12:00"]


def test_calibracion_real_ordena_a_santiago_como_la_zona_mas_sensible():
    cal = calibrar()
    assert cal.factor_lluvia.idxmax() == "Santiago"
    # % por nivel = mediana de (aumento pagado / pago normal) con lluvia en cada tramo de la gráfica P5:
    # +5 a +15 -> MEDIO, +15 a +25 -> ALTO, más de +25 -> CRÍTICO
    assert cal.porcentaje_por_nivel == {"MEDIO": 14, "ALTO": 33, "CRÍTICO": 55}


def test_zonas_a_evaluar_numera_todas_las_zonas_con_lluvia_primero():
    filas = []
    lluvia = {("A", 3): 0.5, ("A", 5): 2.0, ("B", 2): 0.4}
    for zona in ("C", "A", "B"):
        for h in range(8):
            filas.append({"zona": zona, "hora": AHORA + pd.Timedelta(hours=h),
                          "precipitacion_max_mm": lluvia.get((zona, h), 0.0), "probabilidad_max_pct": 50})
    zonas = zonas_a_evaluar(pd.DataFrame(filas))
    # primero las que pueden alertar (A llega a 2.0 mm/h), luego la llovizna (B) y al final sin lluvia (C)
    assert [(z["numero"], z["zona"]) for z in zonas] == [(1, "A"), (2, "B"), (3, "C")]
    a, b, c = zonas
    # B: solo llovizna -> hora clave = su hora más lluviosa; A: primera hora con >= 1 mm/h
    assert (b["mm_max"], b["hora_clave"]) == (0.4, AHORA + pd.Timedelta(hours=2))
    assert (a["mm_max"], a["hora_clave"]) == (2.0, AHORA + pd.Timedelta(hours=5))
    assert (c["mm_max"], c["hora_clave"]) == (0.0, None)
    # rango de lluvia (inicio, fin) del episodio que contiene la hora clave
    assert (a["lluvia_desde"], a["lluvia_hasta"]) == (AHORA + pd.Timedelta(hours=5), AHORA + pd.Timedelta(hours=6))
    assert (c["lluvia_desde"], c["lluvia_hasta"]) == (None, None)
    # horas con lluvia y cuántas llegan a 1 mm/h: A 1 (1); B solo llovizna 1 (0); C sin lluvia
    assert (a["horas_lluvia"], a["horas_umbral"]) == (1, 1)
    assert (b["horas_lluvia"], b["horas_umbral"]) == (1, 0)
    assert (c["horas_lluvia"], c["horas_umbral"]) == (0, 0)
    # hora del pico de lluvia de cada zona
    assert (a["hora_pico"], b["hora_pico"], c["hora_pico"]) == (AHORA + pd.Timedelta(hours=5),
                                                                AHORA + pd.Timedelta(hours=2), None)


def _lista(lluvia: dict, horas: int = 14) -> list[dict]:
    filas = [{"zona": zona, "hora": AHORA + pd.Timedelta(hours=h),
              "precipitacion_max_mm": lluvia.get((zona, (AHORA + pd.Timedelta(hours=h)).hour), 0.0),
              "probabilidad_max_pct": 50}
             for zona in sorted({z for z, _ in lluvia} | {"D"}) for h in range(horas)]
    return zonas_a_evaluar(pd.DataFrame(filas))


def test_la_ventana_se_ancla_en_la_hora_pico_con_lluvia_almuerzo_y_cena():
    # A: llueve en el almuerzo (12 h), en valle (17 h) y en la cena (19 h)
    zonas = _lista({("A", 12): 2.0, ("A", 13): 0.4, ("A", 17): 3.0, ("A", 19): 1.5})
    a_almuerzo, a_cena = [z for z in zonas if z["zona"] == "A"]
    assert (a_almuerzo["franja"], a_almuerzo["hora_clave"]) == ("Almuerzo", pd.Timestamp("2026-03-10 12:00"))
    assert (a_cena["franja"], a_cena["hora_clave"]) == ("Cena", pd.Timestamp("2026-03-10 19:00"))
    # se evalúa 1 h antes de cada franja pico, no 1 h antes de la lluvia de valle
    assert ahora_para_zona(a_cena, AHORA) == pd.Timestamp("2026-03-10 18:00")
    # lluvia más fuerte dentro de la franja
    assert (a_almuerzo["mm_max"], a_cena["mm_max"]) == (2.0, 1.5)
    # conteo dentro de la franja: almuerzo 12 h (2.0) + 13 h (llovizna); la lluvia de valle (17 h) no cuenta
    assert (a_almuerzo["horas_lluvia"], a_almuerzo["horas_umbral"]) == (2, 1)
    assert (a_cena["horas_lluvia"], a_cena["horas_umbral"]) == (1, 1)


def test_zona_con_lluvia_solo_en_valle_va_despues_de_las_de_hora_pico():
    zonas = _lista({("A", 19): 1.5, ("B", 16): 4.0, ("C", 13): 0.4})
    assert [(z["zona"], z["franja"]) for z in zonas] == [
        ("A", "Cena"), ("B", "Valle"), ("C", None), ("D", None)]
    assert [z["numero"] for z in zonas] == [1, 2, 3, 4]


def test_lista_muestra_la_franja(capsys):
    from motor import imprimir_zonas
    imprimir_zonas(_lista({("A", 12): 2.0, ("A", 19): 1.5, ("B", 16): 4.0}), 14, AHORA)
    salida = capsys.readouterr().out
    assert "Franja" in salida
    assert "Almuerzo" in salida and "Cena" in salida and "Valle" in salida


def test_resultado_usa_solo_las_horas_con_lluvia_igual_que_la_alerta():
    # Caso Escobedo: hora pico con ratio normal alto y llovizna (12 h), lluvia >= 1 mm/h solo en valle (15 h)
    from dataclasses import replace
    from motor import evaluar_zona
    cal = calibracion_juguete()
    base = cal.ratio_base.copy()
    base[("A", 12)] = 1.8  # pico normal por encima de 1.52, sin efecto de la lluvia
    cal = replace(cal, ratio_base=base)
    filas = [{"zona": "A", "hora": AHORA + pd.Timedelta(hours=h),
              "precipitacion_max_mm": {1: 0.9, 4: 1.3}.get(h, 0.0), "probabilidad_max_pct": 50} for h in range(6)]
    pron = pd.DataFrame(filas)
    ahora = AHORA + pd.Timedelta(hours=1)  # 12:00
    assert evaluar_zona("A", pron, cal, ahora) is None  # 15 h: 0.3 x 2.0 = 0.6 -> BAJO
    texto = resultado_zona("A", pron, cal, ahora)
    assert "BAJO, sin alerta" in texto and "~0.60" in texto
    assert "Aumento recomendado" not in texto


def test_zona_con_lluvia_se_evalua_una_hora_antes_y_zona_sin_lluvia_ahora():
    con_lluvia = {"hora_clave": pd.Timestamp("2026-03-12 13:00")}
    assert ahora_para_zona(con_lluvia, AHORA) == pd.Timestamp("2026-03-12 12:00")
    assert ahora_para_zona(con_lluvia, pd.Timestamp("2026-03-12 13:30")) == pd.Timestamp("2026-03-12 13:30")
    assert ahora_para_zona({"hora_clave": None}, AHORA) == AHORA


def test_evaluar_una_zona_futura_alerta_con_su_propio_reloj():
    cal = calibracion_juguete()
    pron = pronostico({"A": 5.0, "B": 0.0}, horas=30, lluvia_desde=25)  # lluvia en A mañana 12:00-14:00
    zona_a = next(z for z in zonas_a_evaluar(pron) if z["zona"] == "A")
    alertas_hoy, _ = evaluar(pron, cal, AHORA)
    alertas_zona, _ = evaluar(pron, cal, ahora_para_zona(zona_a, AHORA))
    assert alertas_hoy == []
    assert [a.zona for a in alertas_zona] == ["A"]


def test_resultado_de_zona_sin_lluvia_es_bajo_con_su_ratio_esperado():
    texto = resultado_zona("A", pronostico({"A": 0.0}), calibracion_juguete(), AHORA)
    assert "sin alerta" in texto and "sin lluvia" in texto and "1.5" in texto


def test_resultado_de_zona_con_llovizna_no_alerta_ni_paga_incentivo():
    texto = resultado_zona("A", pronostico({"A": 0.5}), calibracion_juguete(), AHORA)
    assert "sin alerta" in texto and "llovizna" in texto and "sin incentivo" in texto


def test_resultado_de_zona_con_lluvia_fuerte_es_critico_con_ratio_proyectado():
    texto = resultado_zona("A", pronostico({"A": 6.0}), calibracion_juguete(), AHORA)
    assert "CRÍTICO" in texto and "3.0" in texto  # base 1.5 x factor 2.0


def test_resultado_de_zona_con_lluvia_pero_ratio_sano_no_alerta():
    madrugada = pd.Timestamp("2026-03-10 02:00")
    texto = resultado_zona("A", pronostico({"A": 2.0}, inicio=madrugada), calibracion_juguete(), madrugada)
    assert "BAJO" in texto and "sin alerta" in texto  # de madrugada: 0.3 x 2.0 = 0.6


def test_lluvia_fuerte_proyecta_mas_ratio_y_mismo_aumento_si_el_nivel_es_igual():
    cal = calibracion_juguete()
    cal = Calibracion(**{**cal.__dict__, "ajuste_intensidad": {"moderada": 0.9, "fuerte": 1.1}})
    [moderada], _ = evaluar(pronostico({"A": 2.0}), cal, AHORA)
    [fuerte], _ = evaluar(pronostico({"A": 7.0}), cal, AHORA)
    # base 1.5 x factor zona 2.0 x ajuste: moderada 2.7, fuerte 3.3
    assert (moderada.intensidad, moderada.ratio_proyectado) == ("moderada", 2.7)
    assert (fuerte.intensidad, fuerte.ratio_proyectado) == ("fuerte", 3.3)
    assert fuerte.nivel == moderada.nivel == "CRÍTICO"
    assert fuerte.pago_recomendado == moderada.pago_recomendado  # mismo nivel, mismo aumento


def test_calibracion_real_ordena_los_rangos_de_lluvia():
    cal = calibrar()
    assert cal.factor_intensidad["moderada"] < cal.factor_intensidad["fuerte"]
    assert cal.ajuste_intensidad["moderada"] < 1 < cal.ajuste_intensidad["fuerte"]


def test_el_nivel_depende_del_ratio_y_no_de_cuanto_llueve():
    cal = calibracion_juguete()
    cal = Calibracion(**{**cal.__dict__, "factor_lluvia": pd.Series({"A": 2.0, "B": 2.0})})
    # misma lluvia (2 mm/h) en dos zonas: A en pico (base 1.5 -> 3.0) y B (base 1.0 -> 2.0)
    alertas, _ = evaluar(pronostico({"A": 2.0, "B": 2.0}), cal, AHORA)
    niveles = {a.zona: (a.nivel, a.ratio_proyectado) for a in alertas}
    assert niveles == {"A": ("CRÍTICO", 3.0), "B": ("ALTO", 2.0)}


def test_lluvia_con_ratio_como_dia_normal_no_alerta():
    cal = calibracion_juguete()
    cal = Calibracion(**{**cal.__dict__, "factor_lluvia": pd.Series({"A": 2.0, "B": 1.5})})
    alertas, _ = evaluar(pronostico({"B": 2.0}), cal, AHORA)
    assert alertas == []  # base 1.0 x 1.5 = 1.5 <= 1.52 -> BAJO


def test_lluvia_con_ratio_sano_no_alerta():
    # zona B: base 1.0 x factor 1.1 = 1.1 (<= 1.2): llueve, pero la operación sigue sana
    alertas, secundarias = evaluar(pronostico({"B": 3.0}), calibracion_juguete(), AHORA)
    assert alertas == []
    assert secundarias == []  # ni alerta ni cerca de tenerla: no hay que vigilarla


def test_lista_de_zonas_tiene_encabezados_claros(capsys):
    from motor import imprimir_zonas
    filas = []
    lluvia = {("A", 2): 2.0, ("B", 3): 0.4}
    for zona in ("A", "B", "C"):
        for h in range(6):
            filas.append({"zona": zona, "hora": AHORA + pd.Timedelta(hours=h),
                          "precipitacion_max_mm": lluvia.get((zona, h), 0.0), "probabilidad_max_pct": 50})
    imprimir_zonas(zonas_a_evaluar(pd.DataFrame(filas)), 6, AHORA)
    salida = capsys.readouterr().out
    assert "Lluvia más fuerte (hora)" in salida
    assert "2.0 mm/h (mar 10-03 13:00)" in salida  # pico de A y su hora
    assert "Llueve" in salida and "mar 10-03 13:00-14:00" in salida  # rango de lluvia de A
    assert "Horas con lluvia en la franja" in salida and "1 h con lluvia (1 h ≥ 1 mm/h)" in salida


def test_alerta_trae_el_detalle_hora_por_hora_con_pico_y_normal():
    from motor import formatear
    cal = calibracion_juguete()
    # A llueve 5 mm/h de 12:00 a 14:00; la ventana evaluada desde las 11:00 va de 11 a 14 h
    [a], _ = evaluar(pronostico({"A": 5.0}), cal, AHORA)
    horas = {d["hora"]: d for d in a.detalle_horas}
    assert list(horas) == ["11:00", "12:00", "13:00", "14:00"]
    assert horas["11:00"]["tipo"] == "Valle" and horas["12:00"]["tipo"] == "Pico"
    # 11 h: sin lluvia de alerta -> ratio igual al base y sin aumento
    assert (horas["11:00"]["ratio_con_lluvia"], horas["11:00"]["aumento_mxn"]) == (0.3, 0)
    assert (horas["11:00"]["factor"], horas["12:00"]["factor"]) == (1.0, 2.0)  # sin lluvia de alerta x1; 1.5 -> 3.0 es x2
    # 12 h: base 1.5 x factor 2.0 = 3.0 -> CRÍTICO -> aumento 60 x 55 % = 33
    assert (horas["12:00"]["ratio_sin_lluvia"], horas["12:00"]["ratio_con_lluvia"],
            horas["12:00"]["aumento_mxn"], horas["12:00"]["lluvia_mm"]) == (1.5, 3.0, 33, 5.0)
    texto = formatear(a, [])
    assert "Hora" in texto and "Ratio sin lluvia" in texto and "Aumento recomendado" in texto
    assert "12:00  Pico" in texto and "+33 MXN" in texto
    assert "Factor" in texto and "×2.00" in texto and "×1.00" in texto


def test_resultado_de_zona_con_alerta_dice_el_aumento_exacto():
    texto = resultado_zona("A", pronostico({"A": 6.0}), calibracion_juguete(), AHORA)
    # base 1.5 x factor 2.0 = 3.0 -> CRÍTICO -> aumento 60 x 55 % = 33
    assert "+33 MXN por pedido" in texto and "de 60 a 93 MXN" in texto
    assert "Ver la alerta" not in texto


def test_accion_de_la_alerta_dice_el_aumento_exacto():
    from motor import formatear
    [a], _ = evaluar(pronostico({"A": 5.0}), calibracion_juguete(), AHORA)
    texto = formatear(a, [])
    assert "Acción recomendada: aumentar +33 MXN por pedido (earnings de 60 a 93 MXN)" in texto


def test_al_elegir_una_zona_solo_queda_su_alerta_y_las_demas_se_nombran():
    from motor import solo_zona_elegida
    cal = calibracion_juguete()
    cal = Calibracion(**{**cal.__dict__, "factor_lluvia": pd.Series({"A": 2.0, "B": 2.0})})
    alertas, _ = evaluar(pronostico({"A": 5.0, "B": 5.0}), cal, AHORA)
    propias, otras = solo_zona_elegida(alertas, "B")
    assert [a.zona for a in propias] == ["B"]
    assert otras == ["A"]


# --- El incentivo dura solo mientras hace falta -----------------------------------------------

def test_el_incentivo_se_corta_cuando_el_ratio_vuelve_a_bajo_aunque_siga_lloviendo():
    # zona A: lluvia 13-15 h; 13 y 14 h son pico (ratio 1.5 x 2 = 3.0, CRÍTICO);
    # 15 h es valle (0.3 x 2 = 0.6, BAJO): no hace falta pagar, aunque llueva
    alertas, _ = evaluar(pronostico({"A": 3.0}, inicio=pd.Timestamp("2026-03-10 12:00")),
                         calibracion_juguete(), pd.Timestamp("2026-03-10 12:00"))
    [a] = alertas
    assert a.fin_lluvia == "2026-03-10 16:00"  # la lluvia sigue hasta las 16:00
    assert a.mantener_hasta == "15:00"         # el incentivo, solo hasta que deja de hacer falta
    assert a.activar_en_min == 0


def test_el_incentivo_se_activa_1_h_antes_de_la_primera_hora_que_lo_necesita():
    # lluvia 11-13 h: a las 11 h el ratio queda BAJO (0.3 x 2); hace falta desde las 12 h
    alertas, _ = evaluar(pronostico({"A": 3.0}, inicio=pd.Timestamp("2026-03-10 10:00")),
                         calibracion_juguete(), pd.Timestamp("2026-03-10 10:00"))
    [a] = alertas
    assert a.activar_en_min == 60            # se activa a las 11:00, no a las 10:00
    assert a.mantener_hasta == "14:00"


def test_la_alerta_muestra_el_incentivo_hora_por_hora():
    alertas, _ = evaluar(pronostico({"A": 3.0}, inicio=pd.Timestamp("2026-03-10 12:00")),
                         calibracion_juguete(), pd.Timestamp("2026-03-10 12:00"))
    texto = formatear(alertas[0], [], detalle=False)
    # rango de cada hora, el incentivo y el earnings total por pedido (pago normal 60)
    assert ("Incentivo por hora:\n"
            "  Hora          Incentivo        Earnings por pedido\n"
            "  12:00-13:00   aviso, sin pago  60 MXN\n"
            "  13:00-14:00   +33 MXN          60 + 33 = 93 MXN\n"
            "  14:00-15:00   +33 MXN          60 + 33 = 93 MXN\n"
            "  15:00-16:00   sin incentivo    60 MXN\n"
            "  Aviso: 1 h antes se avisa a los repartidores para que se conecten; el incentivo se paga solo "
            "en las horas con +MXN.") in texto


@pytest.mark.parametrize("ratio, estado", [
    (0.49, "Sobre-oferta"), (0.5, "Baja demanda"), (0.89, "Baja demanda"), (0.9, "Saludable"),
    (1.2, "Saludable"), (1.21, "Riesgo de saturación"), (1.8, "Riesgo de saturación"), (1.81, "Saturación"),
])
def test_estado_del_ratio_usa_las_reglas_del_caso(ratio, estado):
    # Reglas del caso (< 0.5, 0.9-1.2, > 1.8) y los tramos intermedios del Módulo 1
    assert motor.estado_ratio(ratio) == estado


def test_la_tabla_por_hora_muestra_el_estado_del_ratio_sin_lluvia():
    fila = {"hora": "13:00", "tipo": "Pico", "lluvia_mm": 0.0, "ratio_sin_lluvia": 1.85, "factor": 1.0,
            "ratio_con_lluvia": 1.85, "aumento_mxn": 0, "pago_normal": 60}
    salida = "\n".join(motor.tabla_de_detalle([fila, {**fila, "hora": "15:00", "tipo": "Valle",
                                                       "ratio_sin_lluvia": 0.84, "ratio_con_lluvia": 0.84}]))
    assert "Estado sin lluvia" in salida
    assert "1.85  Saturación" in salida and "0.84  Baja demanda" in salida


def _estado_previo(alerta, horas_antes: int) -> dict:
    """Estado con una alerta ya enviada para la misma zona, con lluvia `horas_antes` antes, igual nivel y pago."""
    inicio = pd.Timestamp(alerta.inicio_lluvia) - pd.Timedelta(hours=horas_antes)
    return {alerta.zona: [{"inicio_lluvia": f"{inicio:%Y-%m-%d %H:%M}", "nivel": alerta.nivel,
                           "pago_recomendado": alerta.pago_recomendado}]}


def test_memoria_no_reenvia_la_misma_zona_dentro_de_la_ventana_por_defecto():
    [a], _ = evaluar(pronostico({"A": 5.0}), calibracion_juguete(), AHORA)
    nuevas, _ = filtrar_nuevas([a], _estado_previo(a, 4), AHORA)  # otra lluvia 4 h después: dentro de 6 h
    assert nuevas == []


def test_memoria_deja_pasar_la_cena_despues_del_almuerzo():
    [a], _ = evaluar(pronostico({"A": 5.0}), calibracion_juguete(), AHORA)
    nuevas, _ = filtrar_nuevas([a], _estado_previo(a, 7), AHORA)  # 12 h -> 19 h: fuera de la ventana de 6 h
    assert nuevas == [a]


def test_la_ventana_de_memoria_es_configurable():
    [a], _ = evaluar(pronostico({"A": 5.0}), calibracion_juguete(), AHORA)
    assert filtrar_nuevas([a], _estado_previo(a, 4), AHORA, memoria_horas=2)[0] == [a]
    assert filtrar_nuevas([a], _estado_previo(a, 7), AHORA, memoria_horas=8)[0] == []


def test_dentro_de_la_ventana_se_reenvia_si_sube_el_nivel():
    [a], _ = evaluar(pronostico({"A": 5.0}), calibracion_juguete(), AHORA)
    estado = _estado_previo(a, 4)
    estado[a.zona][0]["nivel"] = "MEDIO"
    assert filtrar_nuevas([a], estado, AHORA)[0] == [a]


@pytest.mark.parametrize("factor, nivel", [(2.0, "alta"), (1.83, "alta"), (1.82, "media"), (1.58, "media"),
                                           (1.57, "normal"), (1.2, "normal")])
def test_sensibilidad_de_la_zona_se_compara_con_la_ciudad(factor, nivel):
    cal = Calibracion(**{**calibracion_juguete().__dict__, "factor_lluvia": pd.Series({"A": factor}),
                         "factor_intensidad": {"moderada": 1.58, "fuerte": 1.83}})
    assert sensibilidad_zona("A", cal) == {"nivel": nivel, "factor": round(factor, 2), "factor_ciudad": 1.58}


def test_con_el_dataset_santiago_es_la_zona_mas_sensible():
    from calibracion import calibrar
    cal = calibrar()
    assert sensibilidad_zona("Santiago", cal)["nivel"] == "alta"
    assert sensibilidad_zona("Santa Catarina", cal)["nivel"] == "media"
    assert sensibilidad_zona("MTY_Guadalupe", cal)["nivel"] == "normal"
