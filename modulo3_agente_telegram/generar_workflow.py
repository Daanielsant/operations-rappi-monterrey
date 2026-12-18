"""Genera workflow_n8n.json (flujo para importar en n8n) con el prompt de prompt.md.

El prompt vive en prompt.md y se copia al nodo de Groq: así el texto que se presenta y el
que corre en n8n son siempre el mismo. Ejecutar desde la raíz del repo después de editar
el prompt:
  python modulo3_agente_telegram/generar_workflow.py
"""

import json
import uuid
from pathlib import Path

CARPETA = Path(__file__).resolve().parent
RUTA_PROMPT = CARPETA / "prompt.md"
RUTA_WORKFLOW = CARPETA / "workflow_n8n.json"

URL_API = "http://127.0.0.1:8000"  # no localhost: Node lo resuelve a IPv6 (::1) y uvicorn escucha en 127.0.0.1
MODELO_GROQ = "openai/gpt-oss-120b"
# gpt-oss razona antes de escribir (~600-700 tokens) y el nodo de n8n no permite bajar ese razonamiento:
# con 800 el mensaje podía salir vacío; 3000 deja espacio de sobra.
MAX_TOKENS = 3000
CHAT_ID_PENDIENTE = "REEMPLAZAR_CON_TU_CHAT_ID"
MEMORIA_HORAS = 6  # memoria del agente: no repite la misma zona dentro de esta ventana (cámbiala en el nodo)

SEPARAR = "Separar alertas"
RELOJ = "Reloj simulado"
DEMO = "Alertas vencidas (demo)"
REDACTAR = "Redactar con Groq"
MAPA = "Mapa de la alerta"


def _campo(nodo: str, nombre: str, posicion: list[int]) -> dict:
    """Nodo Set con un campo de texto vacío para escribir a mano (reloj simulado, fecha del resumen)."""
    return {"name": nodo, "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": posicion,
            "parameters": {"assignments": {"assignments": [
                {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"rappi-alertas/{nodo}/{nombre}")), "name": nombre,
                 "value": "", "type": "string"}]}, "options": {}}}


def _http_get(nombre: str, query: dict, posicion: list[int], ruta: str = "/alertas") -> dict:
    return {"name": nombre, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": posicion,
            "parameters": {"url": f"{URL_API}{ruta}", "sendQuery": True,
                           "queryParameters": {"parameters": [{"name": k, "value": v} for k, v in query.items()]},
                           "options": {}},
            # si la API no responde (por ejemplo, Open-Meteo caído) n8n reintenta 3 veces cada 5 s
            "retryOnFail": True, "maxTries": 3, "waitBetweenTries": 5000}


def _si_tiene(nombre: str, campo: str, posicion: list[int]) -> dict:
    """Filter: deja pasar solo si el reloj tiene texto; vacío = esa rama de la demo no hace nada."""
    return {"name": nombre, "type": "n8n-nodes-base.filter", "typeVersion": 2.2, "position": posicion,
            "parameters": {"conditions": {
                "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2},
                "conditions": [{"id": f"si-{campo}", "leftValue": f"={{{{ $json.{campo} }}}}", "rightValue": "",
                                "operator": {"type": "string", "operation": "notEmpty", "singleValue": True}}],
                "combinator": "and"}, "options": {}}}


NOTA_RELOJ = ("## Demo en vivo (un solo botón)\n"
              "**Reloj simulado**: hora a simular para las alertas, por ejemplo `2026-12-20 13:00`; se envían las "
              "programadas cuya hora de envío (3 h antes de la lluvia) ya pasó.\n"
              "**Reloj del resumen**: `2026-12-21 07:00` envía el resumen del 20 (o solo un día, `2026-12-20`).\n"
              "Llena solo el que quieras probar: **la rama con el campo vacío no hace nada**.\n\n"
              "**Cada hora** y **Resumen de ayer** usan siempre la hora real.")
NOTA_RESUMEN = ("## Resumen del día anterior (7:00)\n"
                "**Resumen de ayer** corre a las 7:00 con la hora real y resume el día anterior. "
                "Para la demo usa **Reloj del resumen** con el botón **Demo en vivo**.")


