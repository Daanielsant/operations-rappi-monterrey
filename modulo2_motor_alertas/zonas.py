"""Polígonos de las 14 zonas operacionales y mapeo de coordenadas a zona.

Lee la hoja ZONE_POLYGONS (WKT) del dataset, repara los polígonos que Excel
truncó y permite:
  - generar puntos de consulta dentro de cada zona (para pedirle el clima a la API);
  - decidir a qué zona pertenece una coordenada (point-in-polygon).
"""

from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from shapely import wkt
from shapely.errors import GEOSException
from shapely.geometry import MultiPoint, Point, Polygon
from shapely.geometry.base import BaseGeometry

RUTA_DATASET = Path(__file__).resolve().parents[1] / "data" / "rappi_delivery_case_data.xlsx"

# Excel guarda como máximo 32,767 caracteres por celda; un WKT de ese largo viene cortado.
LIMITE_CELDA_EXCEL = 32_767

# Separación de la cuadrícula de puntos de consulta (~3 km) y máximo de puntos por zona.
PASO_GRADOS = 0.03
MAX_PUNTOS_POR_ZONA = 5


@dataclass(frozen=True)
class Zona:
    nombre: str
    poligono: BaseGeometry
    reparado: bool  # True si el WKT venía truncado y se reconstruyó


def _coordenadas_de_wkt_truncado(texto_wkt: str) -> list[tuple[float, float]]:
    """Extrae los pares (lon, lat) completos de un WKT cortado; descarta el último si quedó a medias."""
    cuerpo = texto_wkt.split("((", 1)[1].replace(")", "")
    coordenadas = []
    for par in cuerpo.split(","):
        partes = par.split()
        if len(partes) != 2:
            continue
        try:
            coordenadas.append((float(partes[0]), float(partes[1])))
        except ValueError:
            continue
    return coordenadas


def reparar_poligono(texto_wkt: str, centro: Point | None = None) -> tuple[BaseGeometry, bool]:
    """Convierte un WKT en polígono. Si viene truncado, lo reconstruye.

    Estrategia de reparación:
      1. Cerrar el anillo uniendo el último punto válido con el primero.
      2. Si el resultado es inválido o deja fuera el centro de la zona (ZONE_INFO),
         usar la envolvente convexa de los puntos disponibles.
    """
    try:
        return wkt.loads(texto_wkt), False
    except GEOSException:
        pass

    coordenadas = _coordenadas_de_wkt_truncado(texto_wkt)
    cerrado = Polygon(coordenadas + [coordenadas[0]])
    if cerrado.is_valid and (centro is None or cerrado.contains(centro)):
        return cerrado, True
    return MultiPoint(coordenadas).convex_hull, True


def cargar_zonas(ruta: Path = RUTA_DATASET) -> list[Zona]:
    """Carga las 14 zonas con sus polígonos (reparados cuando hace falta)."""
    poligonos = pd.read_excel(ruta, sheet_name="ZONE_POLYGONS")
    info = pd.read_excel(ruta, sheet_name="ZONE_INFO").set_index("ZONE")

    zonas = []
    for fila in poligonos.itertuples(index=False):
        centro = None
        if fila.ZONE_NAME in info.index:
            c = info.loc[fila.ZONE_NAME]
            centro = Point(c["LONGITUDE_CENTER"], c["LATITUDE_CENTER"])
        poligono, reparado = reparar_poligono(fila.GEOMETRY_WKT, centro)
        zonas.append(Zona(fila.ZONE_NAME, poligono, reparado))
    return zonas


def puntos_de_consulta(zona: Zona) -> list[tuple[float, float]]:
    """Puntos (lat, lon) dentro de la zona para consultar el clima.

    Siempre incluye un punto interior garantizado; si la zona es grande, agrega
    puntos de una cuadrícula de ~3 km que caigan dentro del polígono.
    """
    interior = zona.poligono.representative_point()
    puntos = [(interior.y, interior.x)]

    min_lon, min_lat, max_lon, max_lat = zona.poligono.bounds
    lat = min_lat + PASO_GRADOS / 2
    while lat < max_lat and len(puntos) < MAX_PUNTOS_POR_ZONA:
        lon = min_lon + PASO_GRADOS / 2
        while lon < max_lon and len(puntos) < MAX_PUNTOS_POR_ZONA:
            if zona.poligono.contains(Point(lon, lat)):
                puntos.append((round(lat, 4), round(lon, 4)))
            lon += PASO_GRADOS
        lat += PASO_GRADOS
    return puntos


def zona_de_coordenada(lat: float, lon: float, zonas: list[Zona]) -> str | None:
    """Devuelve el nombre de la zona que contiene la coordenada, o None si no cae en ninguna."""
    punto = Point(lon, lat)  # Shapely usa (x=lon, y=lat)
    for zona in zonas:
        if zona.poligono.covers(punto):
            return zona.nombre
    return None
