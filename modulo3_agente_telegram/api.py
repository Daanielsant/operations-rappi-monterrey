"""API del agente (Módulo 3): expone el motor del Módulo 2 para que n8n lo orqueste.

n8n llama a esta API, manda cada alerta a Groq para redactar el mensaje y lo envía a Telegram.
Los números (nivel, aumento, ventana, zonas secundarias) los calcula el motor; el LLM solo redacta.

  GET  /alertas?modo=hora   escanea los 7 días, programa cada alerta 3 h antes de la lluvia
                            (tabla alertas_programadas) y entrega las que ya vencieron (corrida de cada hora)
  GET  /alertas?modo=demo&ahora=AAAA-MM-DD HH:MM
                            demo en vivo con reloj simulado: entrega las programadas que vencen a esa
                            hora; sin `ahora`, salta a la hora del próximo envío
  `memoria_horas` (ambos modos): no repite la misma zona dentro de esa ventana (por defecto 6 h)
  POST /alertas/enviadas    marca como enviadas las alertas que ya llegaron a Telegram
  GET  /mapa                imagen PNG: polígonos de las zonas sobre el mapa de calles
  GET  /resumen-diario      resumen del día anterior (o de `fecha`): alertas enviadas vs la lluvia que cayó

Levantar desde la raíz del repo:
  uvicorn --app-dir modulo3_agente_telegram api:app --port 8000
"""

import sys
from dataclasses import asdict, fields, replace  # noqa: F401  (replace: usado en pruebas)
from functools import lru_cache
from pathlib import Path
from typing import Literal

import pandas as pd
from html import escape
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modulo2_motor_alertas"))

from calibracion import LIMITE_SATURACION, UMBRAL_LLUVIA_MM, calibrar, cargar_historico  # noqa: E402
from clima import ErrorClima, lluvia_del_dia, mensaje_error_clima, pronostico_por_zona  # noqa: E402
from motor import (DIAS, HORAS_EVENTOS, HORAS_PICO, MAX_SECUNDARIAS, MEMORIA_HORAS, NIVELES, OLVIDO_HORAS, ZONA_HORARIA, Alerta,  # noqa: E402
                   aumento_por_nivel, detalle_ventana, filtrar_nuevas, nivel_por_ratio, proximas_alertas, sensibilidad_zona)
from registro import RUTA_BD, cargar_estado, conectar, niveles_enviados, programar, registrar  # noqa: E402

import mapa  # noqa: E402

app = FastAPI(title="Agente de alertas operacionales — Rappi Monterrey")


def hora_monterrey() -> pd.Timestamp:
    return pd.Timestamp.now(tz=ZONA_HORARIA).tz_localize(None)


@lru_cache(maxsize=1)
def _historico() -> pd.DataFrame:
    return cargar_historico()


@lru_cache(maxsize=1)
def _calibracion():
    return calibrar(_historico())


HORAS_ALREDEDOR_CONTEXTO = 1  # horas parecidas: la hora crítica y 1 h a cada lado


def contexto_historico(zona: str, hora_critica: str) -> dict:
    """Qué pasó en marzo en horas parecidas: misma zona, hora crítica ± 1 h, con y sin lluvia."""
    d = _historico()
    hora = int(hora_critica[:2])
    d = d[(d["ZONE"] == zona) & ((d["HOUR"] - hora).abs() <= HORAS_ALREDEDOR_CONTEXTO)]
    con, sin = d[d["PRECIPITATION_MM"] >= UMBRAL_LLUVIA_MM], d[d["PRECIPITATION_MM"] == 0]
    return {"horas_similares": int(len(con)),
            "pedidos_con_lluvia": round(float(con["ORDERS"].mean())) if len(con) else None,
            "ratio_con_lluvia": round(float(con["ratio"].mean()), 2) if len(con) else None,
            "ratio_sin_lluvia": round(float(sin["ratio"].mean()), 2) if len(sin) else None,
            "pct_saturadas_con_lluvia": round(float((con["ratio"] > LIMITE_SATURACION).mean() * 100)) if len(con) else None,
            "pct_saturadas_sin_lluvia": round(float((sin["ratio"] > LIMITE_SATURACION).mean() * 100)) if len(sin) else None}


def ventana_de_accion(alerta: Alerta) -> tuple[str | None, str | None, str]:
    """(hora de aviso, primera hora pagada, fin del pago) según el reparto del motor."""
    aviso = next((d["hora"] for d in alerta.detalle_horas if d.get("incentivo") == "aviso, sin pago"), None)
    pagar_desde = next((d["hora"] for d in alerta.detalle_horas if d["aumento_mxn"] > 0), None)
    return aviso, pagar_desde, alerta.mantener_hasta


def franja(hora: str) -> str:
    """'pico' (12-14 h y 19-21 h) o 'valle', según la hora crítica de la lluvia (HH:MM)."""
    return "pico" if int(hora[:2]) in HORAS_PICO else "valle"


UMBRAL_PROBABILIDAD_BAJA = 30  # %: por debajo, el mensaje pide confirmar antes de pagar


def dia_en_palabras(fecha: pd.Timestamp, hoy: pd.Timestamp) -> str:
    dias = (fecha.normalize() - hoy.normalize()).days
    return {0: "hoy", 1: "mañana"}.get(dias, f"el {DIAS[fecha.dayofweek]} {fecha:%d-%m}")


