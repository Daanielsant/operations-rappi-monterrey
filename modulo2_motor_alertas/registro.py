"""Registro de alertas enviadas en una base de datos SQL (SQLite).

Cada alerta enviada se guarda como una fila de la tabla `alertas`. Sirve para dos cosas:
  1. Memoria del agente: el motor consulta las alertas recientes para no repetir la misma zona
     dentro de la ventana configurable (MEMORIA_HORAS en motor.py).
  2. Auditar: el historial completo queda guardado (no se borra al pasar las 24 h).

Las alertas que `--alertas` deja listas para el futuro van en otra tabla, `alertas_programadas`:
una fila por evento (zona + inicio de la lluvia), con la hora en que debe enviarse (3 h antes de
la lluvia). Están separadas para que una alerta programada no cuente como enviada.

SQLite viene incluido en Python: no requiere servidor ni instalación. En producción la
misma tabla puede vivir en PostgreSQL sin cambiar la lógica del motor.
"""

import sqlite3
from pathlib import Path

import pandas as pd

RUTA_BD = Path(__file__).resolve().parent / "alertas.db"

ESQUEMA = """
CREATE TABLE IF NOT EXISTS alertas (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    enviada_en        TEXT    NOT NULL,   -- hora en que el motor envió la alerta
    fuente            TEXT    NOT NULL,   -- Open-Meteo o zona elegida
    zona              TEXT    NOT NULL,
    nivel             TEXT    NOT NULL,   -- ALTO o CRÍTICO
    intensidad        TEXT    NOT NULL,   -- moderada o fuerte
    inicio_lluvia     TEXT    NOT NULL,   -- identifica el evento junto con la zona
    fin_lluvia        TEXT    NOT NULL,
    precipitacion_mm  REAL    NOT NULL,
    probabilidad_pct  INTEGER NOT NULL,
    hora_critica      TEXT    NOT NULL,
    ratio_base        REAL    NOT NULL,
    ratio_proyectado  REAL    NOT NULL,
    pago_normal       INTEGER NOT NULL,
    pago_recomendado  INTEGER NOT NULL,
    aumento_mxn       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alertas_zona_inicio ON alertas (zona, inicio_lluvia);

CREATE TABLE IF NOT EXISTS alertas_programadas (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    programada_para   TEXT    NOT NULL,   -- cuándo enviarla: 3 h antes de la lluvia
    creada_en         TEXT    NOT NULL,   -- corrida de --alertas que la programó (o actualizó)
    zona              TEXT    NOT NULL,
    nivel             TEXT    NOT NULL,
    inicio_lluvia     TEXT    NOT NULL,
    fin_lluvia        TEXT    NOT NULL,
    precipitacion_mm  REAL    NOT NULL,
    probabilidad_pct  INTEGER NOT NULL,
    hora_critica      TEXT    NOT NULL,
    ratio_proyectado  REAL    NOT NULL,
    pago_normal       INTEGER NOT NULL,
    pago_recomendado  INTEGER NOT NULL,
    aumento_mxn       INTEGER NOT NULL,
    activar_a         TEXT    NOT NULL,   -- hora en que se activa el incentivo
    mantener_hasta    TEXT    NOT NULL,
    UNIQUE (zona, inicio_lluvia)          -- un evento = una fila; un pronóstico nuevo la actualiza
);
"""


def conectar(ruta: Path = RUTA_BD) -> sqlite3.Connection:
    """Abre la base (la crea con su tabla si no existe)."""
    con = sqlite3.connect(ruta)
    con.row_factory = sqlite3.Row
    con.executescript(ESQUEMA)
    return con


