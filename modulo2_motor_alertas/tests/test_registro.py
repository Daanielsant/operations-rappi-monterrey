"""Pruebas del registro de alertas en SQLite (base temporal, sin API ni dataset)."""

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from motor import Alerta, filtrar_nuevas  # noqa: E402
from registro import cargar_estado, conectar, historial, programadas, programar, registrar  # noqa: E402

AHORA = pd.Timestamp("2026-03-10 11:00")


def alerta(zona="A", inicio="2026-03-10 12:00", nivel="ALTO", pago=90) -> Alerta:
    return Alerta(zona=zona, nivel=nivel, inicio_lluvia=inicio, fin_lluvia="2026-03-10 15:00",
                  horas_hasta_lluvia=1, precipitacion_mm=2.0, intensidad="moderada", probabilidad_pct=80,
                  hora_critica="13:00", ratio_base=1.5, ratio_proyectado=2.8, pago_normal=60,
                  pago_recomendado=pago, activar_en_min=0, mantener_hasta="16:00")


def test_registrar_guarda_la_alerta_en_la_tabla(tmp_path):
    con = conectar(tmp_path / "alertas.db")
    registrar(con, [alerta()], AHORA, "prueba")
    [fila] = historial(con)
    assert (fila["zona"], fila["nivel"], fila["pago_normal"], fila["pago_recomendado"], fila["aumento_mxn"]) == \
           ("A", "ALTO", 60, 90, 30)
    assert (fila["inicio_lluvia"], fila["enviada_en"], fila["fuente"]) == ("2026-03-10 12:00", "2026-03-10 11:00", "prueba")


def test_la_misma_alerta_no_se_registra_dos_veces(tmp_path):
    ruta = tmp_path / "alertas.db"
    for _ in range(2):  # dos corridas del motor, cada una con su propia conexión
        con = conectar(ruta)
        nuevas, _ = filtrar_nuevas([alerta()], cargar_estado(con, AHORA), AHORA)
        registrar(con, nuevas, AHORA, "prueba")
        con.close()
    assert len(historial(conectar(ruta))) == 1


def test_si_sube_el_nivel_se_reenvia_y_queda_el_historial_completo(tmp_path):
    con = conectar(tmp_path / "alertas.db")
    registrar(con, [alerta(nivel="ALTO")], AHORA, "prueba")
    nuevas, _ = filtrar_nuevas([alerta(nivel="CRÍTICO")], cargar_estado(con, AHORA), AHORA)
    registrar(con, nuevas, AHORA + pd.Timedelta(hours=1), "prueba")
    assert [f["nivel"] for f in historial(con)] == ["CRÍTICO", "ALTO"]  # más reciente primero
    # la siguiente corrida compara contra la última enviada (CRÍTICO): no reenvía
    nuevas, _ = filtrar_nuevas([alerta(nivel="CRÍTICO")], cargar_estado(con, AHORA), AHORA)
    assert nuevas == []


def test_el_estado_olvida_eventos_de_hace_mas_de_24_horas(tmp_path):
    con = conectar(tmp_path / "alertas.db")
    registrar(con, [alerta(inicio="2026-03-08 12:00")], AHORA, "prueba")
    assert cargar_estado(con, AHORA) == {}
    assert len(historial(con)) == 1  # el historial no se borra


def test_el_motor_registra_en_la_base_y_no_repite_en_la_segunda_corrida(tmp_path, monkeypatch, capsys):
    import motor
    ruta = tmp_path / "alertas.db"
    monkeypatch.setattr(motor, "RUTA_BD", ruta)
    for _ in range(2):
        _correr_motor(monkeypatch, tmp_path, [])
    salida = capsys.readouterr().out
    registradas = historial(conectar(ruta), limite=100)
    assert {f["zona"] for f in registradas} >= {"Santiago", "Carretera Nacional"}
    assert len(registradas) == len({f["zona"] for f in registradas})  # una fila por zona: la 2.ª corrida no repite
    assert "ya enviada(s) para el mismo evento" in salida


def test_historial_imprime_las_alertas_registradas(tmp_path, monkeypatch, capsys):
    import motor
    ruta = tmp_path / "alertas.db"
    con = conectar(ruta)
    registrar(con, [alerta(zona="Santiago")], AHORA, "prueba")
    con.close()
    monkeypatch.setattr(motor, "RUTA_BD", ruta)
    monkeypatch.setattr(sys, "argv", ["motor.py", "--historial"])
    motor.main()
    salida = capsys.readouterr().out
    assert "Santiago" in salida and "+30 MXN" in salida and "alertas.db" in salida


