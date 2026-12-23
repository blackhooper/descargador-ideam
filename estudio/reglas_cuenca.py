"""Reglas lógicas para proponer y revisar cuencas de un río sin que una persona tenga que mirarlas una por una.

`cuenca_rio.calcular` obtiene una cuenca; aquí se decide **si es de fiar** y **qué opciones se ofrecen**:

1. Desembocadura por el relieve y nunca dentro del río receptor (`revisar_desembocadura`).
2. Río completo: todo el cauce dibujado cae dentro de la cuenca (`revisar_cobertura`).
3. Sin bordes cortados: la cuenca no toca el borde del modelo de elevación (`revisar_borde`).
4. Coherencia con la zonificación oficial del IDEAM y, si existe, con un área oficial (`revisar_oficial`).
5. Varias opciones: hasta la desembocadura, subcuencas por confluencia y cuenca mayor (`proponer`).
6. Desde un lugar cualquiera: cauce más cercano y las mismas opciones (`proponer_desde_punto`).
7. Confianza a la vista: cada opción lleva sus revisiones y un nivel global (`nivel`).

Todo se calcula con lo que ya hay en memoria (sin red): la zonificación y el área oficial se pasan como argumentos.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import rasterio.transform

from estudio import cuenca_rio, terreno

PASA, AVISA, FALLA = "pasa", "avisa", "falla"

COBERTURA_BUENA = 0.95        # del cauce dentro de la cuenca: por encima, sin dudas
COBERTURA_MINIMA = cuenca_rio.COBERTURA_MINIMA
TOL_AREA_OFICIAL = (0.02, 0.05)    # diferencia relativa: hasta 2 % pasa, hasta 5 % avisa, más falla
FRACCION_SUBZONA_MIN = 0.9         # parte de la cuenca que debe caer en su subzona principal
DIST_DESEMBOCADURA_M = (500.0, 2000.0)  # distancia al extremo más bajo de la línea: hasta 500 m pasa, hasta 2 km avisa
UMBRAL_SUBCUENCAS_RELATIVO = 0.03  # las subcuencas se cortan en afluentes de al menos 3 % del área de la cuenca


@dataclass
class Revision:
    regla: str
    estado: str          # PASA, AVISA o FALLA
    mensaje: str


@dataclass
class Opcion:
    clave: str           # «hasta_desembocadura», «subcuencas», «cuenca_mayor»
    titulo: str
    cuenca: terreno.Cuenca | None
    area_km2: float
    revisiones: list[Revision] = field(default_factory=list)
    subcuencas: terreno.Subcuencas | None = None
    detalle: str = ""

    @property
    def nivel(self) -> str:
        return nivel(self.revisiones)


def nivel(revisiones: list[Revision]) -> str:
    """Resumen de confianza: «alta» si todo pasa, «revisar» si hay avisos, «baja» si alguna regla falla."""
    estados = {r.estado for r in revisiones}
    return "baja" if FALLA in estados else "revisar" if AVISA in estados else "alta"


# ---------------------------------------------------------------------------------------------------------------
# Revisiones (regla 1 a 4)
# ---------------------------------------------------------------------------------------------------------------
def _km(metros):
    return f"{metros / 1000:.1f}".replace(".", ",")


def tramo_bajo(r: cuenca_rio.CuencaDeRio, geom_wgs84, fraccion: float = 0.05):
    """Vértices del río dibujado (líneas y orillas de cauces dobles) que están en el `fraccion` más bajo del modelo de
    elevación: el final del río. Devuelve (x, y de esos vértices, elevaciones de todos los vértices), en EPSG:9377."""
    import geopandas as gpd
    from shapely.geometry import Point
    coords = []

    def recoger(g):
        if g is None or g.is_empty:
            return
        if g.geom_type in ("LineString", "LinearRing"):
            coords.extend(g.coords)
        elif g.geom_type == "Polygon":
            coords.extend(g.exterior.coords)
        elif hasattr(g, "geoms"):
            for h in g.geoms:
                recoger(h)
    recoger(geom_wgs84)
    if not coords:
        return np.empty((0, 2)), np.empty(0)
    proj = gpd.GeoSeries([Point(c[0], c[1]) for c in coords], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO)
    xy = np.array([(p.x, p.y) for p in proj])
    dem = np.asarray(r.flujo.dem, dtype="float64")
    f, c = rasterio.transform.rowcol(r.flujo.transform, xy[:, 0], xy[:, 1])
    f, c = np.asarray(f), np.asarray(c)
    dentro = (f >= 0) & (f < dem.shape[0]) & (c >= 0) & (c < dem.shape[1])
    z = np.full(len(xy), np.nan)
    z[dentro] = dem[f[dentro], c[dentro]]
    z[z == terreno.NODATA] = np.nan
    valido = ~np.isnan(z)
    if not valido.any():
        return np.empty((0, 2)), np.empty(0)
    xy, z = xy[valido], z[valido]
    return xy[z <= np.quantile(z, fraccion)], z


def revisar_desembocadura(r: cuenca_rio.CuencaDeRio, geom_wgs84) -> Revision:
    """Regla 1. La desembocadura sale del relieve (`ubicar_desembocadura`), y aquí se contrasta con el dibujo del IGAC:
    debe quedar en el tramo más bajo del río dibujado. Si queda en medio del río, se cortó la cuenca o se eligió un
    tramo equivocado; si queda lejos de todo el tramo bajo, el agua del modelo y el río dibujado no se parecen.
    (El río receptor no se puede reconocer por su acumulación: la ventana de elevación solo cubre el río elegido y no
    trae lo que viene de aguas arriba del receptor.)"""
    nombre = "Desembocadura"
    bajos, z = tramo_bajo(r, geom_wgs84)
    if len(bajos) == 0:
        return Revision(nombre, AVISA, "No se pudo comparar con el final del río dibujado.")
    p = r.cuenca.punto
    d = float(np.min(np.hypot(bajos[:, 0] - p.x, bajos[:, 1] - p.y)))
    if d <= DIST_DESEMBOCADURA_M[0]:
        return Revision(nombre, PASA, f"Queda en el tramo más bajo del río dibujado (a {d:,.0f} m).".replace(",", "."))
    if d <= DIST_DESEMBOCADURA_M[1]:
        return Revision(nombre, AVISA, f"Queda a {_km(d)} km del tramo más bajo del río dibujado: revisa el mapa.")
    return Revision(nombre, FALLA, f"Queda a {_km(d)} km del tramo más bajo del río dibujado: el punto está en "
                    "medio del río o en otro cauce.")


def _km(metros):
    return f"{metros / 1000:.1f}".replace(".", ",")


def revisar_cobertura(r: cuenca_rio.CuencaDeRio) -> Revision:
    """Regla 2. Todo el cauce dibujado debe quedar dentro de la cuenca."""
    c = r.cobertura_cauce
    if c >= COBERTURA_BUENA:
        return Revision("Río completo", PASA, f"{c:.0%} del cauce queda dentro de la cuenca.")
    if c >= COBERTURA_MINIMA:
        return Revision("Río completo", AVISA, f"{c:.0%} del cauce queda dentro: revisa el tramo que sale en el mapa.")
    return Revision("Río completo", FALLA, f"Solo {c:.0%} del cauce queda dentro de la cuenca: la desembocadura o el "
                    "río dibujado están mal.")


def revisar_borde(r: cuenca_rio.CuencaDeRio) -> Revision:
    """Regla 3. La cuenca no debe tocar el borde del modelo de elevación."""
    if not r.cuenca.cortada:
        n = f" tras ampliar la ventana {r.ampliaciones} vez(ces)" if r.ampliaciones else ""
        return Revision("Sin bordes cortados", PASA, f"La cuenca no toca el borde del modelo{n}.")
    lados = ", ".join(r.cuenca.lados_borde)
    return Revision("Sin bordes cortados", FALLA, f"La cuenca toca el borde del modelo ({lados}): el área real es mayor.")


def revisar_oficial(r: cuenca_rio.CuencaDeRio, unidades: list[cuenca_rio.UnidadOficial] | None = None,
                    area_oficial_km2: float | None = None) -> list[Revision]:
    """Regla 4. Compara con la zonificación del IDEAM (`unidades`, de `cuenca_rio.zonificacion`) y con un área oficial
    si se conoce. Sin ninguno de los dos devuelve una lista vacía: no se inventa una comprobación."""
    out = []
    area = r.cuenca.area_km2
    if area_oficial_km2:
        dif = abs(area - area_oficial_km2) / area_oficial_km2
        est = PASA if dif <= TOL_AREA_OFICIAL[0] else AVISA if dif <= TOL_AREA_OFICIAL[1] else FALLA
        out.append(Revision("Área oficial", est, f"{area:,.1f} km² calculados frente a {area_oficial_km2:,.1f} km² "
                            f"oficiales ({dif:.1%} de diferencia).".replace(",", "_").replace(".", ",").replace("_", ".")))
    if unidades:
        top = unidades[0]
        nombres = f"{top.subzona} ({top.zona})"
        if top.fraccion_cuenca < FRACCION_SUBZONA_MIN:
            out.append(Revision("Subzona oficial", AVISA, f"Solo el {top.fraccion_cuenca:.0%} de la cuenca cae en "
                                f"{nombres}; cruza {len(unidades)} subzonas. Un río propio no suele cruzar límites: revisa."))
        elif area > top.area_km2 * 1.02:
            out.append(Revision("Subzona oficial", FALLA, f"La cuenca ({area:,.0f} km²) es mayor que su subzona "
                                f"{nombres} ({top.area_km2:,.0f} km²).".replace(",", ".")))
        else:
            out.append(Revision("Subzona oficial", PASA, f"Cae en {nombres} y cabe dentro de ella "
                                f"({top.fraccion_subzona:.0%} de la subzona)."))
    return out


def revisar(r: cuenca_rio.CuencaDeRio, geom_wgs84, unidades=None, area_oficial_km2=None) -> list[Revision]:
    """Todas las revisiones de una cuenca de río (reglas 1 a 4)."""
    return [revisar_desembocadura(r, geom_wgs84), revisar_cobertura(r), revisar_borde(r)] + revisar_oficial(
        r, unidades, area_oficial_km2)


# ---------------------------------------------------------------------------------------------------------------
# Opciones (regla 5) y lugar cualquiera (regla 6)
# ---------------------------------------------------------------------------------------------------------------
def cuenca_mayor_punto(flujo: terreno.Flujo, punto: terreno.PuntoCierre, salto: float = cuenca_rio.SALTO_ACUMULACION,
                       max_celdas: int = cuenca_rio.HUECO_MAX_CELDAS) -> terreno.PuntoCierre | None:
    """Primera celda del río receptor: se sigue el agua desde la desembocadura hasta una celda con `salto` veces más
    acumulación. None si no la hay (la salida es el borde del modelo, un sumidero o la línea nunca entra a otro río)."""
    destino = terreno._destinos(flujo, np.ones(flujo.forma, dtype=bool))
    acc = np.asarray(flujo.acc, dtype="float64").ravel()
    ancho = flujo.forma[1]
    actual = punto.fila * ancho + punto.columna
    base = acc[actual]
    for _ in range(max_celdas):
        d = destino[actual]
        if d < 0:
            return None
        if acc[d] >= salto * base:
            fila, col = divmod(int(d), ancho)
            x, y = rasterio.transform.xy(flujo.transform, fila, col)
            return terreno.PuntoCierre(x, y, x, y, distancia_m=0.0, area_aportante_km2=float(acc[d] * flujo.area_celda_km2),
                                       fila=fila, columna=col)
        actual = d
    return None


def proponer(r: cuenca_rio.CuencaDeRio, geom_wgs84, unidades=None, area_oficial_km2=None) -> list[Opcion]:
    """Opciones para elegir, cada una con su área y sus revisiones: la cuenca hasta la desembocadura (la recomendada),
    las subcuencas de sus afluentes principales y la cuenca mayor del río receptor (si cabe en la ventana)."""
    revs = revisar(r, geom_wgs84, unidades, area_oficial_km2)
    opciones = [Opcion("hasta_desembocadura", "Cuenca del río hasta su desembocadura", r.cuenca, r.cuenca.area_km2, revs)]

    umbral = max(r.flujo.area_celda_km2 * 4, r.cuenca.area_km2 * UMBRAL_SUBCUENCAS_RELATIVO)
    sub = terreno.subdividir(r.flujo, r.cuenca, umbral)
    if len(sub) > 1:
        opciones.append(Opcion("subcuencas", f"{len(sub)} subcuencas (una por afluente principal)", r.cuenca,
                               r.cuenca.area_km2, [Revision("Suma de subcuencas", PASA if abs(
                                   sub.tabla["area_km2"].sum() - r.cuenca.area_km2) < 1e-6 else FALLA,
                                   "Las subcuencas suman exactamente el área de la cuenca.")],
                               subcuencas=sub, detalle=f"Umbral de afluente: {umbral:,.2f} km²".replace(",", ".")))

    receptor = cuenca_mayor_punto(r.flujo, r.cuenca.punto)
    if receptor is not None:
        mayor = terreno.delinear(r.flujo, receptor)
        rv = [Revision("Contiene al río", PASA if mayor.mascara.ravel()[
            r.cuenca.punto.fila * r.flujo.forma[1] + r.cuenca.punto.columna] else FALLA,
            "La cuenca mayor incluye la cuenca propia del río.")]
        rv.append(revisar_borde_de(mayor))
        opciones.append(Opcion("cuenca_mayor", "Cuenca mayor a la que entrega su agua", mayor, mayor.area_km2, rv))
    return opciones


def revisar_borde_de(cuenca: terreno.Cuenca) -> Revision:
    if not cuenca.cortada:
        return Revision("Sin bordes cortados", PASA, "No toca el borde del modelo.")
    return Revision("Sin bordes cortados", FALLA, f"Toca el borde del modelo ({', '.join(cuenca.lados_borde)}): "
                    "está cortada y el área real es mayor.")


def proponer_desde_punto(r_flujo: terreno.Flujo, lon: float, lat: float, radio_m: float = 1000.0) -> terreno.Cuenca:
    """Regla 6: desde un lugar cualquiera se busca el cauce más cercano (`terreno.ubicar_punto_cierre`) y se delimita
    su cuenca. Lanza ErrorTerreno si no hay cauce dentro del radio. La interfaz debe mostrar la distancia al cauce
    (`cuenca.punto.distancia_m`) para que la persona vea cuánto se movió su punto."""
    punto = terreno.ubicar_punto_cierre(r_flujo, lon, lat, radio_m=radio_m)
    return terreno.delinear(r_flujo, punto)