def texto_vigilar(secundarias: list[dict]) -> str:
    """Zonas secundarias agrupadas por el nivel al que pasarían: 'A y C → CRÍTICO; B → ALTO'."""
    por_nivel: dict[str, list[str]] = {}
    for s in secundarias:
        por_nivel.setdefault(s["nivel_con_1mm"], []).append(s["zona"])
    unir = lambda zonas: zonas[0] if len(zonas) == 1 else ", ".join(zonas[:-1]) + " y " + zonas[-1]  # noqa: E731
    return "; ".join(f"{unir(zonas)} → {nivel}" for nivel, zonas in por_nivel.items())


def datos_para_llm(a: dict, hoy: pd.Timestamp) -> dict:
    """Lo justo para redactar, ya en palabras y redondeado: el LLM no tiene que calcular nada."""
    inicio, ctx = pd.Timestamp(a["inicio_lluvia"]), a["contexto_historico"]
    return {"zona": a["zona"], "nivel": a["nivel"], "dia": dia_en_palabras(inicio, hoy),
            "lluvia_desde": f"{inicio:%H:%M}", "lluvia_hasta": a["fin_lluvia"][-5:],
            "franja": franja(a["hora_critica"]), "fecha": f"{DIAS[inicio.dayofweek]} {inicio:%d-%m}",
            "precipitacion_mm": a["precipitacion_mm"], "probabilidad_pct": a["probabilidad_pct"],
            "probabilidad_baja": a["probabilidad_pct"] < UMBRAL_PROBABILIDAD_BAJA,
            "pago_normal": a["pago_normal"], "pago_recomendado": a["pago_recomendado"],
            "aumento_mxn": a["aumento_mxn"], "aviso": a["aviso"] or "de inmediato",
            "pagar_desde": a["pagar_desde"], "pagar_hasta": a["pagar_hasta"],
            "pedidos_por_repartidor_normal": round(a["ratio_base"], 1),
            "pedidos_por_repartidor_con_lluvia": round(a["ratio_proyectado"], 1),
            "historico": {"horas_similares": ctx["horas_similares"],
                          "pct_saturadas_con_lluvia": ctx["pct_saturadas_con_lluvia"],
                          "pct_saturadas_sin_lluvia": ctx["pct_saturadas_sin_lluvia"]},
            "sensibilidad": con_frase(sensibilidad_zona(a["zona"], _calibracion())),
            "vigilar": texto_vigilar(a["zonas_secundarias"])}


# Sensibilidad en palabras simples (para el mensaje). Los factores (×2.46 vs ×1.58 de la ciudad)
# quedan en los datos para justificarla, pero no se muestran: el mensaje es para leerse en segundos.
FRASE_SENSIBILIDAD = {
    "alta": "muy sensible a la lluvia, se satura mucho más rápido que el resto de la ciudad",
    "media": "algo sensible a la lluvia, se satura un poco más rápido que el resto de la ciudad",
    "normal": "con lluvia se satura igual que el resto de la ciudad",
}


def con_frase(sensibilidad: dict) -> dict:
    return {**sensibilidad, "frase": FRASE_SENSIBILIDAD[sensibilidad["nivel"]]}


def _avisar(aviso: str) -> str:
    return "ya" if aviso == "de inmediato" else aviso


def _avisar(aviso: str) -> str:
    return "ya" if aviso == "de inmediato" else f"a las {aviso}"


def _recomendaciones(lluvias: list[dict]) -> list[str]:
    """Una línea por franja: primero la hora pico, después la valle (cada una en orden de hora).
    Con una sola franja va sin número; con varias, numeradas 1, 2, ..."""
    orden = sorted(lluvias, key=lambda x: (x["franja"] != "pico", x["pagar_desde"]))
    return [f"{f'{i}. ' if len(orden) > 1 else ''}Para la franja de las {x['pagar_desde']} a {x['pagar_hasta']} que es hora <b>{x['franja'].upper()}</b> "
            f"(probabilidad de lluvia {x['probabilidad_pct']} %), subir el earnings <b>+{x['aumento_mxn']} MXN</b> "
            f"({x['pago_normal']} → {x['pago_recomendado']} MXN). Avisar {_avisar(x['aviso'])}."
            for i, x in enumerate(orden, start=1)]


def _texto_alerta(titulo: str, zonas: list[tuple[str, list[dict]]], vigilar: str) -> str:
    """Texto final (mismo formato que prompt.md): una zona va directo; varias, como 'Zona 1. ...'."""
    if len(zonas) == 1:  # una zona: cada parte separada por una línea en blanco
        partes = [titulo, "Recomendamos lo siguiente para la operación de Rappi en la zona:"] + _recomendaciones(zonas[0][1])
        if vigilar:
            partes.append(f"<b>Vigilar:</b> {escape(vigilar)}")
        return "\n\n".join(partes)
    else:
        lineas = [titulo, "Recomendamos lo siguiente para la operación de Rappi en cada zona:"]
        for i, (zona, lluvias) in enumerate(zonas, start=1):
            lineas += [f"<b>Zona {i}. {escape(zona)}:</b>"] + _recomendaciones(lluvias)
    if vigilar:
        lineas.append(f"<b>Vigilar:</b> {escape(vigilar)}")
    return "\n".join(lineas)


