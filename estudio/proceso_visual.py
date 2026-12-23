"""Imágenes y trazos reales del cálculo de una cuenca, para mostrarlos sobre el mapa mientras se calcula.

Nada de esto es una animación inventada: cada imagen sale de los arreglos que usa el cálculo (el relieve que se leyó, lo
que subió el relleno de hundimientos, la red de cauces por donde corre el agua, la distancia de cada celda a la
desembocadura). La página los coloca sobre el mapa en el orden en que existen.

Las imágenes se arman en una rejilla de longitud y latitud (la del mapa), tomando de la grilla del cálculo (EPSG:9377)
la celda que cae en cada píxel. Así quedan bien puestas sobre el mapa aunque el cálculo trabaje en metros.

Este módulo no sabe nada de Streamlit.
"""
from __future__ import annotations

import base64
import io
import math
from types import SimpleNamespace

import numpy as np

from estudio import terreno
from estudio.terreno import CRS_GEOGRAFICO, CRS_TRABAJO, NODATA

MAX_PX = 900                       # lado largo de las imágenes: bastan para el diálogo y pesan poco
MAX_VERTICES_AGUA = 40_000         # tope de vértices de la red que se dibuja (cada tramo es un trazo animado)

# color del relieve (de lo más bajo a lo más alto): verde, amarillo, café, blanco
PARADAS_RELIEVE = ((0.00, (38, 115, 76)), (0.25, (120, 160, 80)), (0.50, (214, 200, 110)),
                   (0.75, (160, 110, 70)), (1.00, (245, 245, 245)))


class Rejilla:
    """Rejilla de longitud y latitud de la ventana, con la celda de la grilla del cálculo que cae en cada píxel."""

    def __init__(self, transform, forma, bbox, max_px: int = MAX_PX):
        from pyproj import Transformer
        o, s, e, n = bbox
        ancho_m = (e - o) * 111_320 * math.cos(math.radians((s + n) / 2))
        alto_m = (n - s) * 110_570
        if ancho_m >= alto_m:
            self.ancho, self.alto = max_px, max(2, int(round(max_px * alto_m / ancho_m)))
        else:
            self.alto, self.ancho = max_px, max(2, int(round(max_px * ancho_m / alto_m)))
        self.bbox = bbox
        lons = o + (np.arange(self.ancho) + .5) / self.ancho * (e - o)
        lats = n - (np.arange(self.alto) + .5) / self.alto * (n - s)
        lon, lat = np.meshgrid(lons, lats)
        x, y = Transformer.from_crs(CRS_GEOGRAFICO, CRS_TRABAJO, always_xy=True).transform(lon, lat)
        self.cols = np.floor((x - transform.c) / transform.a).astype("int64")
        self.filas = np.floor((transform.f - y) / -transform.e).astype("int64")
        self.dentro = (self.cols >= 0) & (self.cols < forma[1]) & (self.filas >= 0) & (self.filas < forma[0])
        self.cols = np.clip(self.cols, 0, forma[1] - 1)
        self.filas = np.clip(self.filas, 0, forma[0] - 1)
        self.metros_por_px = ancho_m / self.ancho
        self.bounds = [[s, o], [n, e]]          # como los pide Leaflet: [[sur, oeste], [norte, este]]
        self.factor = max(1, int(round(self.metros_por_px / abs(transform.a))))   # celdas del cálculo por píxel

    def muestrear(self, arreglo, relleno=0):
        salida = np.asarray(arreglo)[self.filas, self.cols]
        return np.where(self.dentro, salida, relleno)


def png_base64(rgba: np.ndarray) -> str:
    """PNG (en base64) de un arreglo RGBA uint8. Sin optimizar: es más rápido y pesa casi igual."""
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(rgba), "RGBA").save(buf, format="PNG", compress_level=1)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _interpolar(valores, paradas):
    pos = np.array([p for p, _ in paradas])
    cols = np.array([c for _, c in paradas], dtype="float64")
    return np.stack([np.interp(valores, pos, cols[:, k]) for k in range(3)], axis=-1)