def registrar(con: sqlite3.Connection, alertas: list, enviada_en: pd.Timestamp, fuente: str) -> None:
    """Guarda las alertas enviadas en esta corrida."""
    con.executemany(
        """INSERT INTO alertas (enviada_en, fuente, zona, nivel, intensidad, inicio_lluvia, fin_lluvia,
                                precipitacion_mm, probabilidad_pct, hora_critica, ratio_base, ratio_proyectado,
                                pago_normal, pago_recomendado, aumento_mxn)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(f"{enviada_en:%Y-%m-%d %H:%M}", fuente, a.zona, a.nivel, a.intensidad, a.inicio_lluvia, a.fin_lluvia,
          a.precipitacion_mm, a.probabilidad_pct, a.hora_critica, a.ratio_base, a.ratio_proyectado,
          a.pago_normal, a.pago_recomendado, a.pago_recomendado - a.pago_normal) for a in alertas],
    )
    con.commit()


def cargar_estado(con: sqlite3.Connection, ahora: pd.Timestamp, horas: int = 24) -> dict:
    """Alertas de las últimas `horas` por zona, la más reciente primero (formato de filtrar_nuevas)."""
    limite = f"{ahora - pd.Timedelta(hours=horas):%Y-%m-%d %H:%M}"
    filas = con.execute(
        "SELECT zona, inicio_lluvia, nivel, pago_recomendado FROM alertas "
        "WHERE inicio_lluvia >= ? ORDER BY id DESC", (limite,)).fetchall()
    estado: dict = {}
    for f in filas:
        estado.setdefault(f["zona"], []).append(
            {"inicio_lluvia": f["inicio_lluvia"], "nivel": f["nivel"], "pago_recomendado": f["pago_recomendado"]})
    return estado


def niveles_enviados(con: sqlite3.Connection) -> dict[tuple[str, str], set[str]]:
    """Todo el historial: (zona, inicio de la lluvia) -> niveles con que ya se envió ese evento."""
    enviados: dict[tuple[str, str], set[str]] = {}
    for f in con.execute("SELECT zona, inicio_lluvia, nivel FROM alertas"):
        enviados.setdefault((f["zona"], f["inicio_lluvia"]), set()).add(f["nivel"])
    return enviados


def vaciar(con: sqlite3.Connection) -> None:
    """Vacía las dos tablas (enviadas y programadas); el archivo y su estructura se conservan."""
    con.execute("DELETE FROM alertas")
    con.execute("DELETE FROM alertas_programadas")
    con.commit()


def historial(con: sqlite3.Connection, limite: int = 20) -> list[dict]:
    """Últimas alertas registradas, la más reciente primero."""
    filas = con.execute("SELECT * FROM alertas ORDER BY id DESC LIMIT ?", (limite,)).fetchall()
    return [dict(f) for f in filas]


def programar(con: sqlite3.Connection, items: list, creada_en: pd.Timestamp) -> None:
    """Guarda las alertas futuras [(hora de envío, alerta)]; si el evento ya estaba, lo actualiza."""
    filas = []
    for envio, a in items:
        activar = envio + pd.Timedelta(minutes=a.activar_en_min)
        filas.append((f"{envio:%Y-%m-%d %H:%M}", f"{creada_en:%Y-%m-%d %H:%M}", a.zona, a.nivel, a.inicio_lluvia,
                      a.fin_lluvia, a.precipitacion_mm, a.probabilidad_pct, a.hora_critica, a.ratio_proyectado,
                      a.pago_normal, a.pago_recomendado, a.pago_recomendado - a.pago_normal,
                      f"{activar:%H:%M}", a.mantener_hasta))
    con.executemany(
        """INSERT INTO alertas_programadas (programada_para, creada_en, zona, nivel, inicio_lluvia, fin_lluvia,
                                           precipitacion_mm, probabilidad_pct, hora_critica, ratio_proyectado,
                                           pago_normal, pago_recomendado, aumento_mxn, activar_a, mantener_hasta)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (zona, inicio_lluvia) DO UPDATE SET
               programada_para = excluded.programada_para, creada_en = excluded.creada_en,
               nivel = excluded.nivel, fin_lluvia = excluded.fin_lluvia,
               precipitacion_mm = excluded.precipitacion_mm, probabilidad_pct = excluded.probabilidad_pct,
               hora_critica = excluded.hora_critica, ratio_proyectado = excluded.ratio_proyectado,
               pago_normal = excluded.pago_normal, pago_recomendado = excluded.pago_recomendado,
               aumento_mxn = excluded.aumento_mxn, activar_a = excluded.activar_a,
               mantener_hasta = excluded.mantener_hasta""",
        filas,
    )
    con.commit()


def programadas(con: sqlite3.Connection, limite: int = 20) -> list[dict]:
    """Alertas programadas, la que se envía primero arriba."""
    filas = con.execute("SELECT * FROM alertas_programadas ORDER BY programada_para, zona LIMIT ?",
                        (limite,)).fetchall()
    return [dict(f) for f in filas]