def mensaje_respaldo(d: dict) -> str:
    """Una zona con una lluvia, sin LLM (n8n lo envía si Groq falla)."""
    return _texto_alerta(f"<b>{d['nivel']} · {escape(d['zona'])} · {d['fecha']}</b>", [(d["zona"], [d])], d["vigilar"])


def texto_espera(alertas: list[dict]) -> str:
    """'Se espera: ~59 pedidos/h · ratio 3.2 (normal 1.4)'; con varias zonas o lluvias, rangos."""
    pedidos = [a["contexto_historico"]["pedidos_con_lluvia"] for a in alertas
               if a["contexto_historico"]["pedidos_con_lluvia"] is not None]
    ratio = _rango([a["datos_llm"]["pedidos_por_repartidor_con_lluvia"] for a in alertas])
    normal = _rango([a["datos_llm"]["pedidos_por_repartidor_normal"] for a in alertas])
    partes = ([f"~{_rango(pedidos)} pedidos/h"] if pedidos else []) + [f"ratio {ratio} (normal {normal})"]
    return "Se espera: " + " · ".join(partes)


def para_el_agente(alerta: Alerta, secundarias: list[dict], envio: pd.Timestamp, hoy: pd.Timestamp,
                   base_url: str = "http://127.0.0.1:8000/") -> dict:
    aviso, pagar_desde, pagar_hasta = ventana_de_accion(alerta)
    datos = {**asdict(alerta), "envio": f"{envio:%Y-%m-%d %H:%M}",
             "aumento_mxn": alerta.pago_recomendado - alerta.pago_normal,
             "aviso": aviso, "pagar_desde": pagar_desde, "pagar_hasta": pagar_hasta,
             "zonas_secundarias": secundarias,
             "contexto_historico": contexto_historico(alerta.zona, alerta.hora_critica)}
    datos["datos_llm"] = datos_para_llm(datos, hoy)
    datos["mensaje_respaldo"] = mensaje_respaldo(datos["datos_llm"])
    d = datos["datos_llm"]
    datos["url_mapa"] = f"{base_url}mapa?" + urlencode({
        "zona": alerta.zona, "nivel": alerta.nivel, "vigilar": ",".join(s["zona"] for s in secundarias),
        "sensibilidad": d["sensibilidad"]["nivel"], "espera": texto_espera([datos]),
        "subtitulo": f"Lluvia {d['dia']} de {d['lluvia_desde']} a {d['lluvia_hasta']} ({d['precipitacion_mm']} mm/h)"})
    return datos


# --- Mensajes agrupados --------------------------------------------------------------------
# Las zonas con el mismo nivel, la misma lluvia (inicio y fin), el mismo aviso y la misma franja de pago
# van en un solo mensaje con una sola imagen; solo cambia el earnings de cada zona. El registro en
# alertas.db sigue siendo una fila por zona (el mensaje lleva la lista de alertas individuales).

def _clave_grupo(a: dict) -> tuple:
    return a["nivel"], a["inicio_lluvia"], a["fin_lluvia"], a["aviso"], a["pagar_desde"], a["pagar_hasta"]


def _rango(valores: list) -> str:
    """'85' si todos son iguales; '46 a 61' si no."""
    bajo, alto = min(valores), max(valores)
    return f"{bajo}" if bajo == alto else f"{bajo} a {alto}"


def _vigilar_del_grupo(alertas: list[dict], zonas: list[str]) -> list[dict]:
    """Zonas secundarias de todo el grupo, sin las del grupo y sin repetir (queda el nivel más alto)."""
    por_zona: dict[str, dict] = {}
    for a in alertas:
        for sec in a["zonas_secundarias"]:
            previa = por_zona.get(sec["zona"])
            if sec["zona"] not in zonas and (previa is None or NIVELES[sec["nivel_con_1mm"]] > NIVELES[previa["nivel_con_1mm"]]):
                por_zona[sec["zona"]] = sec
    return sorted(por_zona.values(), key=lambda s: -NIVELES[s["nivel_con_1mm"]])[:MAX_SECUNDARIAS]


def datos_del_grupo(alertas: list[dict]) -> dict:
    """Lo que el LLM necesita para redactar un mensaje de varias zonas (ya redondeado y en palabras)."""
    d = [a["datos_llm"] for a in alertas]
    zonas = [x["zona"] for x in d]
    # "muy sensibles a la lluvia: Santiago y Carretera Nacional; algo sensibles a la lluvia: Santa Catarina"
    sensibles = []
    for nivel, texto in (("alta", "muy sensibles a la lluvia"), ("media", "algo sensibles a la lluvia")):
        nombres = [x["zona"] for x in d if x["sensibilidad"]["nivel"] == nivel]
        if nombres:
            sensibles.append(f"{texto}: " + (nombres[0] if len(nombres) == 1
                                             else ", ".join(nombres[:-1]) + " y " + nombres[-1]))
    return {"nivel": d[0]["nivel"], "n_zonas": len(d), "dia": d[0]["dia"],
            "lluvia_desde": d[0]["lluvia_desde"], "lluvia_hasta": d[0]["lluvia_hasta"],
            "franja": "pico" if any(x["franja"] == "pico" for x in d) else "valle", "fecha": d[0]["fecha"],
            "precipitacion_max_mm": max(x["precipitacion_mm"] for x in d),
            "probabilidad_pct": _rango([x["probabilidad_pct"] for x in d]),
            "probabilidad_baja": any(x["probabilidad_baja"] for x in d),
            "aviso": d[0]["aviso"], "pagar_desde": d[0]["pagar_desde"], "pagar_hasta": d[0]["pagar_hasta"],
            "zonas": [{"zona": x["zona"], "pago_normal": x["pago_normal"], "pago_recomendado": x["pago_recomendado"],
                       "aumento_mxn": x["aumento_mxn"], "probabilidad_pct": x["probabilidad_pct"]} for x in d],
            "pedidos_por_repartidor_con_lluvia": _rango([x["pedidos_por_repartidor_con_lluvia"] for x in d]),
            "pedidos_por_repartidor_normal": _rango([x["pedidos_por_repartidor_normal"] for x in d]),
            "sensibles": "; ".join(sensibles),
            "vigilar": texto_vigilar(_vigilar_del_grupo(alertas, zonas))}