# Pronóstico de prueba (en lugar de Open-Meteo): lluvia de 12 a 14 h el 17-12-2026.
LLUVIA_DE_PRUEBA_MM = {"Santiago": 7.2, "Carretera Nacional": 5.5, "Santa Catarina": 4.0,
                       "MTY_Apodaca_Huinalá": 3.0}


def pronostico_de_prueba(lluvia: dict | None = None, inicio: str = "2026-12-17 11:00", horas: int = 6,
                         resto_mm: float = 0.8) -> pd.DataFrame:
    """lluvia: {zona: {hora_del_día: mm}}; por defecto, las 14 zonas con lluvia de 12 a 14 h."""
    from zonas import cargar_zonas
    if lluvia is None:
        lluvia = {z.nombre: {h: LLUVIA_DE_PRUEBA_MM.get(z.nombre, resto_mm) for h in (12, 13, 14)}
                  for z in cargar_zonas()}
    filas = []
    for zona, por_hora in lluvia.items():
        for h in range(horas):
            hora = pd.Timestamp(inicio) + pd.Timedelta(hours=h)
            mm = por_hora.get((hora.day, hora.hour), por_hora.get(hora.hour, 0.0))
            filas.append({"zona": zona, "hora": hora, "precipitacion_max_mm": mm, "precipitacion_prom_mm": mm,
                          "probabilidad_max_pct": 85 if mm > 0 else 5, "puntos": 1})
    return pd.DataFrame(filas)


def _correr_motor(monkeypatch, tmp_path, argv, resumen=None):
    """Corre motor.main con un pronóstico de prueba (sin internet), base temporal y reloj fijo."""
    import motor
    resumen = pronostico_de_prueba() if resumen is None else resumen
    monkeypatch.setattr(motor, "RUTA_BD", tmp_path / "alertas.db")
    monkeypatch.setattr(motor, "pronostico_por_zona", lambda horas: (resumen, None))
    monkeypatch.setattr(motor.pd.Timestamp, "now",
                        classmethod(lambda cls, tz=None: pd.Timestamp("2026-12-17 11:00", tz=tz)))
    monkeypatch.setattr(sys, "argv", ["motor.py", *argv])
    motor.main()


def test_cada_bloque_de_la_salida_va_separado_por_una_linea(tmp_path, monkeypatch, capsys):
    from motor import SEPARADOR
    _correr_motor(monkeypatch, tmp_path, [])
    salida = capsys.readouterr().out
    alertas = salida.count("Zona: ")
    assert alertas >= 2
    assert salida.count(SEPARADOR) >= alertas  # un separador antes de cada alerta


def test_zona_con_alerta_muestra_solo_la_tabla_por_hora(tmp_path, monkeypatch, capsys):
    _correr_motor(monkeypatch, tmp_path, ["--zona", "1"])  # nº 1 = zona con la lluvia más temprana
    salida = capsys.readouterr().out
    assert "Detalle por hora de " in salida and "Ratio sin lluvia" in salida
    for bloque in ("Zona: ", "Acción recomendada", "Incentivo por hora", "Zonas secundarias",
                   "Otras zonas con alerta", "Resultado para"):
        assert bloque not in salida  # el mensaje completo sale en --alertas


def test_zona_sin_alerta_explica_por_que(tmp_path, monkeypatch, capsys):
    import motor
    zonas = motor.zonas_a_evaluar(pronostico_de_prueba())
    sin_lluvia = next(z["numero"] for z in zonas if z["hora_clave"] is None) if any(
        z["hora_clave"] is None for z in zonas) else zonas[-1]["numero"]
    _correr_motor(monkeypatch, tmp_path, ["--zona", str(sin_lluvia)])
    salida = capsys.readouterr().out
    assert "Resultado para" in salida and "sin alerta" in salida


# --- Comando --alertas: la próxima alerta de cada zona ---------------------------------------

def _pronostico_dos_dias() -> pd.DataFrame:
    return pronostico_de_prueba(
        {"Santiago": {(17, 19): 3.0, (18, 12): 4.0},  # cena de hoy y almuerzo de mañana
         "Centro": {(17, 13): 0.5},                     # solo llovizna
         "La Fe": {(17, 18): 3.0}},                     # solo en valle: el ratio queda BAJO
        horas=36)


