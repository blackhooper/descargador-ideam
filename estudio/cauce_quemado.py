"""Cuenca con el cauce dibujado «quemado» en el relieve, desde dentro de la cuenca hasta el río que lo recibe.

Para qué sirve: cuando el cauce que dibuja el IGAC sigue más allá del punto donde el relieve (30 m) manda el agua a otro
lado, el cierre queda lejos de la desembocadura real (regla «Desembocadura»). En el Tunjuelito el cauce baja 4 km por una
llanura de 0,2 % de pendiente y el modelo de elevación manda el agua hacia el norte.

Cómo funciona:
1. Se toma el cauce dibujado desde los últimos 3 km DENTRO de la cuenca actual hasta su final.
2. Si el cauce termina en otro río con nombre mucho más largo (el receptor), se suma ese río (25 km a cada lado de la
   confluencia) y los demás ríos con nombre que llegan a él. Sin eso el cauce quemado termina en un pozo cerrado: el
   relleno de hundimientos lo sube hasta el borde más bajo y el agua sale por ahí (se midió en el Tunjuelito: 15 m de
   relleno y salida 7 km al norte). Quemar solo un río también desvía hacia él el agua de los que no se quemaron.
3. El fondo se baja 3 m bajo el terreno, nunca más de 30 m, y no sube hacia aguas abajo (rama por rama).
4. Se acondiciona el relieve y se vuelve a ubicar el cierre y delinear la cuenca.

Es un estimado: el cauce dibujado tiene la escala 1:100.000. Por eso se ofrece como una opción aparte y solo cuando la regla
«Desembocadura» falla.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import geopandas as gpd
from shapely.geometry import Point
import numpy as np
import rasterio
import rasterio.features
import rasterio.transform
from scipy import ndimage, sparse
from scipy.cluster.vq import kmeans2
from scipy.sparse import csgraph

from estudio import cuenca_rio, terreno

DENTRO_M = 3000.0           # cuánto del cauce DENTRO de la cuenca actual se quema
BAJA_M = 3.0                # el fondo queda esto bajo el terreno
TOPE_M = 30.0               # nunca más profundo que esto
DILATAR = 2                 # celdas que se ensancha el cauce quemado, para cerrar huecos del dibujo
RECEPTOR_KM = 25.0          # cuánto del río receptor se quema a cada lado de la confluencia
TOCA_M = 60.0               # a qué distancia cuenta que el cauce «termina» en el receptor
AFLUENTE_MIN_M = 3000.0     # largo mínimo de un río con nombre para quemarlo junto con el receptor


def _vecinos(mascara):
    """Índice de cada celda de la máscara y las aristas (i, j, peso en celdas) entre celdas vecinas (8 direcciones)."""
    filas, cols = mascara.shape
    indice = -np.ones(mascara.shape, dtype=np.int64)
    indice[mascara] = np.arange(int(mascara.sum()))
    origen, destino, peso = [], [], []
    for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
        if dx >= 0:
            a, b = (slice(0, filas - dy), slice(0, cols - dx)), (slice(dy, None), slice(dx, None))
        else:
            a, b = (slice(0, filas - dy), slice(-dx, None)), (slice(dy, None), slice(0, cols + dx))
        ambas = mascara[a] & mascara[b]
        origen.append(indice[a][ambas])
        destino.append(indice[b][ambas])
        peso.append(np.full(int(ambas.sum()), np.hypot(dy, dx)))
    return indice, np.concatenate(origen), np.concatenate(destino), np.concatenate(peso)


def distancia_por_el_cauce(mascara: np.ndarray, salida: tuple[int, int]) -> np.ndarray:
    """Distancia (en celdas) por dentro de la máscara desde la celda `salida` (infinito donde no se llega)."""
    indice, o, d, w = _vecinos(mascara)
    n = int(mascara.sum())
    grafo = sparse.coo_matrix((np.r_[w, w], (np.r_[o, d], np.r_[d, o])), shape=(n, n)).tocsr()
    dist = csgraph.dijkstra(grafo, directed=False, indices=int(indice[salida]))
    salida_ = np.full(mascara.shape, np.inf)
    salida_[mascara] = dist
    return salida_


def fondo_sin_subir(mascara: np.ndarray, dist: np.ndarray, terreno_z: np.ndarray, baja: float = BAJA_M,
                    tope: float = TOPE_M) -> np.ndarray:
    """Cota del fondo del cauce: `baja` m bajo el terreno, pero nunca más alto que el fondo de cualquier celda de aguas
    arriba de su misma rama (así no hay contrapendiente hacia la salida), y nunca más de `tope` m bajo el terreno.
    `dist` es la distancia a la salida por el cauce: cada celda entrega su fondo a su vecina más cercana a la salida."""
    filas, cols = mascara.shape
    d = np.where(mascara, dist, np.inf)
    padd = np.pad(d, 1, constant_values=np.inf)
    mejor = np.full(mascara.shape, np.inf)
    ody = np.zeros(mascara.shape, dtype=int)
    odx = np.zeros(mascara.shape, dtype=int)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy == 0 and dx == 0:
                continue
            v = padd[1 + dy:1 + dy + filas, 1 + dx:1 + dx + cols]
            mas_cerca = v < mejor
            mejor = np.where(mas_cerca, v, mejor)
            ody = np.where(mas_cerca, dy, ody)
            odx = np.where(mas_cerca, dx, odx)
    piso = np.where(mascara, terreno_z - baja, np.inf).astype("float64")
    orden = np.argsort(-np.where(mascara & np.isfinite(dist), dist, -1.0), axis=None)
    for k in orden[:int(mascara.sum())]:
        y, x = divmod(int(k), cols)
        if mejor[y, x] < d[y, x]:
            py, px = y + ody[y, x], x + odx[y, x]
            if piso[y, x] < piso[py, px]:
                piso[py, px] = piso[y, x]
    return np.maximum(piso, np.where(mascara, terreno_z - tope, -np.inf))


def receptor_del_rio(geom_wgs84, lineas):
    """El cauce con nombre, mucho más largo que el río (más de 2 veces), que toca el río (a menos de `TOCA_M`):
    (nombre, línea en EPSG:9377) o None."""
    g = gpd.GeoSeries([geom_wgs84], crs=cuenca_rio.CRS_GEOGRAFICO).to_crs(cuenca_rio.CRS_TRABAJO).iloc[0]
    for nombre, linea in lineas or []:
        if not nombre:
            continue
        l9 = gpd.GeoSeries([linea], crs=cuenca_rio.CRS_GEOGRAFICO).to_crs(cuenca_rio.CRS_TRABAJO).iloc[0]
        if l9.length > 2 * g.length and l9.distance(g) < TOCA_M and l9.intersection(g.buffer(100)).length > 0:
            return nombre, l9
    return None


def extremos_del_trazo(r: cuenca_rio.CuencaDeRio, geom_wgs84) -> dict | None:
    """Propuesta de dónde empieza y dónde acaba el río dibujado, para que la persona la corrija: el final es el punto del
    trazo con la cota más baja del relieve (mediana de 3x3 celdas) y el inicio es el punto del trazo más lejano de él.
    Devuelve {"inicio": (lon, lat), "fin": (lon, lat)} o None si no hay trazo dentro del modelo de elevación."""
    from shapely.geometry import Point
    g = gpd.GeoSeries([geom_wgs84], crs=cuenca_rio.CRS_GEOGRAFICO).to_crs(cuenca_rio.CRS_TRABAJO).iloc[0]
    pts = []
    for parte in getattr(g, "geoms", [g]):
        for sub in getattr(parte, "geoms", [parte]):
            coords = sub.exterior.coords if sub.geom_type == "Polygon" else getattr(sub, "coords", [])
            pts.extend(coords)
    if not pts:
        return None
    pts = np.array([(p[0], p[1]) for p in pts])
    with rasterio.open(r.dem.ruta) as src:
        z = src.read(1).astype("float32")
        tr = src.transform
    filas, cols = rasterio.transform.rowcol(tr, pts[:, 0], pts[:, 1])
    filas, cols = np.asarray(filas), np.asarray(cols)
    ok = (filas >= 1) & (filas < z.shape[0] - 1) & (cols >= 1) & (cols < z.shape[1] - 1)
    if ok.sum() < 2:
        return None
    pts, filas, cols = pts[ok], filas[ok], cols[ok]
    cotas = np.array([np.median(z[f - 1:f + 2, c - 1:c + 2]) for f, c in zip(filas, cols)])
    cotas[cotas == terreno.NODATA] = np.inf
    i_fin = int(np.argmin(cotas))
    i_ini = int(np.argmax(np.hypot(pts[:, 0] - pts[i_fin, 0], pts[:, 1] - pts[i_fin, 1])))
    a_wgs = lambda p: tuple(float(v) for v in gpd.GeoSeries([Point(p[0], p[1])], crs=cuenca_rio.CRS_TRABAJO)
                            .to_crs(cuenca_rio.CRS_GEOGRAFICO).iloc[0].coords[0])
    return {"inicio": a_wgs(pts[i_ini]), "fin": a_wgs(pts[i_fin])}


def delinear_quemado(r: cuenca_rio.CuencaDeRio, geom_wgs84, lineas, nombre_rio: str = "", hueco_max: int | None = None,
                     fin_wgs84: tuple | None = None):
    """Cuenca con el cauce quemado hasta el receptor. Devuelve un diccionario (`cuenca`, `punto`, `cobertura`,
    `receptor`, `afluentes_quemados`, `celdas`) o None si no hay cauce que quemar."""
    g = gpd.GeoSeries([geom_wgs84], crs=cuenca_rio.CRS_GEOGRAFICO).to_crs(cuenca_rio.CRS_TRABAJO).iloc[0]
    with rasterio.open(r.dem.ruta) as src:
        z = src.read(1).astype("float32")
        perfil = src.profile
        tr = src.transform

    def raster(geom):
        partes = [x for x in getattr(geom, "geoms", [geom]) if not x.is_empty]
        if not partes:
            return np.zeros(z.shape, dtype=bool)
        return rasterio.features.rasterize([(x, 1) for x in partes], out_shape=z.shape, transform=tr, fill=0,
                                           all_touched=True).astype(bool)

    tramo = g.difference(r.cuenca.poligono.buffer(-DENTRO_M))
    m_rio = raster(tramo)
    if m_rio.sum() < 5:
        return None
    rec = receptor_del_rio(geom_wgs84, [(n, l) for n, l in lineas or [] if n != nombre_rio])
    m_rec = np.zeros_like(m_rio)
    quemados = 0
    if rec is not None:
        conf = rec[1].intersection(g.buffer(100)).centroid
        zona = raster(conf.buffer(RECEPTOR_KM * 1000))
        m_rec = raster(rec[1]) & zona
        for nom, linea in lineas or []:
            if not nom or nom in (nombre_rio, rec[0]):
                continue
            l9 = gpd.GeoSeries([linea], crs=cuenca_rio.CRS_GEOGRAFICO).to_crs(cuenca_rio.CRS_TRABAJO).iloc[0]
            if l9.length > AFLUENTE_MIN_M and l9.distance(rec[1]) < 100 and l9.distance(conf) < RECEPTOR_KM * 1000:
                m_rec |= raster(l9)
                quemados += 1
    m = m_rio | m_rec
    m = ndimage.binary_closing(m, structure=np.ones((3, 3)), iterations=3) | m
    m = ndimage.binary_dilation(m, structure=np.ones((3, 3)), iterations=DILATAR)
    m &= (z != terreno.NODATA)
    etiq, n = ndimage.label(m, structure=np.ones((3, 3)))
    if n == 0:
        return None
    tam = ndimage.sum(m, etiq, range(1, n + 1))
    m = etiq == (1 + int(np.argmax(tam)))
    ys, xs = np.nonzero(m)
    if fin_wgs84 is not None:
        # la persona (o la propuesta de `extremos_del_trazo`) marcó dónde acaba el cauce: la salida es la celda del cauce más cercana
        fx, fy = gpd.GeoSeries([Point(*fin_wgs84)], crs=cuenca_rio.CRS_GEOGRAFICO).to_crs(cuenca_rio.CRS_TRABAJO).iloc[0].coords[0]
        fr, fc = rasterio.transform.rowcol(tr, fx, fy)
        k = int(np.argmin(np.hypot(ys - fr, xs - fc)))
        salida = (int(ys[k]), int(xs[k]))
    elif rec is not None and (m & m_rec).sum() >= 5:
        # salida: el extremo del receptor más bajo (donde el río sigue hacia aguas abajo)
        cy, cx = rasterio.transform.rowcol(tr, conf.x, conf.y)
        cy = int(np.clip(cy, 0, z.shape[0] - 1))
        cx = int(np.clip(cx, 0, z.shape[1] - 1))
        yb, xb = np.nonzero(m & m_rec)
        dist = np.hypot(yb - cy, xb - cx)
        lejanos = np.nonzero(dist > 0.8 * dist.max())[0]
        pts = np.array([(yb[i], xb[i]) for i in lejanos], dtype=float)
        if len(pts) >= 4:
            _, etq = kmeans2(pts, 2, seed=1, minit="++")
            grupos = [pts[etq == k] for k in range(2) if (etq == k).any()]
        else:
            grupos = [pts]
        extremos = []
        for P in grupos:
            p = P[np.argmax(np.hypot(P[:, 0] - cy, P[:, 1] - cx))].astype(int)
            cota = float(np.median(z[max(0, p[0] - 3):p[0] + 4, max(0, p[1] - 3):p[1] + 4]))
            extremos.append((cota, (int(p[0]), int(p[1]))))
        salida = min(extremos)[1]
    if fin_wgs84 is None and not (rec is not None and (m & m_rec).sum() >= 5):
        rec = None
        # sin receptor: el extremo del cauce más lejano de la cuenca actual (aguas abajo)
        dc = ndimage.distance_transform_edt(~raster(r.cuenca.poligono.buffer(-DENTRO_M)))
        i0 = int(np.argmin(dc[ys, xs]))
        lejos = distancia_por_el_cauce(m, (int(ys[i0]), int(xs[i0])))
        lejos[~np.isfinite(lejos)] = -1
        salida = tuple(int(v) for v in np.unravel_index(int(np.argmax(lejos)), lejos.shape))
    dist = distancia_por_el_cauce(m, salida)
    piso = fondo_sin_subir(m, dist, z)
    z2 = z.copy()
    z2[m] = np.minimum(z[m], piso[m].astype("float32"))
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "quemado.tif"
        with rasterio.open(ruta, "w", **perfil) as d:
            d.write(z2, 1)
        flujo = terreno.acondicionar(ruta, robusto=True)
    kw = {} if hueco_max is None else {"hueco_max": hueco_max}
    punto, _ = cuenca_rio.ubicar_desembocadura(flujo, geom_wgs84, **kw)
    cuenca = terreno.delinear(flujo, punto)
    return {"cuenca": cuenca, "punto": punto, "flujo": flujo, "cobertura": cuenca_rio._cobertura(flujo, geom_wgs84, cuenca),
            "receptor": None if rec is None else rec[0], "afluentes_quemados": quemados, "celdas": int(m.sum())}