def mensaje_respaldo_grupo(d: dict) -> str:
    """Varias zonas con la misma franja y el mismo aviso, sin LLM: la franja va una sola vez arriba y
    debajo una línea por zona con su earnings."""
    lineas = [f"<b>{d['nivel']} · {d['n_zonas']} zonas · {d['fecha']}</b>",
              "Recomendamos lo siguiente para la operación de Rappi en cada zona.",
              f"Para la franja de las {d['pagar_desde']} a {d['pagar_hasta']} que es hora <b>{d['franja'].upper()}</b>, "
              f"avisar {_avisar(d['aviso'])}:"]
    for i, z in enumerate(d["zonas"], start=1):  # una línea en blanco antes de cada zona, para leerlas rápido
        lineas += ["", f"<b>Zona {i}. {escape(z['zona'])}:</b> subir el earnings <b>+{z['aumento_mxn']} MXN</b> "
                       f"({z['pago_normal']} → {z['pago_recomendado']} MXN), probabilidad de lluvia {z['probabilidad_pct']} %."]
    if d["vigilar"]:
        lineas += ["", f"<b>Vigilar:</b> {escape(d['vigilar'])}"]
    return "\n".join(lineas)


# --- Varias lluvias de una zona el mismo día ------------------------------------------------
# Van en un solo mensaje: una línea por lluvia con su hora, si es pico o valle, su nivel y su earnings.

def _vigilar_del_dia(alertas: list[dict], zona: str) -> list[dict]:
    """Zonas a vigilar de todas las lluvias del día: las 3 de mayor nivel (como en una alerta sola)."""
    return _vigilar_del_grupo(alertas, [zona])


def datos_del_dia(alertas: list[dict]) -> dict:
    """Lo que el LLM necesita para redactar el mensaje de una zona con varias lluvias en el día."""
    d = [a["datos_llm"] for a in alertas]
    peor = max(d, key=lambda x: (NIVELES[x["nivel"]], x["pedidos_por_repartidor_con_lluvia"]))
    campos = ("lluvia_desde", "lluvia_hasta", "franja", "nivel", "precipitacion_mm", "probabilidad_pct",
              "pago_normal", "pago_recomendado", "aumento_mxn", "aviso", "pagar_desde", "pagar_hasta")
    franjas = list(dict.fromkeys(x["franja"].capitalize() for x in d))
    return {"zona": peor["zona"], "nivel": peor["nivel"], "dia": d[0]["dia"], "n_lluvias": len(d),
            "fecha": d[0]["fecha"], "franjas": " y ".join(franjas),
            "lluvias": [{k: x[k] for k in campos} for x in d],
            "probabilidad_baja": any(x["probabilidad_baja"] for x in d),
            "pedidos_por_repartidor_con_lluvia": peor["pedidos_por_repartidor_con_lluvia"],
            "pedidos_por_repartidor_normal": peor["pedidos_por_repartidor_normal"],
            "historico": peor["historico"], "sensibilidad": peor["sensibilidad"],
            "vigilar": texto_vigilar(_vigilar_del_dia(alertas, peor["zona"]))}


def mensaje_respaldo_dia(d: dict) -> str:
    """Una zona con varias lluvias el mismo día, sin LLM: una línea por franja (pico primero)."""
    return _texto_alerta(f"<b>{d['nivel']} · {escape(d['zona'])} · {d['fecha']}</b>", [(d["zona"], d["lluvias"])],
                         d["vigilar"])


def mensaje_del_dia(alertas: list[dict], base_url: str) -> dict:
    d = datos_del_dia(alertas)
    url = f"{base_url}mapa?" + urlencode({
        "zona": d["zona"], "nivel": d["nivel"],
        "vigilar": ",".join(s["zona"] for s in _vigilar_del_dia(alertas, d["zona"])),
        "sensibilidad": d["sensibilidad"]["nivel"], "espera": texto_espera(alertas),
        "subtitulo": f"Lluvias {d['dia']}: " + " y ".join(f"{x['lluvia_desde']}-{x['lluvia_hasta']} ({x['franja']})"
                                                         for x in d["lluvias"])})
    return {"nivel": d["nivel"], "zonas": [d["zona"]], "alertas": alertas, "datos_llm": d,
            "mensaje_respaldo": mensaje_respaldo_dia(d), "url_mapa": url}


