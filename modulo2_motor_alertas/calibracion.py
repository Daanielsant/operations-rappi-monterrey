"""Parámetros del motor de alertas estimados desde el histórico (Módulo 1).

Todo número que usa el motor sale de aquí y se recalcula desde el dataset, así cada
regla se puede justificar con datos y se actualiza sola si cambia el histórico.

Definiciones (las mismas del Módulo 1):
  ratio          = pedidos / repartidores conectados (por zona-hora)
  saturación     = ratio > 1.8
  ratio base     = ratio promedio de la zona a esa hora del día, sin lluvia y sin incentivo
  multiplicador  = ratio observado / ratio base
  aumento        = pago por pedido - mediana de la zona a esa hora (MXN)
"""

from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

RUTA_DATASET = Path(__file__).resolve().parents[1] / "data" / "rappi_delivery_case_data.xlsx"

# Rangos de lluvia (Módulo 1, P2; horas pico sin incentivo):
#   sin lluvia      mm/h = 0      ratio 1.52  x1.00  23 % saturado
#   llovizna        0 < mm/h < 1  ratio 1.68  x1.11  33 %
#   lluvia moderada 1 <= mm/h < 5 ratio 2.40  x1.58  85 %
#   lluvia fuerte   mm/h >= 5     ratio 2.77  x1.83  96 %
UMBRAL_LLUVIA_MM = 1.0         # desde aquí alerta el motor
UMBRAL_LLUVIA_FUERTE_MM = 5.0  # desde aquí la lluvia es fuerte
HORAS_PICO = (12, 13, 14, 19, 20, 21)

# Una hora cuenta "con incentivo" si se pagó más de 5 MXN sobre lo normal; se excluyen
# para medir el efecto de la lluvia sin la ayuda del incentivo.
AUMENTO_SIN_INCENTIVO_MXN = 5

LIMITE_SATURACION = 1.8
OBJETIVO_RATIO = 1.2  # tope del rango saludable (0.9-1.2)

# Aumento por nivel de riesgo: tramos de la gráfica P5 del Módulo 1 (horas con lluvia, según el
# aumento pagado sobre lo normal). Resultado en marzo de cada tramo:
#   +5 a +15 MXN  -> ratio 1.26, 5 % saturado  -> alcanza para MEDIO
#   +15 a +25 MXN -> ratio 1.12, sano          -> ALTO
#   más de +25    -> ratio 0.92, sano          -> CRÍTICO
# El % de cada nivel es la mediana de (aumento pagado / pago normal) en su tramo, igual que los
# cortes del nivel salen de la tabla de rangos: aumento = pago normal de la zona y hora x %.
TRAMO_DE_AUMENTO_POR_NIVEL = {"MEDIO": (5, 15), "ALTO": (15, 25), "CRÍTICO": (25, float("inf"))}


@dataclass(frozen=True)
class Calibracion:
    ratio_base: pd.Series          # índice (zona, hora) -> ratio sin lluvia ni incentivo
    factor_lluvia: pd.Series       # índice zona -> multiplicador del ratio con lluvia >= umbral
    pago_normal: pd.Series         # índice (zona, hora) -> mediana del pago por pedido (MXN)
    porcentaje_por_nivel: dict     # nivel -> % del pago normal, p. ej. {"MEDIO": 14, "ALTO": 33, "CRÍTICO": 55}
    # rango -> factor del ratio vs sin lluvia en la ciudad (horas pico), p. ej. moderada 1.58, fuerte 1.83
    factor_intensidad: dict = field(default_factory=dict)
    # rango -> ajuste que se aplica al factor de la zona (factor del rango / factor de toda la lluvia >= 1 mm)
    ajuste_intensidad: dict = field(default_factory=dict)


def intensidad(mm: float) -> str:
    """Rango de lluvia de una hora: 'moderada' (1 a <5 mm/h) o 'fuerte' (>= 5 mm/h)."""
    return "fuerte" if mm >= UMBRAL_LLUVIA_FUERTE_MM else "moderada"