def imagen_relieve(modelo: np.ndarray, rej: Rejilla) -> dict:
    """Relieve coloreado por altura y con sombras, tal como se leyó de Copernicus (`modelo`: el arreglo de alturas de la
    ventana). Devuelve la imagen y su leyenda (altura mínima y máxima en metros, y los colores)."""
    z = rej.muestrear(np.asarray(modelo, dtype="float32"), NODATA).astype("float64")
    valido = rej.dentro & (z != NODATA)
    if not valido.any():
        return {}
    bajo, alto = np.percentile(z[valido], [1, 99])
    t = np.clip((z - bajo) / max(alto - bajo, 1e-6), 0, 1)
    rgb = _interpolar(t, PARADAS_RELIEVE)
    zz = np.where(valido, z, np.nanmean(z[valido]))
    gy, gx = np.gradient(zz, rej.metros_por_px)
    # luz desde el noroeste (azimut 315°) a 45°: la convención de los mapas
    pendiente = np.arctan(np.hypot(gx, gy))
    aspecto = np.arctan2(gy, -gx)
    sombra = np.clip(np.sin(math.radians(45)) * np.cos(pendiente) + np.cos(math.radians(45)) * np.sin(pendiente)
                     * np.cos(math.radians(315 - 90) - aspecto), 0, 1)
    rgb = np.clip(rgb * (0.55 + 0.65 * sombra[..., None]), 0, 255)
    rgba = np.dstack([rgb, np.where(valido, 255, 0)]).astype("uint8")
    return {"png": png_base64(rgba), "bounds": rej.bounds,
            "leyenda": {"min": float(z[valido].min()), "max": float(z[valido].max()),
                        "colores": [list(map(int, c)) for _, c in PARADAS_RELIEVE]}}


def imagen_relleno(flujo: terreno.Flujo, rej: Rejilla, hondo_m: float = 0.5) -> dict:
    """Dónde corrigió el relleno el relieve: hundimientos de más de `hondo_m` (magenta) y planicies a las que se dio una
    pendiente mínima para que el agua no se quede quieta (azul claro)."""
    dif = flujo.relleno_m
    if dif is None:
        return {}
    dif = np.asarray(dif)
    if rej.factor > 1:
        from scipy import ndimage
        dif = ndimage.maximum_filter(dif, size=rej.factor)       # que un hundimiento de una celda no se pierda al reducir
    d = rej.muestrear(dif, 0.0)
    hondos, planos = d > hondo_m, (d > 1e-6) & (d <= hondo_m)
    rgba = np.zeros(d.shape + (4,), dtype="uint8")
    rgba[planos] = (80, 190, 255, 70)
    rgba[hondos] = (255, 0, 190, 230)
    return {"png": png_base64(rgba), "bounds": rej.bounds,
            "hundimientos": int((np.asarray(flujo.relleno_m) > hondo_m).sum()),
            "profundidad_max_m": float(np.asarray(flujo.relleno_m).max(initial=0.0)),
            "planas": int(((np.asarray(flujo.relleno_m) > 1e-6) & (np.asarray(flujo.relleno_m) <= hondo_m)).sum())}


# un color por dirección D8 (N, NE, E, SE, S, SO, O, NO): la rueda de colores, para que se vea hacia dónde baja el agua
COLORES_D8 = {64: (230, 60, 60), 128: (240, 150, 40), 1: (235, 220, 60), 2: (100, 210, 90), 4: (50, 200, 200),
              8: (70, 130, 240), 16: (140, 90, 230), 32: (220, 90, 200)}


def imagen_direccion(flujo: terreno.Flujo, rej: Rejilla) -> dict:
    """Hacia cuál de sus 8 vecinos baja el agua en cada cuadro (la dirección D8 que calculó pysheds)."""
    d = rej.muestrear(np.asarray(flujo.fdir), 0)
    rgba = np.zeros(d.shape + (4,), dtype="uint8")
    for codigo, color in COLORES_D8.items():
        rgba[d == codigo] = (*color, 200)
    return {"png": png_base64(rgba), "bounds": rej.bounds}


def imagen_acumulacion(flujo: terreno.Flujo, rej: Rejilla) -> dict:
    """Cuánta agua llega a cada cuadro (el número de cuadros que desembocan en él), en escala logarítmica: transparente
    donde llega poca y azul intenso donde llega mucha. Es lo que dibuja los ríos."""
    acc = rej.muestrear(np.asarray(flujo.acc), 1).astype("float64")
    v = np.clip(np.log10(np.maximum(acc, 1)) / max(np.log10(max(acc.max(), 10)), 1e-6), 0, 1) ** 1.6
    rgba = np.zeros(acc.shape + (4,), dtype="uint8")
    rgba[..., 0], rgba[..., 1], rgba[..., 2] = 40, 150, 255
    rgba[..., 3] = (v * 235).astype("uint8")
    return {"png": png_base64(rgba), "bounds": rej.bounds, "max_km2": float(acc.max() * flujo.area_celda_km2)}