def test_alertas_muestra_todas_las_lluvias_que_alertan_de_cada_zona(tmp_path, monkeypatch, capsys):
    _correr_motor(monkeypatch, tmp_path, ["--alertas"], _pronostico_dos_dias())
    salida = capsys.readouterr().out
    assert salida.count("Zona: Santiago") == 2  # la cena de hoy y el almuerzo de mañana
    assert "Envío: 2026-12-17 16:00" in salida   # 3 h antes de la lluvia de la cena (19:00)
    assert "Envío: 2026-12-18 09:00" in salida   # 3 h antes de la lluvia del almuerzo de mañana (12:00)
    assert "en los próximos 120 min" in salida  # el incentivo se activa a las 18:00
    assert "Precipitación esperada: 3.0 mm/hr en la próxima hora (19:00-20:00" in salida
    assert "Riesgo: CRÍTICO" in salida and "Acción recomendada: aumentar +" in salida
    assert "Zonas secundarias a monitorear:" in salida
    assert "Detalle por hora" not in salida      # solo el mensaje, sin la tabla


def test_alertas_lista_las_zonas_sin_alerta(tmp_path, monkeypatch, capsys):
    _correr_motor(monkeypatch, tmp_path, ["--alertas"], _pronostico_dos_dias())
    salida = capsys.readouterr().out
    assert "Zona: Centro" not in salida and "Zona: La Fe" not in salida
    assert ("Zonas sin ninguna alerta en los próximos 7 días (lluvia más fuerte pronosticada):\n"
            "  Centro (máx 0.5 mm/h, llovizna)\n"
            "  La Fe (máx 3.0 mm/h, lluvia moderada)") in salida


def test_alertas_queda_programada_en_la_base_3_horas_antes(tmp_path, monkeypatch, capsys):
    _correr_motor(monkeypatch, tmp_path, ["--alertas"], _pronostico_dos_dias())
    con = conectar(tmp_path / "alertas.db")
    assert historial(con) == []  # programada no es enviada: no bloquea el envío real
    fila, manana = programadas(con)
    assert (fila["zona"], fila["programada_para"], fila["inicio_lluvia"], fila["activar_a"], fila["nivel"]) == \
           ("Santiago", "2026-12-17 16:00", "2026-12-17 19:00", "18:00", "CRÍTICO")
    assert (manana["zona"], manana["programada_para"], manana["inicio_lluvia"]) == \
           ("Santiago", "2026-12-18 09:00", "2026-12-18 12:00")


def test_dos_lluvias_del_mismo_dia_en_valle_y_pico_quedan_programadas(tmp_path, monkeypatch, capsys):
    _correr_motor(monkeypatch, tmp_path, ["--alertas"],
                  pronostico_de_prueba({"Santiago": {(17, 15): 3.0, (17, 19): 3.0}}, horas=12))
    filas = programadas(conectar(tmp_path / "alertas.db"))
    assert [(f["programada_para"], f["inicio_lluvia"], f["nivel"]) for f in filas] == [
        ("2026-12-17 12:00", "2026-12-17 15:00", "ALTO"),      # valle
        ("2026-12-17 16:00", "2026-12-17 19:00", "CRÍTICO")]   # pico


def test_volver_a_correr_alertas_actualiza_la_programada_sin_duplicarla(tmp_path, monkeypatch, capsys):
    for _ in range(2):
        _correr_motor(monkeypatch, tmp_path, ["--alertas"], _pronostico_dos_dias())
    assert len(programadas(conectar(tmp_path / "alertas.db"))) == 2  # las 2 lluvias de Santiago, sin duplicar


def test_historial_muestra_las_alertas_programadas(tmp_path, monkeypatch, capsys):
    _correr_motor(monkeypatch, tmp_path, ["--alertas"], _pronostico_dos_dias())
    capsys.readouterr()
    _correr_motor(monkeypatch, tmp_path, ["--historial"])
    salida = capsys.readouterr().out
    assert "Alertas programadas" in salida and "2026-12-17 16:00" in salida and "Santiago" in salida


def test_alertas_en_json(tmp_path, monkeypatch, capsys):
    import json
    _correr_motor(monkeypatch, tmp_path, ["--alertas", "--json"], _pronostico_dos_dias())
    datos = json.loads(capsys.readouterr().out)
    assert [(a["zona"], a["envio"]) for a in datos["alertas"]] == [("Santiago", "2026-12-17 16:00"),
                                                                   ("Santiago", "2026-12-18 09:00")]
    assert datos["sin_alerta"] == ["Centro", "La Fe"]


