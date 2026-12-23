"""Del río elegido en el buscador a su cuenca propia, y a qué zona hidrográfica oficial pertenece.

El buscador (`modules/buscador_rios.py`) da la línea del río (hidrografía 1:100.000 del IGAC). Aquí se hace lo que un
hidrólogo haría a mano en un SIG: ubicar la desembocadura del río sobre el modelo de elevación y delimitar todo lo que
drena hacia ese punto (`terreno.delinear`). La cuenca sale **hasta la desembocadura del propio río**, no hasta la del
río al que le entrega el agua.

Dos cosas se muestran por separado, porque no son lo mismo:

1. **La cuenca propia del río**, calculada con el relieve (Copernicus GLO-30, 30 m).
2. **A qué unidad oficial pertenece**: área, zona y subzona hidrográfica de la Zonificación Hidrográfica de Colombia
   del IDEAM, que el IDEAM publica en su servicio de mapas. El Teusacá, por ejemplo, tiene su cuenca propia y a la vez
   es parte de la subzona hidrográfica del río Bogotá.

Este módulo no sabe nada de la página: recibe la geometría del río (WGS84) y devuelve resultados.
"""
from __future__ import annotations

import math
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio.features
import requests
from scipy import ndimage
from shapely.geometry import box
from shapely.ops import unary_union

from estudio import terreno
from estudio.terreno import CRS_GEOGRAFICO, CRS_TRABAJO, ErrorTerreno

URL_ZONIFICACION = ("https://dhime.ideam.gov.co/server/rest/services/Cartografia_Tematica/"
                    "ZonificacionHidrografica/MapServer")
CAPA_ZONIFICACION = 0            # «Zonificación Hidrográfica 2025»; la capa 1 es la de 2013
PLAZO_S = (5, 30)

TOLERANCIA_CELDAS = 5            # el IGAC (1:100.000) y el modelo no coinciden al metro: se acepta 5 celdas (150 m)
COBERTURA_MINIMA = 0.8           # menos de esto del río dentro de su cuenca: se avisa
HUECO_MAX_CELDAS = 100           # ~3 km: lo más que se sigue el agua para saltar un hueco de la línea del IGAC
SALTO_ACUMULACION = 3.0          # al entregar al río receptor, la acumulación se multiplica al menos por esto
MARGEN_MIN_GRADOS = 0.06         # margen mínimo alrededor del río para que quepan sus afluentes (~7 km)
MARGEN_RELATIVO = 0.25           # y un cuarto de lo que mide el río
AMPLIACION_GRADOS = 0.1
MAX_AMPLIACIONES = 6
MAX_GRADOS_CUADRADOS = 1.5       # ~18.000 km² de ventana (~20 millones de celdas de 30 m): más no cabe en el servidor