def red_agua(flujo: terreno.Flujo, ventana_km2: float) -> dict:
    """Los cauces por donde el cálculo manda el agua: las celdas con área aportante de al menos un umbral que sube hasta
    que el dibujo quepa (`MAX_VERTICES_AGUA`). Cada tramo lleva su orden de Strahler."""
    import geopandas as gpd
    todo = SimpleNamespace(mascara=np.ones(flujo.forma, dtype=bool))
    acc = flujo.acc_km2()
    umbral = 1.0
    while True:
        # no se arma la red si tendría demasiadas celdas: cada celda de cauce es al menos un vértice
        if int((acc >= umbral).sum()) <= MAX_VERTICES_AGUA * 2 or umbral > ventana_km2:
            red = terreno.red_drenaje(flujo, todo, umbral)
            if red.empty:
                return {"tramos": [], "umbral_km2": umbral}
            red = red.to_crs(CRS_GEOGRAFICO)
            red["geometry"] = red.geometry.simplify(0.00015)
            vertices = sum(len(g.coords) for g in red.geometry if g.geom_type == "LineString")
            if vertices <= MAX_VERTICES_AGUA or umbral > ventana_km2:
                break
        umbral *= 2
    tramos = []
    for orden, g in zip(red["orden"], red.geometry):
        for linea in getattr(g, "geoms", [g]):
            if linea.geom_type == "LineString" and len(linea.coords) >= 2:
                tramos.append({"c": [[round(y, 5), round(x, 5)] for x, y in linea.coords], "o": int(orden)})
    return {"tramos": tramos, "umbral_km2": umbral}


_distancia_numba = None


def _crear_distancia():
    from numba import njit

    @njit(cache=True)
    def distancia(destino, orden, salida, ncol):
        d = np.full(destino.shape[0], -1.0)
        d[salida] = 0.0
        for k in range(orden.shape[0]):
            c = orden[k]
            if c == salida:
                continue
            t = destino[c]
            if t >= 0 and d[t] >= 0.0:
                df = abs(c // ncol - t // ncol)
                dc = abs(c % ncol - t % ncol)
                d[c] = d[t] + (1.4142135 if df + dc == 2 else 1.0)
        return d

    return distancia


def distancia_a_la_salida(flujo: terreno.Flujo, cuenca: terreno.Cuenca) -> np.ndarray:
    """Para cada celda de la cuenca, cuántas celdas recorre el agua hasta la desembocadura (-1 fuera de la cuenca). Se
    calcula de aguas abajo hacia arriba siguiendo la dirección de flujo D8 que ya se usó para delimitar la cuenca."""
    global _distancia_numba
    if _distancia_numba is None:
        _distancia_numba = _crear_distancia()
    destino = terreno._destinos(flujo, cuenca.mascara)
    plano = cuenca.mascara.ravel()
    celdas = np.flatnonzero(plano)
    acc = np.asarray(flujo.acc).ravel()
    orden = celdas[np.argsort(-acc[celdas], kind="stable")]       # primero las de aguas abajo
    salida = cuenca.punto.fila * flujo.forma[1] + cuenca.punto.columna
    return _distancia_numba(destino.astype("int64"), orden.astype("int64"), int(salida), int(flujo.forma[1])
                            ).reshape(flujo.forma)


def imagen_cuenca(flujo: terreno.Flujo, cuenca: terreno.Cuenca, rej: Rejilla) -> dict:
    """La cuenca como imagen cuyo canal rojo dice cuándo se suma cada celda al crecer desde la desembocadura (0 = la
    salida, 254 = la celda más lejana por donde corre el agua). La página la revela de a poco."""
    d = distancia_a_la_salida(flujo, cuenca)
    maximo = float(d.max(initial=1.0)) or 1.0
    dm = rej.muestrear(d, -1.0)
    # una celda vacía por el remuestreo no debe quedar como hueco: se toma el valor de la mascara más cercana
    dentro = dm >= 0
    rojo = np.where(dentro, np.clip(dm / maximo * 254, 0, 254), 0).astype("uint8")
    rgba = np.dstack([rojo, np.zeros_like(rojo), np.zeros_like(rojo), np.where(dentro, 255, 0).astype("uint8")])
    return {"png": png_base64(rgba), "bounds": rej.bounds, "celdas": int(cuenca.celdas),
            "recorrido_max_km": maximo * abs(flujo.transform.a) / 1000}
