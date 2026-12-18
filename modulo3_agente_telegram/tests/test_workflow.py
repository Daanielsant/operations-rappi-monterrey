"""El flujo de n8n debe estar en sync con el prompt y con las rutas de la API."""

import json
from pathlib import Path

CARPETA = Path(__file__).resolve().parents[1]
WORKFLOW = json.loads((CARPETA / "workflow_n8n.json").read_text(encoding="utf-8"))
NODOS = {n["name"]: n for n in WORKFLOW["nodes"]}


def test_el_nodo_de_groq_usa_el_prompt_de_prompt_md():
    prompt = (CARPETA / "prompt.md").read_text(encoding="utf-8").strip()
    [mensaje] = NODOS["Redactar con Groq"]["parameters"]["messages"]["messageValues"]
    assert mensaje["message"] == prompt  # si falla: python modulo3_agente_telegram/generar_workflow.py


def _query(nodo: str) -> dict:
    parametros = NODOS[nodo]["parameters"]
    assert parametros["sendQuery"] is True
    return {q["name"]: q["value"] for q in parametros["queryParameters"]["parameters"]}


def test_el_flujo_llama_a_las_rutas_de_la_api():
    assert NODOS["Alertas de la hora"]["parameters"]["url"].endswith("/alertas")
    assert NODOS["Alertas vencidas (demo)"]["parameters"]["url"].endswith("/alertas")
    assert NODOS["Marcar como enviada"]["parameters"]["url"].endswith("/alertas/enviadas")


def test_cada_hora_usa_la_hora_real_y_la_demo_el_reloj_simulado():
    assert _query("Alertas de la hora") == {"modo": "hora", "memoria_horas": "6"}  # sin reloj: hora real
    assert _query("Alertas vencidas (demo)") == {"modo": "demo", "memoria_horas": "6",
                                                 "ahora": "={{ $json.ahora }}"}
    [campo] = NODOS["Reloj simulado"]["parameters"]["assignments"]["assignments"]
    assert (campo["name"], campo["type"]) == ("ahora", "string")
    conexiones = WORKFLOW["connections"]
    # un solo botón de demo (n8n admite un disparador manual): alimenta el reloj de alertas y el del resumen
    assert {c["node"] for c in conexiones["Demo en vivo"]["main"][0]} == {"Reloj simulado", "Reloj del resumen"}
    assert conexiones["Reloj simulado"]["main"][0][0]["node"] == "¿Hay hora de alertas?"
    assert conexiones["¿Hay hora de alertas?"]["main"][0][0]["node"] == "Alertas vencidas (demo)"
    assert _filtra_vacio("¿Hay hora de alertas?", "ahora")


def test_si_groq_falla_telegram_envia_el_mensaje_de_respaldo():
    n = NODOS["Redactar con Groq"]
    assert n["onError"] == "continueRegularOutput"
    # límite de Groq (tokens por minuto): reintenta antes de rendirse al mensaje de respaldo
    assert (n.get("retryOnFail"), n.get("maxTries"), n.get("waitBetweenTries")) == (True, 3, 5000)
    assert "mensaje_respaldo" in NODOS["Enviar a Telegram"]["parameters"]["additionalFields"]["caption"]


def test_telegram_envia_el_mapa_con_el_mensaje_como_texto():
    assert "url_mapa" in NODOS["Mapa de la alerta"]["parameters"]["url"]
    assert NODOS["Mapa de la alerta"]["parameters"]["options"]["response"]["response"]["responseFormat"] == "file"
    tg = NODOS["Enviar a Telegram"]["parameters"]
    assert (tg["operation"], tg["binaryData"], tg["binaryPropertyName"]) == ("sendPhoto", True, "data")
    assert "Redactar con Groq" in tg["additionalFields"]["caption"]
    assert WORKFLOW["connections"]["Redactar con Groq"]["main"][0][0]["node"] == "Mapa de la alerta"


def test_todas_las_conexiones_apuntan_a_nodos_existentes():
    for origen, salidas in WORKFLOW["connections"].items():
        assert origen in NODOS
        for ramas in salidas.values():
            assert all(c["node"] in NODOS for rama in ramas for c in rama)