@dataclass
class CuencaDeRio:
    cuenca: terreno.Cuenca
    desembocadura_wgs84: tuple          # (lon, lat)
    bbox: tuple                         # ventana del modelo de elevación usada, WGS84
    dem: terreno.DemPreparado
    flujo: object                       # terreno.Flujo
    cobertura_cauce: float              # fracción del río del IGAC que queda dentro de la cuenca calculada (0 a 1)
    ampliaciones: int
    avisos: list[str] = field(default_factory=list)

    def poligono_wgs84(self):
        return gpd.GeoSeries([self.cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0]


# ---------------------------------------------------------------------------------------------------------------
# Avance visible
# ---------------------------------------------------------------------------------------------------------------
PASOS = {   # clave -> título (el detalle lo pone cada paso al empezar: qué hace y de dónde saca los datos)
    "relieve": "Leer el relieve",
    "preparar": "Preparar el relieve",
    "desembocadura": "Ubicar la desembocadura",
    "cuenca": "Delimitar la cuenca",
    "zonificacion": "Consultar la zonificación hidrográfica",
}


class Avance:
    """Lo que el cálculo va haciendo, para mostrarlo en la página mientras corre en otro hilo (no hay pantallas de
    carga: la persona ve qué se descarga, de dónde y en qué paso va). `pasos` mantiene el orden de PASOS con su estado
    («pendiente», «activo» o «hecho»); `datos` guarda lo que ya se puede dibujar en el mapa (ventana, desembocadura y
    cuenca)."""

    def __init__(self):
        self._candado = threading.Lock()
        self._pasos = {c: {"clave": c, "titulo": t, "estado": "pendiente", "detalle": "", "inicio": 0.0, "fin": 0.0}
                       for c, t in PASOS.items()}
        self._datos: dict = {}
        self.inicio = time.time()
        self.aviso_actual = ""

    def paso(self, clave: str, detalle: str = ""):
        """Empieza (o repite) un paso: los anteriores pasan a «hecho» y los siguientes a «pendiente»."""
        with self._candado:
            claves = list(self._pasos)
            i = claves.index(clave)
            ahora = time.time()
            for c in claves[:i]:
                p = self._pasos[c]
                if p["estado"] != "hecho":
                    p["estado"], p["fin"] = "hecho", ahora
            for c in claves[i + 1:]:
                self._pasos[c].update(estado="pendiente", detalle="", inicio=0.0, fin=0.0)
            p = self._pasos[clave]
            p.update(estado="activo", detalle=detalle, inicio=ahora, fin=0.0)

    def dato(self, clave: str, valor):
        with self._candado:
            self._datos[clave] = valor

    def terminar(self):
        with self._candado:
            ahora = time.time()
            for p in self._pasos.values():
                if p["estado"] != "hecho":
                    p["estado"], p["fin"] = "hecho", ahora

    def instantanea(self):
        """(pasos, datos, segundos) copiados, para dibujar sin carreras con el hilo del cálculo."""
        with self._candado:
            ahora = time.time()
            pasos = [dict(p, segundos=((p["fin"] or ahora) - p["inicio"]) if p["inicio"] else 0.0)
                     for p in self._pasos.values()]
            return pasos, dict(self._datos), ahora - self.inicio


def _km(bbox):
    o, s, e, n = bbox
    return (e - o) * 111.32 * math.cos(math.radians((s + n) / 2)), (n - s) * 110.57


# ---------------------------------------------------------------------------------------------------------------
# Ventana de trabajo
# ---------------------------------------------------------------------------------------------------------------
def ventana_inicial(geom_wgs84) -> tuple:
    """Rectángulo (oeste, sur, este, norte) del río con un margen para su cuenca. Lanza ErrorTerreno si el río es
    tan largo que la ventana no cabe."""
    o, s, e, n = geom_wgs84.bounds
    margen = max(MARGEN_MIN_GRADOS, MARGEN_RELATIVO * max(e - o, n - s))
    bbox = (o - margen, s - margen, e + margen, n + margen)
    _comprobar_tamano(bbox)
    return bbox


def _comprobar_tamano(bbox):
    grados2 = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    if grados2 > MAX_GRADOS_CUADRADOS:
        raise ErrorTerreno(
            f"La cuenca de este río es demasiado grande para calcularla aquí (la ventana pasaría de "
            f"{MAX_GRADOS_CUADRADOS * 12_300:,.0f} km²).".replace(",", ".") +
            " Usa el estudio hidrológico con un punto de cierre más arriba, o elige un afluente.")


# ---------------------------------------------------------------------------------------------------------------
# Desembocadura
# ---------------------------------------------------------------------------------------------------------------
def mascara_del_rio(flujo: terreno.Flujo, geom_wgs84, tolerancia_celdas: int = TOLERANCIA_CELDAS) -> np.ndarray:
    """Celdas de la grilla que cubren el río del IGAC (líneas y cauces dobles) más una tolerancia."""
    geom = gpd.GeoSeries([geom_wgs84], crs=CRS_GEOGRAFICO).to_crs(CRS_TRABAJO).iloc[0]
    partes = [g for g in getattr(geom, "geoms", [geom]) if not g.is_empty]
    mascara = rasterio.features.rasterize([(g, 1) for g in partes], out_shape=flujo.forma, transform=flujo.transform,
                                          fill=0, all_touched=True, dtype="uint8").astype(bool)
    if tolerancia_celdas > 0:
        mascara = ndimage.binary_dilation(mascara, structure=np.ones((3, 3), bool), iterations=tolerancia_celdas)
    return mascara


def _siguiente_del_rio(c: int, destino: np.ndarray, plano: np.ndarray, acc: np.ndarray, salto: float) -> int:
    """Celda del río a la que drena la celda `c`, o -1 si ahí termina el río (su desembocadura).

    Si el agua pasa a una celda con `salto` veces más acumulación, ya es del río receptor: -1. Si sale de las celdas del
    río, se sigue su camino hasta HUECO_MAX_CELDAS: la línea del IGAC (1:100.000) tiene huecos de más de un kilómetro,
    y si el agua vuelve a las celdas del río, el hueco no es el final del río. Si no vuelve, o antes pasa al receptor, sí
    lo es."""
    actual = c
    for paso in range(HUECO_MAX_CELDAS + 1):
        d = destino[actual]
        if d < 0 or acc[d] >= salto * acc[actual]:
            return -1
        if plano[d]:
            return int(d)
        actual = d
    return -1


def ubicar_desembocadura(flujo: terreno.Flujo, geom_wgs84, salto: float = SALTO_ACUMULACION
                         ) -> tuple[terreno.PuntoCierre, float]:
    """Celda donde el río entrega su agua, y qué fracción de su cauce drena hasta ahí.

    Se parte de las celdas que cubre el río del IGAC. En cada una se sigue el agua (D8) mientras siga dentro del río y
    se cuenta cuántas celdas del río llegan a cada celda. La desembocadura es la celda donde termina el recorrido y se
    juntan más celdas del río. Así no depende de cuál extremo de la línea es el de aguas abajo: lo dice el relieve.

    Cuidado con el río receptor: cerca de la confluencia el margen de tolerancia toca el cauce del río grande, y ese
    cauce tiene muchísima más acumulación. Si el agua pasa de una celda a otra cuya acumulación es `salto` veces
    mayor, esa celda ya es del receptor: el recorrido termina antes, en el último tramo propio del río. Un
    afluente de igual tamaño (que solo duplica la acumulación) no corta el recorrido."""
    mascara = mascara_del_rio(flujo, geom_wgs84)
    if mascara.sum() < 4:
        raise ErrorTerreno("El río no cae dentro del modelo de elevación.")
    acc = np.asarray(flujo.acc, dtype="float64").ravel()
    destino = terreno._destinos(flujo, np.ones(flujo.forma, dtype=bool))
    plano = mascara.ravel()
    celdas = np.flatnonzero(plano)
    orden = celdas[np.argsort(acc[celdas], kind="stable")]       # de aguas arriba a aguas abajo (la acumulación crece)
    masa = np.zeros(plano.size)
    masa[celdas] = 1.0
    salidas = []
    for c in orden:
        d = _siguiente_del_rio(c, destino, plano, acc, salto)
        if d < 0:
            salidas.append(c)
        else:
            masa[d] += masa[c]
    if not salidas:
        raise ErrorTerreno("No se pudo ubicar la desembocadura del río en el modelo de elevación.")
    salidas = np.asarray(salidas)
    mejor = salidas[np.lexsort((acc[salidas], masa[salidas]))[-1]]      # más celdas del río; empata la mayor acumulación
    fila, col = divmod(int(mejor), flujo.forma[1])
    x, y = rasterio.transform.xy(flujo.transform, fila, col)
    punto = terreno.PuntoCierre(x, y, x, y, distancia_m=0.0, area_aportante_km2=float(acc[mejor] * flujo.area_celda_km2),
                                fila=fila, columna=col)
    return punto, float(masa[mejor] / celdas.size)


# ---------------------------------------------------------------------------------------------------------------
# Cuenca del río
# ---------------------------------------------------------------------------------------------------------------
def calcular(geom_wgs84, leer_dem=terreno.leer_copernicus, carpeta: Path | None = None,
             avance: Avance | None = None) -> CuencaDeRio:
    """Cuenca propia de un río. Lee el modelo de elevación de una ventana alrededor del río y, si la cuenca sale
    cortada por el borde, amplía la ventana hacia ese lado y repite (hasta MAX_AMPLIACIONES veces o hasta que la
    ventana ya no quepa)."""
    carpeta = Path(carpeta or tempfile.mkdtemp(prefix="cuenca_rio_"))
    avance = avance or Avance()
    bbox = ventana_inicial(geom_wgs84)
    avisos = []
    for ampliaciones in range(MAX_AMPLIACIONES + 1):
        ancho, alto = _km(bbox)
        avance.dato("ventana", bbox)
        avance.paso("relieve", f"Copernicus GLO-30 (ESA), 30 m, desde copernicus-dem-30m.s3.amazonaws.com. Solo se lee la "
                               f"ventana del mapa: {ancho:.0f} × {alto:.0f} km."
                    + (f" Ampliada {ampliaciones} {'vez' if ampliaciones == 1 else 'veces'} porque la cuenca tocaba el "
                       "borde." if ampliaciones else ""))
        dem = leer_dem(bbox, carpeta / f"dem_{ampliaciones}.tif")
        avance.paso("preparar", "Rellena depresiones y planicies y calcula hacia dónde corre el agua en cada celda (D8) y "
                                "cuánta llega. La primera vez de la sesión tarda más porque compila el cálculo.")
        flujo = terreno.acondicionar(dem.ruta, robusto=True)
        avance.paso("desembocadura", "Sigue el agua sobre el río del IGAC y busca la celda donde lo entrega al río receptor.")
        punto, _ = ubicar_desembocadura(flujo, geom_wgs84)
        avance.dato("desembocadura", _a_wgs84(punto.x, punto.y))
        avance.paso("cuenca", "Junta todas las celdas que drenan hasta la desembocadura.")
        cuenca = terreno.delinear(flujo, punto)
        avance.dato("poligono", gpd.GeoSeries([cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0])
        cobertura = float((mascara_del_rio(flujo, geom_wgs84, 1) & cuenca.mascara).sum()
                          / max(1, mascara_del_rio(flujo, geom_wgs84, 1).sum()))
        if not cuenca.cortada:
            break
        if ampliaciones == MAX_AMPLIACIONES:
            avisos.append("La cuenca sigue tocando el borde del modelo después de ampliarlo varias veces: puede estar "
                          "cortada y el área saldría menor que la real.")
            break
        nueva = terreno.ampliar_bbox(bbox, cuenca.lados_borde, AMPLIACION_GRADOS * (1 + ampliaciones))
        try:
            _comprobar_tamano(nueva)
        except ErrorTerreno:
            avisos.append("La cuenca toca el borde del modelo y ya no se puede ampliar más aquí: está cortada y el "
                          "área saldría menor que la real.")
            break
        bbox = nueva
    lon, lat = _a_wgs84(punto.x, punto.y)
    if cobertura < COBERTURA_MINIMA:
        avisos.append(f"Solo el {cobertura:.0%} del río dibujado por el IGAC cae dentro de la cuenca calculada: el río del "
                      "mapa y el del relieve se parecen poco. Revisa el mapa antes de usar la cuenca.")
    return CuencaDeRio(cuenca, (lon, lat), bbox, dem, flujo, cobertura, ampliaciones, avisos)


def cuenca_completa(geom_wgs84, avance: Avance | None = None, **kw) -> dict:
    """Cuenca propia del río y su zonificación oficial, como datos simples (cabe en una caché o en un trabajo). Si el
    servicio de zonificación falla, `zonas` queda en None y la cuenca se muestra igual."""
    avance = avance or Avance()
    r = calcular(geom_wgs84, avance=avance, **kw)
    poligono = r.poligono_wgs84()
    avance.paso("zonificacion", "Pregunta al servicio de mapas del IDEAM (dhime.ideam.gov.co, Zonificación Hidrográfica "
                                "2025) qué área, zona y subzona toca la cuenca.")
    try:
        zonas = [vars(u) for u in zonificacion(poligono)]
    except ErrorTerreno:
        zonas = None
    from estudio import reglas_cuenca
    revisiones = reglas_cuenca.revisar(r, geom_wgs84, [UnidadOficial(**z) for z in zonas] if zonas else None)
    avance.terminar()
    return {"revisiones": [vars(x) for x in revisiones], "nivel": reglas_cuenca.nivel(revisiones),
            "poligono": poligono.wkt, "area_km2": r.cuenca.area_km2, "elev_min": r.cuenca.elev_min,
            "elev_max": r.cuenca.elev_max, "desembocadura": r.desembocadura_wgs84, "cobertura": r.cobertura_cauce,
            "avisos": r.avisos, "zonas": zonas}


def _a_wgs84(x, y):
    from pyproj import Transformer
    return Transformer.from_crs(CRS_TRABAJO, CRS_GEOGRAFICO, always_xy=True).transform(x, y)


# ---------------------------------------------------------------------------------------------------------------
# Zonificación hidrográfica oficial (IDEAM)
# ---------------------------------------------------------------------------------------------------------------
@dataclass
class UnidadOficial:
    area: str                 # «Magdalena Cauca»
    zona: str                 # «Alto Magdalena»
    subzona: str              # «Río Bogotá»
    cod_ah: int
    cod_zh: int
    cod_szh: int
    area_km2: float           # de la subzona completa
    en_cuenca_km2: float      # cuánto de la cuenca calculada cae dentro de ella
    fraccion_cuenca: float    # parte de la cuenca que cae dentro (0 a 1)
    fraccion_subzona: float   # parte de la subzona que ocupa la cuenca (0 a 1)


def zonificacion(poligono_wgs84, capa: int = CAPA_ZONIFICACION, post=requests.post) -> list[UnidadOficial]:
    """Subzonas hidrográficas del IDEAM que toca la cuenca, de la que más a la que menos área aporta. Consulta el
    servicio del IDEAM (sin clave). Lanza ErrorTerreno con un mensaje para la persona si el servicio no responde."""
    try:
        r = post(f"{URL_ZONIFICACION}/{capa}/query", data={
            "where": "1=1", "geometry": _esri(poligono_wgs84.simplify(0.001)),
            "geometryType": "esriGeometryPolygon", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects",
            "outFields": "cod_ah,cod_zh,cod_szh,nom_ah,nombre_zh,nombre_szh,area_ha", "returnGeometry": "true",
            "outSR": 4326, "maxAllowableOffset": 0.0005, "f": "geojson"}, timeout=PLAZO_S)
        r.raise_for_status()
        datos = r.json()
        if "error" in datos:
            raise ValueError(datos["error"])
    except (requests.RequestException, ValueError) as e:
        raise ErrorTerreno("No se pudo consultar la zonificación hidrográfica del IDEAM. Inténtalo de nuevo en un "
                           "momento.") from e
    from shapely.geometry import shape
    cuenca = gpd.GeoSeries([poligono_wgs84], crs=CRS_GEOGRAFICO).to_crs(CRS_TRABAJO).iloc[0]
    total = cuenca.area
    unidades = []
    for f in datos.get("features", []):
        p = f["properties"]
        sub = gpd.GeoSeries([shape(f["geometry"])], crs=CRS_GEOGRAFICO).to_crs(CRS_TRABAJO).iloc[0]
        dentro = cuenca.intersection(sub).area
        if dentro <= 0:
            continue
        unidades.append(UnidadOficial(
            area=(p.get("nom_ah") or "").strip(), zona=(p.get("nombre_zh") or "").strip(),
            subzona=(p.get("nombre_szh") or "").strip(), cod_ah=int(p["cod_ah"]), cod_zh=int(p["cod_zh"]),
            cod_szh=int(p["cod_szh"]), area_km2=float(p["area_ha"]) / 100, en_cuenca_km2=dentro / 1e6,
            fraccion_cuenca=dentro / total, fraccion_subzona=dentro / sub.area if sub.area else 0.0))
    unidades.sort(key=lambda u: -u.en_cuenca_km2)
    return unidades


def _esri(poligono):
    """Polígono en el formato JSON de ArcGIS (anillos), que el servicio acepta como filtro espacial."""
    partes = getattr(poligono, "geoms", [poligono])
    anillos = []
    for p in partes:
        anillos.append([list(c) for c in p.exterior.coords])
        anillos += [[list(c) for c in i.coords] for i in p.interiors]
    import json
    return json.dumps({"rings": anillos, "spatialReference": {"wkid": 4326}})