MAX_ZONAS_POR_MENSAJE = 4


def agrupar_mensajes(alertas: list[dict], base_url: str) -> list[dict]:
    """Un mensaje por grupo (CRÍTICO primero). Una zona sola conserva su mensaje y su mapa de siempre.

    Si una zona tiene varias lluvias el mismo día, van juntas en un mensaje propio (mensaje_del_dia).
    """
    por_dia: dict[tuple, list[dict]] = {}
    for a in alertas:
        por_dia.setdefault((a["zona"], a["inicio_lluvia"][:10]), []).append(a)
    mensajes = [mensaje_del_dia(sorted(lista, key=lambda a: a["inicio_lluvia"]), base_url)
                for lista in por_dia.values() if len(lista) > 1]
    sueltas = [lista[0] for lista in por_dia.values() if len(lista) == 1]
    grupos: dict[tuple, list[dict]] = {}
    for a in sueltas:
        grupos.setdefault(_clave_grupo(a), []).append(a)
    lotes = []
    for clave, todos in sorted(grupos.items(), key=lambda g: (-NIVELES[g[0][0]], g[0][1])):
        todos = sorted(todos, key=lambda a: -a["aumento_mxn"])  # la zona que más necesita, primero
        # hasta 4 zonas por mensaje: así el texto cabe en el pie de foto de Telegram (1024 caracteres)
        lotes += [todos[i:i + MAX_ZONAS_POR_MENSAJE] for i in range(0, len(todos), MAX_ZONAS_POR_MENSAJE)]
    for miembros in lotes:
        zonas = [a["zona"] for a in miembros]
        if len(miembros) == 1:
            a = miembros[0]
            mensajes.append({"nivel": a["nivel"], "zonas": zonas, "alertas": miembros, "datos_llm": a["datos_llm"],
                             "mensaje_respaldo": a["mensaje_respaldo"], "url_mapa": a["url_mapa"]})
            continue
        d = datos_del_grupo(miembros)
        url = f"{base_url}mapa?" + urlencode({
            "zona": ",".join(zonas), "nivel": d["nivel"],
            "vigilar": ",".join(s["zona"] for s in _vigilar_del_grupo(miembros, zonas)),
            "espera": texto_espera(miembros),
            "subtitulo": f"Lluvia {d['dia']} de {d['lluvia_desde']} a {d['lluvia_hasta']} "
                         f"(hasta {d['precipitacion_max_mm']} mm/h)"})
        mensajes.append({"nivel": d["nivel"], "zonas": zonas, "alertas": miembros, "datos_llm": d,
                         "mensaje_respaldo": mensaje_respaldo_grupo(d), "url_mapa": url})
    return sorted(mensajes, key=lambda m: (-NIVELES[m["nivel"]], m["alertas"][0]["inicio_lluvia"]))


def fin_del_pago(alerta: Alerta) -> pd.Timestamp:
    """Hora en que termina el incentivo (`mantener_hasta`, solo HH:MM) en la fecha de la lluvia."""
    inicio = pd.Timestamp(alerta.inicio_lluvia)
    fin = pd.Timestamp(f"{inicio:%Y-%m-%d} {alerta.mantener_hasta}")
    return fin if fin > inicio else fin + pd.Timedelta(days=1)  # el pago cruza la medianoche


def ya_enviada(alerta: Alerta, enviados: dict) -> bool:
    """El mismo evento (zona + inicio de la lluvia) ya está en el historial con este nivel o uno mayor."""
    niveles = enviados.get((alerta.zona, alerta.inicio_lluvia), set())
    return any(NIVELES[n] >= NIVELES[alerta.nivel] for n in niveles)


def sin_repetir(items: list[tuple], ahora: pd.Timestamp, memoria_horas: int = MEMORIA_HORAS) -> list[tuple]:
    """Quita lo ya enviado. Dos controles con alertas.db:
    1. Historial completo: un evento ya enviado nunca se repite (solo si sube de nivel).
    2. Memoria del agente: tampoco se repite la misma zona dentro de `memoria_horas`.
    """
    con = conectar(RUTA_BD)
    enviados = niveles_enviados(con)
    estado = cargar_estado(con, ahora, max(OLVIDO_HORAS, memoria_horas))
    con.close()
    items = [item for item in items if not ya_enviada(item[1], enviados)]
    # cada lluvia contra el historial; dos lluvias del mismo día que salen juntas no se bloquean entre sí
    return [item for item in items if filtrar_nuevas([item[1]], estado, ahora, memoria_horas)[0]]


def leer_reloj(modo: str, ahora: str | None) -> pd.Timestamp | None:
    """Reloj simulado de la demo ('' o None = sin reloj). Solo vale en modo demo."""
    if not ahora:
        return None
    if modo != "demo":
        raise HTTPException(status_code=422, detail="el reloj simulado (ahora) solo vale en modo demo")
    try:
        return pd.Timestamp(ahora).floor("min")
    except ValueError as error:
        raise HTTPException(status_code=422, detail=f"ahora debe ser AAAA-MM-DD HH:MM, llegó: {ahora!r}") from error