def test_resumen_diario_al_cierre_del_dia_por_telegram():
    regla = NODOS["Resumen de ayer"]["parameters"]["rule"]["interval"][0]
    assert (regla["field"], regla["triggerAtHour"], regla["triggerAtMinute"]) == ("days", 7, 0)  # resumen de ayer
    assert NODOS["Resumen del día"]["parameters"]["url"].endswith("/resumen-diario")
    # la corrida de las 7:00 no trae fecha (= ayer, hora real); solo la demo trae el reloj simulado
    assert _query("Resumen del día") == {"fecha": "={{ $json.fecha ?? '' }}"}
    [campo] = NODOS["Reloj del resumen"]["parameters"]["assignments"]["assignments"]
    assert (campo["name"], campo["type"]) == ("fecha", "string")
    assert _filtra_vacio("¿Hay fecha de resumen?", "fecha")
    assert not any(n["type"] == "n8n-nodes-base.formTrigger" for n in WORKFLOW["nodes"])
    tg = NODOS["Enviar resumen"]["parameters"]
    assert tg["text"] == "={{ $json.mensaje }}" and tg["additionalFields"]["appendAttribution"] is False
    conexiones = WORKFLOW["connections"]
    assert [conexiones[n]["main"][0][0]["node"]
            for n in ("Resumen de ayer", "Reloj del resumen", "¿Hay fecha de resumen?", "Resumen del día")] \
        == ["Resumen del día", "¿Hay fecha de resumen?", "Resumen del día", "Enviar resumen"]


def test_telegram_envia_negrilla_en_html_y_solo_si_el_texto_del_llm_es_valido():
    alerta = NODOS["Enviar a Telegram"]["parameters"]["additionalFields"]
    resumen = NODOS["Enviar resumen"]["parameters"]["additionalFields"]
    assert alerta["parse_mode"] == resumen["parse_mode"] == "HTML"
    # si Groq devuelve etiquetas que Telegram no acepta, va el mensaje de respaldo
    assert "html_valido" in alerta["caption"] and "mensaje_respaldo" in alerta["caption"]
    # si Groq repite "Vigilar" o cambia los montos, también va el texto del motor
    assert "fiel_al_motor" in alerta["caption"] and "/Vigilar/g" in alerta["caption"] and "/MXN/g" in alerta["caption"]


def test_los_nodos_que_llaman_a_la_api_se_reintentan_si_falla():
    for nombre in ("Alertas de la hora", "Alertas vencidas (demo)", "Resumen del día"):
        n = NODOS[nombre]
        assert (n.get("retryOnFail"), n.get("maxTries"), n.get("waitBetweenTries")) == (True, 3, 5000), nombre


def _filtra_vacio(nombre: str, campo: str) -> bool:
    """El nodo Filter deja pasar solo si el campo del reloj tiene texto (vacío = esa rama no hace nada)."""
    nodo = NODOS[nombre]
    [cond] = nodo["parameters"]["conditions"]["conditions"]
    return (nodo["type"] == "n8n-nodes-base.filter" and cond["leftValue"] == f"={{{{ $json.{campo} }}}}"
            and cond["operator"]["operation"] == "notEmpty")


def test_se_envia_un_mensaje_por_grupo_y_se_registra_cada_zona():
    assert NODOS["Separar alertas"]["parameters"]["fieldToSplitOut"] == "mensajes"
    cuerpo = NODOS["Marcar como enviada"]["parameters"]["jsonBody"]
    assert "$('Separar alertas').item.json.alertas" in cuerpo  # todas las zonas del grupo, cada una con su earnings


def test_los_envios_a_telegram_y_el_mapa_se_reintentan_si_se_cae_la_conexion():
    for nombre in ("Enviar a Telegram", "Enviar resumen", "Mapa de la alerta"):
        n = NODOS[nombre]
        assert (n.get("retryOnFail"), n.get("maxTries"), n.get("waitBetweenTries")) == (True, 3, 5000), nombre