# Telegram rechaza el mensaje si el HTML trae etiquetas que no conoce o sin cerrar. Se usa el texto
# de Groq solo si es html_valido (solo <b>, todas cerradas y sin "&" suelto) y fiel_al_motor (las mismas
# líneas "Vigilar" y los mismos montos en MXN que el texto del motor: si el LLM repite o se salta algo,
# se nota); si no, se envía el texto del motor (mensaje_respaldo).
CAPTION = ("={{ (() => { const t = $('" + REDACTAR + "').item.json.text || ''; "
           "const r = $('" + SEPARAR + "').item.json.mensaje_respaldo; "
           "const cuenta = (s, re) => (s.match(re) || []).length; "
           "const html_valido = t.length > 0 && !/<(?!\\/?b>)|&/.test(t) && "
           "cuenta(t, /<b>/g) === cuenta(t, /<\\/b>/g); "
           "const fiel_al_motor = cuenta(t, /Vigilar/g) === cuenta(r, /Vigilar/g) && "
           "cuenta(t, /MXN/g) === cuenta(r, /MXN/g); "
           "return html_valido && fiel_al_motor ? t : r; })() }}")


def construir_workflow(prompt: str) -> dict:
    nodos = [
        {"name": "Cada hora", "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2, "position": [0, 0],
         "parameters": {"rule": {"interval": [{"field": "hours", "hoursInterval": 1}]}}},
        {"name": "Demo en vivo", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1, "position": [0, 220],
         "parameters": {}},
        _http_get("Alertas de la hora", {"modo": "hora", "memoria_horas": str(MEMORIA_HORAS)}, [660, 0]),
        _campo(RELOJ, "ahora", [220, 220]),
        _si_tiene("¿Hay hora de alertas?", "ahora", [440, 220]),
        _http_get(DEMO, {"modo": "demo", "memoria_horas": str(MEMORIA_HORAS), "ahora": "={{ $json.ahora }}"},
                  [660, 220]),
        {"name": "Nota: reloj simulado", "type": "n8n-nodes-base.stickyNote", "typeVersion": 1,
         "position": [-60, 400], "parameters": {"content": NOTA_RELOJ, "width": 460, "height": 240}},
        # Resumen diario: a las 7:00 publica en el canal las alertas de ayer vs la lluvia que cayó.
        {"name": "Resumen de ayer", "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2, "position": [0, 680],
         "parameters": {"rule": {"interval": [{"field": "days", "triggerAtHour": 7, "triggerAtMinute": 0}]}}},
        # Demo del resumen: cuelga del mismo botón "Demo en vivo" (n8n admite un solo disparador manual).
        _campo("Reloj del resumen", "fecha", [220, 860]),
        _si_tiene("¿Hay fecha de resumen?", "fecha", [440, 860]),
        _http_get("Resumen del día", {"fecha": "={{ $json.fecha ?? '' }}"}, [660, 770], ruta="/resumen-diario"),
        {"name": "Enviar resumen", "type": "n8n-nodes-base.telegram", "typeVersion": 1.2, "position": [900, 770],
         # si se corta la conexión (Telegram o internet), reintenta 3 veces cada 5 s
         "retryOnFail": True, "maxTries": 3, "waitBetweenTries": 5000,
         "parameters": {"chatId": CHAT_ID_PENDIENTE, "text": "={{ $json.mensaje }}",
                        "additionalFields": {"appendAttribution": False, "parse_mode": "HTML"}},
         "credentials": {"telegramApi": {"id": "", "name": "Telegram"}}},
        {"name": "Nota: resumen diario", "type": "n8n-nodes-base.stickyNote", "typeVersion": 1,
         "position": [-60, 1040], "parameters": {"content": NOTA_RESUMEN, "width": 420, "height": 160}},
        {"name": SEPARAR, "type": "n8n-nodes-base.splitOut", "typeVersion": 1, "position": [900, 110],
         "parameters": {"fieldToSplitOut": "mensajes", "options": {}}},  # un mensaje por grupo de zonas
        {"name": REDACTAR, "type": "@n8n/n8n-nodes-langchain.chainLlm", "typeVersion": 1.5, "position": [1140, 110],
         "onError": "continueRegularOutput",  # si Groq falla, Telegram usa el mensaje de respaldo del motor
         # el plan gratis de Groq admite 8000 tokens por minuto (~4 mensajes): si se pasa, reintenta 3 veces cada 5 s
         "retryOnFail": True, "maxTries": 3, "waitBetweenTries": 5000,
         "parameters": {"promptType": "define",
                        "text": "=Redacta esta alerta:\n{{ JSON.stringify($json.datos_llm) }}",
                        "messages": {"messageValues": [{"type": "SystemMessagePromptTemplate", "message": prompt}]}}},
        {"name": "Groq (gpt-oss-120b)", "type": "@n8n/n8n-nodes-langchain.lmChatGroq", "typeVersion": 1,
         "position": [1140, 330],
         "parameters": {"model": MODELO_GROQ, "options": {"temperature": 0.2, "maxTokensToSample": MAX_TOKENS}},
         "credentials": {"groqApi": {"id": "", "name": "Groq"}}},
        {"name": MAPA, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": [1380, 110],
         # si se corta la conexión (Telegram o internet), reintenta 3 veces cada 5 s
         "retryOnFail": True, "maxTries": 3, "waitBetweenTries": 5000,
         "parameters": {"url": f"={{{{ $('{SEPARAR}').item.json.url_mapa }}}}",
                        "options": {"response": {"response": {"responseFormat": "file"}}}}},
        {"name": "Enviar a Telegram", "type": "n8n-nodes-base.telegram", "typeVersion": 1.2, "position": [1620, 110],
         # si se corta la conexión (Telegram o internet), reintenta 3 veces cada 5 s
         "retryOnFail": True, "maxTries": 3, "waitBetweenTries": 5000,
         "parameters": {"operation": "sendPhoto", "chatId": CHAT_ID_PENDIENTE, "binaryData": True,
                        "binaryPropertyName": "data",
                        "additionalFields": {"caption": CAPTION, "parse_mode": "HTML"}},
         "credentials": {"telegramApi": {"id": "", "name": "Telegram"}}},
        {"name": "Marcar como enviada", "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2,
         "position": [1860, 110],
         "parameters": {"method": "POST", "url": f"{URL_API}/alertas/enviadas", "sendBody": True,
                        "specifyBody": "json",
                        # registra cada zona del grupo por separado, con su earnings
                        "jsonBody": f"={{{{ JSON.stringify({{ alertas: $('{SEPARAR}').item.json.alertas }}) }}}}",
                        "options": {}}},
    ]

    def a(destino: str, tipo: str = "main") -> list:
        return [[{"node": destino, "type": tipo, "index": 0}]]

    conexiones = {
        "Cada hora": {"main": a("Alertas de la hora")},
        "Demo en vivo": {"main": [[{"node": RELOJ, "type": "main", "index": 0},
                                   {"node": "Reloj del resumen", "type": "main", "index": 0}]]},
        RELOJ: {"main": a("¿Hay hora de alertas?")},
        "¿Hay hora de alertas?": {"main": a(DEMO)},
        "Alertas de la hora": {"main": a(SEPARAR)},
        DEMO: {"main": a(SEPARAR)},
        SEPARAR: {"main": a(REDACTAR)},
        "Groq (gpt-oss-120b)": {"ai_languageModel": a(REDACTAR, "ai_languageModel")},
        REDACTAR: {"main": a(MAPA)},
        MAPA: {"main": a("Enviar a Telegram")},
        "Enviar a Telegram": {"main": a("Marcar como enviada")},
        "Resumen de ayer": {"main": a("Resumen del día")},
        "Reloj del resumen": {"main": a("¿Hay fecha de resumen?")},
        "¿Hay fecha de resumen?": {"main": a("Resumen del día")},
        "Resumen del día": {"main": a("Enviar resumen")},
    }
    for nodo in nodos:  # ids fijos: el flujo se regenera igual y la CLI de n8n puede importarlo
        nodo["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rappi-alertas/{nodo['name']}"))
    return {"id": "rappiAlertasLluvia", "name": "Rappi — Alertas operacionales por lluvia (Groq + Telegram)",
            "nodes": nodos,
            "connections": conexiones, "settings": {"executionOrder": "v1", "timezone": "America/Monterrey"},
            "active": False}


def main() -> None:
    workflow = construir_workflow(RUTA_PROMPT.read_text(encoding="utf-8").strip())
    RUTA_WORKFLOW.write_text(json.dumps(workflow, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Escrito {RUTA_WORKFLOW} ({len(workflow['nodes'])} nodos, modelo {MODELO_GROQ})")


if __name__ == "__main__":
    main()