@app.get("/alertas")
def alertas(request: Request, modo: Literal["hora", "demo"] = "hora",
            ahora: str | None = Query(None, description="reloj simulado de la demo: AAAA-MM-DD HH:MM"),
            memoria_horas: int = Query(MEMORIA_HORAS, ge=1, le=72)) -> dict:
    reloj = leer_reloj(modo, ahora)
    try:
        return _alertas(modo, hora_monterrey(), _calibracion(), str(request.base_url), reloj, memoria_horas)
    except ErrorClima as error:  # Open-Meteo caído: n8n recibe un 503 con el motivo, no un falso "sin alertas"
        raise HTTPException(status_code=503, detail=mensaje_error_clima(error)) from error


def _alertas(modo: str, ahora: pd.Timestamp, cal, base_url: str, reloj: pd.Timestamp | None = None,
             memoria_horas: int = MEMORIA_HORAS) -> dict:
    # 1. Escanea la semana con el pronóstico real y programa cada alerta 3 h antes de su lluvia.
    resumen, _ = pronostico_por_zona(HORAS_EVENTOS)
    items, _ = proximas_alertas(resumen, cal, ahora)
    con = conectar(RUTA_BD)
    programar(con, [(envio, a) for envio, a, _ in items], ahora)
    con.close()
    # 2. Entrega las que ya vencieron: a la hora real, o al reloj simulado de la demo.
    if reloj is None:
        reloj = items[0][0] if modo == "demo" and items else ahora  # demo sin reloj: salta al próximo envío
    # vencida = ya llegó su hora de envío y el pago del incentivo no ha terminado (avisar después no sirve)
    vencidas = [it for it in items if it[0] <= reloj < fin_del_pago(it[1])]
    dias = {(a.zona, a.inicio_lluvia[:10]) for _, a, _ in vencidas}
    ya = {id(it) for it in vencidas}  # + las demás lluvias de ese día en esa zona: van en el mismo mensaje
    vencidas += [it for it in items if id(it) not in ya and (it[1].zona, it[1].inicio_lluvia[:10]) in dias
                 and reloj < fin_del_pago(it[1])]
    vencidas = sin_repetir(vencidas, reloj, memoria_horas)
    siguiente = next((it for it in items if it[0] > reloj), None)
    return {"modo": modo, "evaluado": f"{ahora:%Y-%m-%d %H:%M}", "reloj": f"{reloj:%Y-%m-%d %H:%M}",
            "memoria_horas": memoria_horas,
            "proxima_programada": ({"zona": siguiente[1].zona, "envio": f"{siguiente[0]:%Y-%m-%d %H:%M}"}
                                   if siguiente else None),
            "alertas": (lista := [para_el_agente(a, sec, envio, reloj, base_url) for envio, a, sec in vencidas]),
            "mensajes": agrupar_mensajes(lista, base_url)}


class Enviadas(BaseModel):
    alertas: list[dict]


CAMPOS_ALERTA = {f.name for f in fields(Alerta)}


@app.post("/alertas/enviadas")
def marcar_enviadas(cuerpo: Enviadas) -> dict:
    alertas_enviadas = [Alerta(**{k: v for k, v in a.items() if k in CAMPOS_ALERTA}) for a in cuerpo.alertas]
    con = conectar(RUTA_BD)
    enviados = niveles_enviados(con)  # registrar dos veces la misma alerta no la duplica
    alertas_enviadas = [a for a in alertas_enviadas if not ya_enviada(a, enviados)]
    registrar(con, alertas_enviadas, hora_monterrey(), "agente n8n + Telegram")
    con.close()
    return {"registradas": len(alertas_enviadas)}


@app.get("/mapa", responses={200: {"content": {"image/png": {}}}})
def mapa_de_alerta(zona: str = Query(..., description="una zona o varias separadas por coma"),
                   nivel: Literal["MEDIO", "ALTO", "CRÍTICO"] = Query(...),
                   vigilar: str = "", subtitulo: str = Query("", max_length=120),
                   sensibilidad: Literal["", "alta", "media", "normal"] = "",
                   espera: str = Query("", max_length=120)) -> Response:
    zonas = [z for z in zona.split(",") if z]
    desconocidas = [z for z in zonas if z not in mapa.poligonos()]
    if not zonas or desconocidas:
        raise HTTPException(status_code=404, detail=f"zona desconocida: {', '.join(desconocidas) or zona!r}")
    zonas_vigilar = [z for z in vigilar.split(",") if z in mapa.poligonos()]
    return Response(content=mapa.dibujar_mapa(zonas, nivel, zonas_vigilar, subtitulo, sensibilidad, espera),
                    media_type="image/png")


# --- Resumen diario -------------------------------------------------------------------------
# El impacto "real" se mide con la lluvia que cayó (Open-Meteo): con ella se recalcula el ratio
# con la misma fórmula del motor. Los pedidos y repartidores reales del día no llegan a este
# sistema; con esos datos se reemplazaría el ratio recalculado por el observado.

MARGEN_SIN_ALERTA_H = 1  # una lluvia a 1 h o menos de una alerta de la misma zona ya estaba cubierta


def _observado(zona: str, filas: pd.DataFrame, cal) -> tuple[float, str, float]:
    """(lluvia máxima, nivel, pedidos por repartidor) con la lluvia que cayó en esas horas."""
    detalle = detalle_ventana(zona, filas, cal)
    ratio = max(h["ratio_con_lluvia"] for h in detalle)
    lluvia = max(h["lluvia_mm"] for h in detalle)
    nivel = nivel_por_ratio(ratio) if lluvia >= UMBRAL_LLUVIA_MM else "BAJO"
    return lluvia, nivel, ratio