def cargar_historico(ruta: Path = RUTA_DATASET) -> pd.DataFrame:
    d = pd.read_excel(ruta, sheet_name="RAW_DATA")
    d["ratio"] = d["ORDERS"] / d["CONNECTED_RT"]
    mediana = d.groupby(["ZONE", "HOUR"])["EARNINGS"].median().rename("pago_normal")
    d = d.join(mediana, on=["ZONE", "HOUR"])
    d["aumento"] = d["EARNINGS"] - d["pago_normal"]
    return d


def calibrar(historico: pd.DataFrame | None = None) -> Calibracion:
    d = cargar_historico() if historico is None else historico.copy()

    sin_incentivo = d["aumento"] <= AUMENTO_SIN_INCENTIVO_MXN
    sin_lluvia = d["PRECIPITATION_MM"] == 0
    ratio_base = (d[sin_lluvia & sin_incentivo]
                  .groupby(["ZONE", "HOUR"])["ratio"].mean().rename("ratio_base"))

    d = d.join(ratio_base, on=["ZONE", "HOUR"])
    d["multiplicador"] = d["ratio"] / d["ratio_base"]

    # Factor de lluvia por zona = ratio observado / ratio base, sumando todas sus horas con
    # lluvia >= umbral y sin incentivo. Validación contra el histórico (horas pico):
    # proyectado 2.63 vs observado 2.58; error medio 0.39 por zona-hora.
    con_lluvia = d["PRECIPITATION_MM"] >= UMBRAL_LLUVIA_MM
    muestra = d[con_lluvia & sin_incentivo].groupby("ZONE")
    factor_lluvia = muestra["ratio"].sum() / muestra["ratio_base"].sum()

    # % por nivel: mediana de (aumento / pago normal) en las horas con lluvia de cada tramo.
    lluvia = d[d["PRECIPITATION_MM"] > 0]
    aumento_lluvia, porcentaje = lluvia["aumento"], lluvia["aumento"] / lluvia["pago_normal"] * 100
    porcentaje_por_nivel = {
        nivel: int(round(porcentaje[(aumento_lluvia > desde) & (aumento_lluvia <= hasta)].median()))
        for nivel, (desde, hasta) in TRAMO_DE_AUMENTO_POR_NIVEL.items()
    }

    # Intensidad: ratio promedio en horas pico de cada rango / ratio promedio en horas pico sin lluvia.
    # El ajuste reparte ese efecto sobre el factor de cada zona sin cambiar su promedio.
    pico = d[sin_incentivo & d["HOUR"].isin(HORAS_PICO)]
    mm = pico["PRECIPITATION_MM"]
    ratio_sin_lluvia = pico.loc[mm == 0, "ratio"].mean()
    factor_toda_lluvia = pico.loc[mm >= UMBRAL_LLUVIA_MM, "ratio"].mean() / ratio_sin_lluvia
    factor_intensidad = {
        "moderada": pico.loc[(mm >= UMBRAL_LLUVIA_MM) & (mm < UMBRAL_LLUVIA_FUERTE_MM), "ratio"].mean() / ratio_sin_lluvia,
        "fuerte": pico.loc[mm >= UMBRAL_LLUVIA_FUERTE_MM, "ratio"].mean() / ratio_sin_lluvia,
    }
    ajuste_intensidad = {rango: f / factor_toda_lluvia for rango, f in factor_intensidad.items()}

    return Calibracion(
        ratio_base=ratio_base,
        factor_lluvia=factor_lluvia,
        pago_normal=d.groupby(["ZONE", "HOUR"])["pago_normal"].first(),
        porcentaje_por_nivel=porcentaje_por_nivel,
        factor_intensidad=factor_intensidad,
        ajuste_intensidad=ajuste_intensidad,
    )
