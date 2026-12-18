"""Mapa de la alerta: los polígonos de las 14 zonas sobre un mapa de calles 2D de Monterrey.

Minimalista: la zona en alerta va rellena con el color de su nivel, las zonas a vigilar solo con
borde punteado azul y el resto con un contorno gris muy fino. Todas llevan su nombre con un halo
blanco para leerse sobre las calles; las destacadas, más grande y en color. El mapa base es Esri World Gray Canvas: calles 2D en gris claro, sin API key, que
deja resaltar los colores de las zonas (CARTO ahora pide API key y OpenStreetMap bloquea las
descargas automáticas). Las teselas quedan en caché en disco: solo la primera imagen tarda.
Si no hay internet, se dibujan solo los polígonos para que la alerta nunca se quede sin imagen.
"""

import io
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # sin ventana: solo genera la imagen
import matplotlib.patheffects as efectos  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modulo2_motor_alertas"))
from zonas import cargar_zonas  # noqa: E402

COLOR_NIVEL = {"MEDIO": "#eab308", "ALTO": "#f97316", "CRÍTICO": "#dc2626"}
COLOR_VIGILAR = "#2563eb"
COLOR_RESTO = "#6b7280"
MARGEN_GRADOS = 0.02


@lru_cache(maxsize=1)
def poligonos() -> dict:
    return {z.nombre: z.poligono for z in cargar_zonas()}


def agregar_fondo(ax) -> None:
    """Mapa de calles 2D bajo los polígonos (se descarga una vez y queda en caché)."""
    import contextily as cx
    cx.set_cache_dir(str(Path(tempfile.gettempdir()) / "rappi_mapa_tiles"))
    cx.add_basemap(ax, crs="EPSG:4326", source=cx.providers.Esri.WorldGrayCanvas, zoom=11, attribution_size=7)


def _dibujar(ax, geometria, **estilo) -> None:
    for parte in getattr(geometria, "geoms", [geometria]):
        x, y = parte.exterior.xy
        ax.fill(x, y, **estilo)


def dibujar_mapa(zona: str | list[str], nivel: str, vigilar: list[str], subtitulo: str = "",
                 sensibilidad: str = "", espera: str = "") -> bytes:
    """PNG minimalista: solo las zonas en alerta (una o varias, mismo nivel) y las zonas a vigilar llevan
    color; todas llevan nombre."""
    alerta = [zona] if isinstance(zona, str) else list(zona)
    todas = poligonos()
    color = COLOR_NIVEL.get(nivel, COLOR_NIVEL["ALTO"])
    fig, ax = plt.subplots(figsize=(6.4, 6.4), dpi=130)
    for nombre, geom in todas.items():
        if nombre in alerta:
            _dibujar(ax, geom, facecolor=color, alpha=0.55, edgecolor=color, linewidth=1.4, zorder=4)
        elif nombre in vigilar:
            _dibujar(ax, geom, facecolor="none", edgecolor=COLOR_VIGILAR, linewidth=1.2, linestyle="--", zorder=3)
        else:
            _dibujar(ax, geom, facecolor="none", edgecolor=COLOR_RESTO, linewidth=0.4, alpha=0.6, zorder=2)

    halo = [efectos.withStroke(linewidth=2.5, foreground="white")]
    for nombre, geom in todas.items():  # todas con nombre; las destacadas, más grandes y en color
        punto = geom.representative_point()
        estilo = ({"fontsize": 9.5, "fontweight": "bold", "color": "#111827"} if nombre in alerta else
                  {"fontsize": 8, "fontweight": "bold", "color": COLOR_VIGILAR} if nombre in vigilar else
                  {"fontsize": 7, "fontweight": "normal", "color": "#4b5563"})
        ax.annotate(nombre.replace("MTY_", "").replace("_", " "), (punto.x, punto.y), ha="center", va="center",
                    path_effects=halo, zorder=5, **estilo)

    minx = min(g.bounds[0] for g in todas.values()) - MARGEN_GRADOS
    miny = min(g.bounds[1] for g in todas.values()) - MARGEN_GRADOS
    maxx = max(g.bounds[2] for g in todas.values()) + MARGEN_GRADOS
    maxy = max(g.bounds[3] for g in todas.values()) + MARGEN_GRADOS
    ax.set_xlim(minx, maxx)
    ax.set_ylim(miny, maxy)
    try:
        agregar_fondo(ax)
    except Exception:  # sin internet o servicio caído: quedan los polígonos sobre fondo claro
        ax.set_facecolor("#f9fafb")

    ax.set_axis_off()
    titulo = f"{nivel} · {alerta[0]}" if len(alerta) == 1 else f"{nivel} · {len(alerta)} zonas"
    fig.text(0.02, 0.985, titulo, fontsize=13, fontweight="bold", color=color, va="top")
    sensible = {"alta": "zona muy sensible a la lluvia", "media": "zona algo sensible a la lluvia"}.get(sensibilidad, "")
    linea = " · ".join(t for t in (subtitulo, sensible) if t)
    if linea:
        fig.text(0.02, 0.945, linea, fontsize=9, color="#4b5563", va="top")
    if espera:  # lo que se espera según lluvias parecidas del histórico
        fig.text(0.02, 0.912, espera, fontsize=9, fontweight="bold", color="#111827", va="top")
    if vigilar:
        fig.text(0.02, 0.015, "- - -  vigilar si llueve más", fontsize=8, color=COLOR_VIGILAR, va="bottom")
    fig.subplots_adjust(left=0, right=1, bottom=0.04, top=0.88 if espera else 0.92)

    salida = io.BytesIO()
    fig.savefig(salida, format="png", facecolor="white")
    plt.close(fig)
    return salida.getvalue()
