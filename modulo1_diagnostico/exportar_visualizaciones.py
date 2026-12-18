"""Ejecuta el notebook del Módulo 1 y guarda cada gráfica como PNG en visualizaciones/.

Uso (desde la raíz del repositorio):
    python modulo1_diagnostico/exportar_visualizaciones.py
"""
import base64
from pathlib import Path

import nbformat
from nbclient import NotebookClient

CARPETA = Path(__file__).resolve().parent
NOTEBOOK = CARPETA / "modulo-uno-analisis-de-datos.ipynb"
SALIDA = CARPETA / "visualizaciones"

# Nombre del archivo según el título de la sección que precede a la gráfica
NOMBRES = {
    "## 3. Panorama": "00_estados_operacionales",
    "### Pedidos en horas pico": "01_pedidos_pico_vs_valle",
    "## P1.": "02_p1_tablero",
    "### P1.a": "03_p1a_pedidos_vs_repartidores_por_hora",
    "### P1.b": "04_p1b_horas_criticas_por_zona",
    "## P2 y P3": "05_p2_p3_respuesta_lluvia_horas_pico",
    "## P4.": "07_p4_calibracion_incentivo",
    "## P5.": "08_p5_earnings_vs_saturacion",
}


def main():
    nb = nbformat.read(NOTEBOOK, as_version=4)
    # Imágenes en alta resolución para la presentación
    nb.cells.insert(0, nbformat.v4.new_code_cell("%config InlineBackend.figure_format = 'retina'"))
    NotebookClient(nb, timeout=900, kernel_name="python3", resources={"metadata": {"path": str(CARPETA)}}).execute()

    SALIDA.mkdir(exist_ok=True)
    seccion = None
    for celda in nb.cells:
        if celda.cell_type == "markdown":
            for prefijo, nombre in NOMBRES.items():
                if celda.source.startswith(prefijo):
                    seccion = nombre
            continue
        imagenes = [o["data"]["image/png"] for o in celda.get("outputs", []) if "image/png" in o.get("data", {})]
        for k, imagen in enumerate(imagenes, start=1):
            nombre = seccion if len(imagenes) == 1 else f"{seccion}_{k}"
            (SALIDA / f"{nombre}.png").write_bytes(base64.b64decode(imagen))
            print(f"guardada: visualizaciones/{nombre}.png")


if __name__ == "__main__":
    main()