def _cobertura(pagado: int, necesario: int) -> str:
    """¿El earnings pagado alcanzó para la demanda que estimaba la lluvia real?"""
    if necesario == 0:
        return "sobró"  # casi no llovió: el aumento no hacía falta
    return "cubrió" if pagado >= necesario else "faltó"


def _resultado(nivel: str, nivel_observado: str) -> str:
    if NIVELES[nivel_observado] == NIVELES[nivel]:
        return "se cumplió"
    if nivel_observado == "BAJO":
        return "llovió menos"
    return "fue más fuerte" if NIVELES[nivel_observado] > NIVELES[nivel] else "fue más leve"


def resumen_del_dia(fecha: pd.Timestamp, ahora: pd.Timestamp, lluvia: pd.DataFrame,
                    enviadas: list[dict], cal) -> dict:
    """Alertas enviadas para ese día vs la lluvia observada, más las lluvias que pasaron sin alerta."""
    observada = lluvia[lluvia["hora"] < ahora.floor("h")]  # solo las horas que ya pasaron
    alertas = []
    for a in enviadas:
        inicio, fin = pd.Timestamp(a["inicio_lluvia"]), pd.Timestamp(a["fin_lluvia"])
        filas = observada[(observada["zona"] == a["zona"]) & observada["hora"].between(inicio, fin)]
        fila = {"zona": a["zona"], "nivel": a["nivel"], "inicio_lluvia": a["inicio_lluvia"][-5:],
                "lluvia_pronosticada_mm": a["precipitacion_mm"],
                "pedidos_por_repartidor_proyectado": round(a["ratio_proyectado"], 1),
                "aumento_mxn": a["aumento_mxn"]}
        if filas.empty:
            alertas.append({**fila, "resultado": "pendiente"})
            continue
        mm, nivel_obs, ratio = _observado(a["zona"], filas, cal)
        # el aumento que pedía la lluvia que cayó, con la misma regla del motor (pago normal × % del nivel)
        necesario = aumento_por_nivel(nivel_obs, cal, a["pago_normal"]) if nivel_obs != "BAJO" else 0
        alertas.append({**fila, "lluvia_observada_mm": mm, "nivel_observado": nivel_obs,
                        "pedidos_por_repartidor_observado": round(ratio, 1),
                        "resultado": _resultado(a["nivel"], nivel_obs), "aumento_necesario_mxn": necesario,
                        "cobertura": _cobertura(a["aumento_mxn"], necesario)})

    sin_alerta = []
    for zona, filas in observada[observada["precipitacion_max_mm"] >= UMBRAL_LLUVIA_MM].groupby("zona"):
        cubiertas = [(pd.Timestamp(a["inicio_lluvia"]) - pd.Timedelta(hours=MARGEN_SIN_ALERTA_H),
                      pd.Timestamp(a["fin_lluvia"]) + pd.Timedelta(hours=MARGEN_SIN_ALERTA_H))
                     for a in enviadas if a["zona"] == zona]
        libres = filas[[not any(d <= h <= h2 for d, h2 in cubiertas) for h in filas["hora"]]]
        for _, hora in libres.iterrows():
            mm, nivel, _ = _observado(zona, libres[libres["hora"] == hora["hora"]], cal)
            if nivel != "BAJO":
                sin_alerta.append({"zona": zona, "hora": f"{hora['hora']:%H:%M}", "lluvia_mm": mm, "nivel": nivel})
                break  # una línea por zona: la primera hora que habría alertado

    datos = {"fecha": f"{fecha:%Y-%m-%d}", "comparado_con_lluvia_real": True,
             "alertas": alertas, "sin_alerta": sin_alerta}
    datos["mensaje"] = mensaje_resumen(fecha, datos)
    return datos


NOTA_SIN_LLUVIA_REAL = ("<i>No se pudo comparar con la lluvia real (Open-Meteo no respondió); "
                        "vuelve a pedir el resumen más tarde.</i>")


def resumen_sin_lluvia_real(fecha: pd.Timestamp, enviadas: list[dict], motivo: str) -> dict:
    """Resumen de respaldo cuando Open-Meteo falla: solo las alertas enviadas, sin decir si se cumplieron."""
    alertas = [{"zona": a["zona"], "nivel": a["nivel"], "inicio_lluvia": a["inicio_lluvia"][-5:],
                "lluvia_pronosticada_mm": a["precipitacion_mm"],
                "pedidos_por_repartidor_proyectado": round(a["ratio_proyectado"], 1),
                "aumento_mxn": a["aumento_mxn"], "resultado": "sin comparar"} for a in enviadas]
    titulo = f"<b>RESUMEN · {DIAS[fecha.dayofweek]} {fecha:%d-%m}</b>"
    if alertas:
        lineas = [titulo, _plural(len(alertas), "alerta") + (" enviada" if len(alertas) == 1 else " enviadas"), ""]
        lineas += [f"<b>{escape(a['zona'])}</b> ({a['nivel']}): lluvia {a['inicio_lluvia']} · "
                   f"se pagaron +{a['aumento_mxn']} MXN" for a in alertas]
    else:  # sin la lluvia real no se puede afirmar que no llovió
        lineas = [titulo, "Sin alertas enviadas."]
    mensaje = "\n".join(lineas + ["", NOTA_SIN_LLUVIA_REAL])
    return {"fecha": f"{fecha:%Y-%m-%d}", "comparado_con_lluvia_real": False, "motivo": motivo,
            "alertas": alertas, "sin_alerta": [], "mensaje": mensaje}


