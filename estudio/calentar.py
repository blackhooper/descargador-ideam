"""Calentamiento del cálculo: compila con numba, en segundo plano, lo que el cálculo de una cuenca necesita.

pysheds y el relleno de depresiones se compilan la primera vez que se usan en cada proceso: con una ventana de verdad eso
pasó de 37 s a 1 s en el Tunjuelito, y la persona veía casi un minuto y medio de «Preparar el relieve». Compilar no
depende de los datos, así que se hace con un valle diminuto mientras la persona busca su río: cuando llega al botón, el
cálculo ya corre a su velocidad. El resultado no cambia: es el mismo código.

Este módulo no sabe nada de Streamlit.
"""
from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path

_candado = threading.Lock()
_estado = {"fase": "pendiente", "segundos": 0.0, "error": ""}


def estado() -> dict:
    """{'fase': 'pendiente' | 'calentando' | 'listo' | 'error', 'segundos': lo que tardó (o lleva), 'error': texto}."""
    with _candado:
        e = dict(_estado)
        if e["fase"] == "calentando":
            e["segundos"] = time.time() - e["inicio"]
        return e


def iniciar() -> None:
    """Arranca el calentamiento en un hilo si no se ha hecho ya en este proceso. Se puede llamar muchas veces."""
    with _candado:
        if _estado["fase"] != "pendiente":
            return
        _estado.update(fase="calentando", inicio=time.time())
    threading.Thread(target=_calentar, daemon=True, name="estudio-calentar").start()


def _valle(ruta: Path, n: int = 80):
    """Un valle en V con su cauce, en EPSG:9377 y con el mismo tipo de dato que el modelo real (float32)."""
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    from estudio import terreno
    filas, cols = np.mgrid[0:n, 0:n]
    z = 2600 + 2.0 * np.abs(cols - n // 2) + 1.0 * (n - 1 - filas)
    with rasterio.open(ruta, "w", driver="GTiff", height=n, width=n, count=1, dtype="float32", crs=terreno.CRS_TRABAJO,
                       transform=from_origin(4_990_000.0, 2_100_000.0, 30, 30), nodata=terreno.NODATA) as d:
        d.write(z.astype("float32"), 1)


def _calentar():
    inicio = _estado["inicio"]
    try:
        from estudio import proceso_visual, terreno
        with tempfile.TemporaryDirectory() as t:
            ruta = Path(t) / "valle.tif"
            _valle(ruta)
            flujo = terreno.acondicionar(ruta, robusto=True)
            punto = terreno.ubicar_punto_cierre(flujo, *_centro(flujo), radio_m=300.0)
            cuenca = terreno.delinear(flujo, punto)
            proceso_visual.red_agua(flujo, 10.0)
            proceso_visual.distancia_a_la_salida(flujo, cuenca)
            terreno.red_drenaje(flujo, cuenca, 0.05)
        with _candado:
            _estado.update(fase="listo", segundos=time.time() - inicio)
    except Exception as e:      # calentar es un extra: si falla, el cálculo igual compila cuando lo necesite
        with _candado:
            _estado.update(fase="error", segundos=time.time() - inicio, error=f"{type(e).__name__}: {e}")


def _centro(flujo):
    """Longitud y latitud de una celda del cauce del valle de prueba (columna central, cerca de la salida)."""
    from pyproj import Transformer

    from estudio import terreno
    fila, col = flujo.forma[0] - 3, flujo.forma[1] // 2
    x = flujo.transform.c + (col + .5) * flujo.transform.a
    y = flujo.transform.f + (fila + .5) * flujo.transform.e
    return Transformer.from_crs(terreno.CRS_TRABAJO, terreno.CRS_GEOGRAFICO, always_xy=True).transform(x, y)