def test_la_tabla_de_zona_coincide_con_el_aumento_de_alertas(tmp_path, monkeypatch, capsys):
    import re
    import motor
    resumen = _pronostico_dos_dias()
    _correr_motor(monkeypatch, tmp_path, ["--alertas"], resumen)
    aumento = re.search(r"aumentar \+(\d+) MXN", capsys.readouterr().out).group(1)
    numero = next(z["numero"] for z in motor.zonas_a_evaluar(resumen) if z["zona"] == "Santiago")
    _correr_motor(monkeypatch, tmp_path, ["--zona", str(numero), "--reiniciar"], resumen)
    salida_zona = capsys.readouterr().out
    assert "Detalle por hora de Santiago" in salida_zona and f"+{aumento} MXN" in salida_zona


def test_programar_guarda_una_fila_por_evento_y_la_actualiza(tmp_path):
    con = conectar(tmp_path / "alertas.db")
    programar(con, [(pd.Timestamp("2026-03-10 09:00"), alerta(pago=90))], AHORA)
    programar(con, [(pd.Timestamp("2026-03-10 09:00"), alerta(pago=95))], AHORA)  # pronóstico nuevo
    [fila] = programadas(con)
    assert (fila["zona"], fila["programada_para"], fila["pago_recomendado"]) == ("A", "2026-03-10 09:00", 95)


def test_zona_en_bajo_muestra_tambien_su_tabla_por_hora(tmp_path, monkeypatch, capsys):
    # La Fe: 3 mm/h a las 18:00 (hora valle) -> ratio BAJO, sin alerta; la tabla dice en qué horas
    import motor
    resumen = _pronostico_dos_dias()
    numero = next(z["numero"] for z in motor.zonas_a_evaluar(resumen) if z["zona"] == "La Fe")
    _correr_motor(monkeypatch, tmp_path, ["--zona", str(numero)], resumen)
    salida = capsys.readouterr().out
    assert "Resultado para La Fe: BAJO" in salida
    assert "Detalle por hora de La Fe (riesgo BAJO, de 2 h antes a 2 h después de la lluvia de las 18:00):" in salida
    assert "18:00  Valle    3.0 mm/h" in salida
    horas = [l.split()[0] for l in salida.splitlines() if l.startswith("  ") and l.strip()[:2].isdigit()]
    assert horas == ["16:00", "17:00", "18:00", "19:00", "20:00"]  # 2 h antes y 2 h después


def test_zona_solo_muestra_la_tabla_y_no_registra_la_alerta(tmp_path, monkeypatch, capsys):
    # --zona es para revisar: la tabla sale cada vez y alertas.db no cambia
    for _ in range(2):
        _correr_motor(monkeypatch, tmp_path, ["--zona", "1"])
        assert "Detalle por hora de " in capsys.readouterr().out
    assert historial(conectar(tmp_path / "alertas.db"), limite=100) == []


def test_reiniciar_vacia_la_base_tambien_con_alertas(tmp_path, monkeypatch, capsys):
    # --reiniciar borra lo previo aunque se combine con --alertas: solo quedan las programadas nuevas
    con = conectar(tmp_path / "alertas.db")
    registrar(con, [alerta(zona="Centro")], AHORA, "prueba")
    con.close()
    _correr_motor(monkeypatch, tmp_path, ["--alertas", "--reiniciar"], _pronostico_dos_dias())
    con = conectar(tmp_path / "alertas.db")
    assert historial(con) == []  # las enviadas de antes se borraron
    assert programadas(con)       # y quedaron programadas las nuevas


def test_vaciar_borra_el_contenido_de_las_tablas_y_conserva_la_base(tmp_path):
    from registro import vaciar
    ruta = tmp_path / "alertas.db"
    con = conectar(ruta)
    registrar(con, [alerta()], AHORA, "prueba")
    programar(con, [(AHORA, alerta(zona="Centro"))], AHORA)
    vaciar(con)
    assert (historial(con), programadas(con)) == ([], [])
    assert ruta.exists()  # el archivo y sus tablas siguen ahí
    tablas = {f[0] for f in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"alertas", "alertas_programadas"} <= tablas