ORDEN_RESULTADOS = ("se cumplió", "fue más fuerte", "fue más leve", "llovió menos", "pendiente")
# cómo se lee cada resultado en el conteo del mensaje
CONTEO = {"se cumplió": "acertadas", "fue más fuerte": "llovió más", "fue más leve": "llovió menos",
          "llovió menos": "casi no llovió", "pendiente": "pendientes"}
NOTA_FUENTES = "<i>Lluvia real de Open-Meteo; demanda estimada con el histórico, no la real del día.</i>"


def _plural(n: int, palabra: str) -> str:
    return f"{n} {palabra}" + ("s" if n != 1 else "")


def _linea_alerta(a: dict) -> str:
    """Una línea por zona: qué pasó con la lluvia y si el earnings alcanzó."""
    zona = f"<b>{escape(a['zona'])}</b> ({a['nivel']})"
    if a["resultado"] == "pendiente":
        return f"{zona}: la lluvia de las {a['inicio_lluvia']} aún no llega"
    que_paso = {"se cumplió": "acertó", "fue más fuerte": f"llovió más, quedó {a['nivel_observado']}",
                "fue más leve": f"llovió menos, quedó {a['nivel_observado']}",
                "llovió menos": "casi no llovió"}[a["resultado"]]
    pagado, necesario = a["aumento_mxn"], a["aumento_necesario_mxn"]
    if a["cobertura"] == "sobró":
        return f"{zona}: {que_paso} · sobraron +{pagado} MXN"
    if a["cobertura"] == "faltó":
        return f"{zona}: {que_paso} · el earnings se quedó corto, faltaron +{necesario - pagado} MXN"
    sobra = f", sobraron +{pagado - necesario} MXN" if pagado > necesario else f" (+{pagado} MXN)"
    return f"{zona}: {que_paso} · el earnings cubrió la demanda{sobra}"


def mensaje_resumen(fecha: pd.Timestamp, d: dict) -> str:
    """Resumen en HTML de Telegram para dummies: conteo y una línea por zona, sin números técnicos."""
    titulo = f"<b>RESUMEN · {DIAS[fecha.dayofweek]} {fecha:%d-%m}</b>"
    if not d["alertas"]:
        return titulo + "\nSin alertas ni lluvias que afectaran la operación."
    resultados = [a["resultado"] for a in d["alertas"]]
    if resultados and set(resultados) == {"se cumplió"}:  # todas se cumplieron: se celebra
        titulo = f"😊🎉 {titulo}\n<b>Se cumplieron las métricas esperadas</b>"
    conteo = "".join(f" · {CONTEO[r]} {resultados.count(r)}" for r in ORDEN_RESULTADOS if r in resultados)
    lineas = [titulo, _plural(len(resultados), "alerta") + conteo, ""]
    lineas += [_linea_alerta(a) for a in d["alertas"]]
    return "\n".join(lineas + ["", NOTA_FUENTES])


def alertas_enviadas_del_dia(fecha: pd.Timestamp) -> list[dict]:
    """La última alerta enviada de cada evento (zona + inicio) cuya lluvia era ese día."""
    con = conectar(RUTA_BD)
    filas = con.execute(
        "SELECT * FROM alertas WHERE substr(inicio_lluvia, 1, 10) = ? ORDER BY id",
        (f"{fecha:%Y-%m-%d}",)).fetchall()
    con.close()
    ultima = {(f["zona"], f["inicio_lluvia"]): dict(f) for f in filas}
    return sorted(ultima.values(), key=lambda a: (a["inicio_lluvia"], a["zona"]))


@app.get("/resumen-diario")
def resumen_diario(fecha: str | None = Query(
        None, description="AAAA-MM-DD = resumen de ese día; AAAA-MM-DD HH:MM = reloj simulado "
                          "(resume el día anterior, como la corrida de las 7:00); vacío = ayer")) -> dict:
    ahora = hora_monterrey()
    try:
        valor = pd.Timestamp(fecha) if fecha else None
    except ValueError as error:
        raise HTTPException(status_code=422,
                            detail=f"fecha debe ser AAAA-MM-DD o AAAA-MM-DD HH:MM, llegó: {fecha!r}") from error
    if valor is not None and " " not in fecha.strip():  # solo fecha: el resumen de ese día
        dia = valor.normalize()
    else:  # vacío o reloj simulado (con hora): el día anterior, ya completo (n8n lo pide a las 7:00)
        ahora = valor if valor is not None else ahora
        dia = ahora.normalize() - pd.Timedelta(days=1)
    enviadas = alertas_enviadas_del_dia(dia)
    try:
        lluvia = lluvia_del_dia(f"{dia:%Y-%m-%d}")
    except ErrorClima as error:  # sin la lluvia real el resumen sale igual, solo con lo enviado
        return resumen_sin_lluvia_real(dia, enviadas, mensaje_error_clima(error))
    return resumen_del_dia(dia, ahora, lluvia, enviadas, _calibracion())
