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
import rasterio.features
import rasterio.transform

from estudio import cuenca_rio, terreno

PASA, AVISA, FALLA = "pasa", "avisa", "falla"

COBERTURA_BUENA = 0.95        # del cauce dentro de la cuenca: por encima, sin dudas
COBERTURA_MINIMA = cuenca_rio.COBERTURA_MINIMA
TOL_AREA_OFICIAL = (0.02, 0.05)    # diferencia relativa: hasta 2 % pasa, hasta 5 % avisa, más falla
FRACCION_SUBZONA_MIN = 0.9         # parte de la cuenca que debe caer en su subzona principal
PLANO_MAX_DESNIVEL_M = 15.0          # un tramo con menos desnivel que esto y pendiente baja se considera plano
PLANO_MAX_PENDIENTE = 0.005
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
    plano = ""
    if d > DIST_DESEMBOCADURA_M[0]:
        # ¿el tramo que falta es casi plano? Entonces el relieve no puede seguir el río y la cuenca puede quedar corta
        elev_punto = float(np.asarray(r.flujo.dem, dtype="float64")[p.fila, p.columna])
        baja = elev_punto - float(np.min(z))
        if 0 <= baja <= PLANO_MAX_DESNIVEL_M and baja / d <= PLANO_MAX_PENDIENTE:
            plano = (f" El tramo que falta es casi plano (baja {baja:.0f} m en {_km(d)} km): el relieve no puede seguir "
                     "el río y la cuenca puede quedar corta.")
    if d <= DIST_DESEMBOCADURA_M[0]:
        return Revision(nombre, PASA, f"Queda en el tramo más bajo del río dibujado (a {d:,.0f} m).".replace(",", "."))
    if d <= DIST_DESEMBOCADURA_M[1]:
        return Revision(nombre, AVISA, f"Queda a {_km(d)} km del tramo más bajo del río dibujado: revisa el mapa." + plano)
    return Revision(nombre, FALLA, f"Queda a {_km(d)} km del tramo más bajo del río dibujado: el punto está en "
                    "medio del río o en otro cauce." + plano)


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


LLANURA_TRAMO_KM = 20.0              # se mide la pendiente de los últimos 20 km del río dibujado
LLANURA_PENDIENTE_MAX = 0.0008       # 0,8 m por km: por debajo, el tramo bajo es llanura (Cravo Sur 0,56; Teusacá 1,2; Risaralda 2,8)
LLANURA_MIN_CELDAS = 10


def pendiente_tramo_bajo(r: cuenca_rio.CuencaDeRio, geom_wgs84) -> float | None:
    """Pendiente (m/m) de los últimos `LLANURA_TRAMO_KM` km del río dibujado antes de la desembocadura, ajustada sobre
    las elevaciones del modelo de las celdas del cauce (distancia en línea recta a la desembocadura, un poco menor que
    la del cauce: la pendiente sale algo mayor, no menor). None si el río dibujado cubre menos de ese tramo."""
    flujo = r.flujo
    celdas = cuenca_rio.mascara_del_rio(flujo, geom_wgs84, 0)
    filas, cols = np.nonzero(celdas & r.cuenca.mascara)
    if len(filas) < LLANURA_MIN_CELDAS:
        return None
    x, y = rasterio.transform.xy(flujo.transform, filas, cols)
    d = np.hypot(np.asarray(x) - r.cuenca.punto.x, np.asarray(y) - r.cuenca.punto.y)
    z = np.asarray(flujo.dem, dtype="float64")[filas, cols]
    cerca = (d <= LLANURA_TRAMO_KM * 1000) & np.isfinite(z)
    if cerca.sum() < LLANURA_MIN_CELDAS or d.max() < 0.8 * LLANURA_TRAMO_KM * 1000:
        return None
    return float(np.polyfit(d[cerca], z[cerca], 1)[0])


def revisar_llanura(r: cuenca_rio.CuencaDeRio, geom_wgs84) -> Revision | None:
    """Regla 10. Aviso, solo cuando el tramo bajo del río es llano: en llanura el relieve casi no marca la divisoria y el
    límite oficial puede incluir terreno que, según el relieve, drena a otro río. Se vio con el Cravo Sur (prueba a ciegas:
    faltaban 249 km² de llanura que el relieve y el IGAC mandan al Meta). None si el tramo no es llano."""
    pendiente = pendiente_tramo_bajo(r, geom_wgs84)
    if pendiente is None or pendiente >= LLANURA_PENDIENTE_MAX:
        return None
    return Revision("Tramo bajo llano", AVISA,
                    f"Los últimos {LLANURA_TRAMO_KM:.0f} km del río bajan {f'{pendiente * 1000:.1f}'.replace('.', ',')} m por km. En una llanura así "
                    "el relieve casi no marca dónde termina la cuenca: el límite oficial puede incluir terreno que, según el "
                    "relieve, drena a otro río. Esta cuenca puede salir algo más corta que la oficial.")


def revisar(r: cuenca_rio.CuencaDeRio, geom_wgs84, unidades=None, area_oficial_km2=None) -> list[Revision]:
    """Todas las revisiones de una cuenca de río (reglas 1 a 4 y el aviso de llanura)."""
    llanura = revisar_llanura(r, geom_wgs84)
    return [revisar_desembocadura(r, geom_wgs84), revisar_cobertura(r), revisar_borde(r)] + revisar_oficial(
        r, unidades, area_oficial_km2) + ([llanura] if llanura else [])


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


# ---------------------------------------------------------------------------------------------------------------
# Afluentes del IGAC que el relieve no entrega al río (regla 8)
# ---------------------------------------------------------------------------------------------------------------
LONGITUD_MIN_AFLUENTE_KM = 3.0
FRACCION_FUERA_MIN = 0.5          # del afluente que cae fuera de la cuenca calculada
TOL_BOCA_M = 300.0                # el extremo del afluente debe tocar el río y caer dentro de la cuenca
MAX_AFLUENTES = 3
DISTANCIA_MAX_BLOQUE_M = 1000.0   # el bloque del afluente debe tocar (o casi) la cuenca calculada
AREA_MAX_RELATIVA = 0.5           # el bloque no puede ser más de la mitad de la cuenca: sería otro río
DESNIVEL_NACE_M = 10.0            # si el extremo del cauce junto al río está así de más alto que su otro extremo, nace ahí
DESCARTAR_NACE_JUNTO_AL_RIO = True  # False solo para medir (se registra el desnivel pero no se descarta)


@dataclass
class Afluente:
    nombre: str
    longitud_km: float
    fraccion_fuera: float             # del cauce del IGAC que cae fuera de la cuenca calculada
    area_km2: float                   # de la cuenca del afluente (0 si no se pudo delimitar)
    cuenca: terreno.Cuenca | None
    clara: bool                       # evidencia suficiente para sumarla
    motivo: str                       # por qué se suma, o por qué solo se avisa
    desnivel_m: float | None = None   # elevación del extremo junto al río − la del extremo libre (>0: nace junto al río)

    @property
    def nace_junto_al_rio(self) -> bool:
        """El cauce del IGAC no desemboca en el río: su extremo junto al río es su nacimiento (no es duda: es descarte)."""
        return DESCARTAR_NACE_JUNTO_AL_RIO and self.desnivel_m is not None and self.desnivel_m > DESNIVEL_NACE_M


def _elevacion(r: cuenca_rio.CuencaDeRio, punto) -> float | None:
    """Elevación del modelo original en el punto (EPSG de trabajo): media de las 3×3 celdas que lo rodean, sin vacíos."""
    dem = np.asarray(r.flujo.dem, dtype="float64")
    fila, col = rasterio.transform.rowcol(r.flujo.transform, punto.x, punto.y)
    ventana = dem[max(fila - 1, 0):fila + 2, max(col - 1, 0):col + 2]
    ventana = ventana[np.isfinite(ventana)]
    return float(ventana.mean()) if ventana.size and 0 <= fila < dem.shape[0] and 0 <= col < dem.shape[1] else None


def desnivel_extremos(r: cuenca_rio.CuencaDeRio, gp, rio) -> float | None:
    """Elevación del extremo del cauce `gp` que toca el río (`rio`) menos la de su extremo libre, en metros. Positivo: el
    cauce nace junto al río (como dos ríos que nacen juntos en la divisoria), no desemboca en él. None si no se puede
    decir (cauce partido en varias líneas, los dos extremos tocan el río, o sin elevación)."""
    from shapely.geometry import Point
    from shapely.ops import linemerge
    linea = linemerge(gp) if gp.geom_type == "MultiLineString" else gp
    if linea.geom_type != "LineString":
        return None
    a, b = Point(linea.coords[0]), Point(linea.coords[-1])
    toca = [e for e in (a, b) if e.distance(rio) <= TOL_BOCA_M]
    if len(toca) != 1:
        return None
    libre = b if toca[0] is a else a
    za, zb = _elevacion(r, toca[0]), _elevacion(r, libre)
    return None if za is None or zb is None else za - zb


def afluentes_perdidos(r: cuenca_rio.CuencaDeRio, geom_wgs84, lineas: list[tuple[str, object]]) -> list[Afluente]:
    """Regla 8. En el mapa del IGAC un afluente desemboca en el río, pero el relieve (D8) a veces manda su agua a otro
    lado, sobre todo donde sale de la montaña a una llanura plana: entonces su cuenca queda fuera. `lineas` son
    (nombre, geometría WGS84) de los cauces del IGAC alrededor de la cuenca. Devuelve los afluentes cuyo extremo toca el
    río dentro de la cuenca y que quedan casi todos fuera, con su cuenca (la del punto de mayor acumulación del
    afluente fuera de la cuenca). Es `clara` si el bloque no está cortado por el borde, toca la cuenca, no se cruza con
    ella y es menor que la mitad de la cuenca."""
    import geopandas as gpd
    from shapely.geometry import Point
    cuenca = r.cuenca
    rio = gpd.GeoSeries([geom_wgs84], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
    dentro_ancha = cuenca.poligono.buffer(TOL_BOCA_M)
    cand = []
    validas = [(n, g) for n, g in lineas if n and g is not None and not g.is_empty
               and g.geom_type in ("LineString", "MultiLineString")]
    if not validas:
        return []
    proy = gpd.GeoSeries([g for _, g in validas], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO)
    largos = proy.length.to_numpy()
    cerca = proy.intersects(rio.buffer(TOL_BOCA_M)).to_numpy()          # solo las que pasan junto al río
    for k in np.flatnonzero(cerca & (largos >= LONGITUD_MIN_AFLUENTE_KM * 1000)):
        nombre, gp, largo = validas[k][0], proy.iloc[k], float(largos[k])
        if gp.intersection(rio.buffer(100)).length > 0.5 * largo:       # es el propio río
            continue
        fuera = gp.difference(cuenca.poligono.buffer(150)).length / largo
        if fuera < FRACCION_FUERA_MIN:
            continue
        extremos = [Point(l.coords[i]) for l in getattr(gp, "geoms", [gp]) for i in (0, -1)]
        if not any(e.distance(rio) <= TOL_BOCA_M and dentro_ancha.contains(e) for e in extremos):
            continue
        cand.append((largo, nombre, gp, fuera))
    cand.sort(key=lambda t: -t[0])
    acc = np.asarray(r.flujo.acc, dtype="float64")
    out = []
    base_falla = any(x.estado == FALLA for x in (revisar_desembocadura(r, geom_wgs84), revisar_cobertura(r)))
    for largo, nombre, gp, fuera in cand[:MAX_AFLUENTES]:
        if base_falla:
            out.append(Afluente(nombre, largo / 1000, fuera, 0.0, None, False, "la cuenca del río no pasó las revisiones "
                                "de desembocadura o río completo: primero hay que corregirla"))
            continue
        mascara = rasterio.features.rasterize([(gp, 1)], out_shape=r.flujo.forma, transform=r.flujo.transform, fill=0,
                                              all_touched=True, dtype="uint8").astype(bool)
        mascara &= ~cuenca.mascara
        mascara &= acc < 0.5 * acc[cuenca.punto.fila, cuenca.punto.columna]
        if not mascara.any():
            out.append(Afluente(nombre, largo / 1000, fuera, 0.0, None, False, "no se pudo ubicar su cauce en el relieve"))
            continue
        i = np.argmax(np.where(mascara, acc, -1))
        fila, col = divmod(int(i), r.flujo.forma[1])
        x, y = rasterio.transform.xy(r.flujo.transform, fila, col)
        punto = terreno.PuntoCierre(x, y, x, y, 0.0, float(acc[fila, col] * r.flujo.area_celda_km2), fila=fila, columna=col)
        try:
            bloque = terreno.delinear(r.flujo, punto)
        except terreno.ErrorTerreno:
            out.append(Afluente(nombre, largo / 1000, fuera, 0.0, None, False, "su cuenca salió vacía"))
            continue
        solape = float((bloque.mascara & cuenca.mascara).sum()) / max(1, bloque.celdas)
        distancia = bloque.poligono.distance(cuenca.poligono)
        motivos = []
        if bloque.cortada:
            motivos.append("toca el borde del modelo")
        if solape > 0.05:
            motivos.append("se cruza con la cuenca del río")
        if distancia > DISTANCIA_MAX_BLOQUE_M:
            motivos.append(f"queda a {distancia / 1000:.1f} km de la cuenca".replace(".", ","))
        if bloque.area_km2 > AREA_MAX_RELATIVA * cuenca.area_km2:
            motivos.append("es demasiado grande para ser un afluente")
        previos = [o.cuenca for o in out if o.cuenca is not None]
        if any((bloque.mascara & p.mascara).sum() > 0.5 * bloque.celdas for p in previos):
            continue                                             # el mismo bloque ya sumado por otro cauce
        desnivel = desnivel_extremos(r, gp, rio)
        if DESCARTAR_NACE_JUNTO_AL_RIO and desnivel is not None and desnivel > DESNIVEL_NACE_M:
            motivos.append(f"su extremo junto al río es el más alto del cauce ({desnivel:.0f} m sobre el otro): nace ahí, "
                           "no desemboca")
        clara = not motivos
        motivo = ("el IGAC lo dibuja desembocando en el río, el relieve manda su agua a otro lado y su cuenca toca la "
                  "cuenca del río" if clara else "; ".join(motivos))
        out.append(Afluente(nombre, largo / 1000, fuera, bloque.area_km2, bloque, clara, motivo, desnivel))
    return out


# Cabecera del río fuera de la cuenca (regla 8b)
NOMBRE_CABECERA = "Cabecera del río"
CABECERA_MIN_M = 1000.0            # el trozo del río dibujado que queda fuera debe medir al menos esto
CABECERA_FRACCION_TRAMO = 0.5      # del trozo, lo que debe caer en el bloque (el agua drena a lo largo del cauce dibujado)
CABECERA_TOL_M = 150.0             # el trozo empieza donde el río sale del contorno de la cuenca + esta tolerancia


def cabecera_perdida(r: cuenca_rio.CuencaDeRio, geom_wgs84) -> Afluente | None:
    """Regla 8b. El extremo alto del río dibujado por el IGAC queda fuera de la cuenca cuando el relieve (D8) manda el
    agua de la cabecera a otro cauce. Se toma el trozo de río que sale de la cuenca por arriba (de al menos
    `CABECERA_MIN_M`, con el otro extremo tocando la cuenca), la celda de mayor acumulación sobre él y su cuenca por
    relieve. Se suma solo si ese bloque contiene al menos `CABECERA_FRACCION_TRAMO` de las celdas del trozo (el agua sí
    drena a lo largo del cauce dibujado, no es cercanía) y cumple los límites de la regla 8. `None` si no aplica; un
    Afluente no `clara` (solo aviso) si aplica pero no hay evidencia suficiente. No quema el cauce en el relieve."""
    import geopandas as gpd
    from shapely.geometry import Point
    cuenca = r.cuenca
    rio = gpd.GeoSeries([geom_wgs84], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
    fuera = rio.difference(cuenca.poligono.buffer(CABECERA_TOL_M))
    if fuera.is_empty:
        return None
    trozos = [fuera] if fuera.geom_type == "LineString" else [g for g in getattr(fuera, "geoms", []) if g.geom_type == "LineString"]
    partes = [g for g in getattr(rio, "geoms", [rio]) if g.geom_type == "LineString"]
    if not partes:
        return None                                    # el «río» no es una línea (laguna, ciénaga): no aplica
    extremos_rio = [Point(l.coords[i]) for l in partes for i in (0, -1)]
    dentro_ancha = cuenca.poligono.buffer(TOL_BOCA_M + CABECERA_TOL_M)
    cand = []
    for t in trozos:
        if t.length < CABECERA_MIN_M:
            continue
        puntas = [Point(t.coords[0]), Point(t.coords[-1])]
        libre = [e for e in puntas if not dentro_ancha.contains(e)]
        tocan = [e for e in puntas if dentro_ancha.contains(e)]
        if len(libre) != 1 or len(tocan) != 1:
            continue
        if not any(libre[0].distance(e) <= 1.0 for e in extremos_rio):      # el extremo libre es un extremo del río
            continue
        cand.append(t)
    if not cand:
        return None
    t = max(cand, key=lambda g: g.length)
    acc = np.asarray(r.flujo.acc, dtype="float64")
    mascara = rasterio.features.rasterize([(t, 1)], out_shape=r.flujo.forma, transform=r.flujo.transform, fill=0,
                                          all_touched=True, dtype="uint8").astype(bool)
    mascara &= ~cuenca.mascara
    mascara &= acc < 0.5 * acc[cuenca.punto.fila, cuenca.punto.columna]
    nombre = NOMBRE_CABECERA
    if not mascara.any():
        return Afluente(nombre, t.length / 1000, 1.0, 0.0, None, False, "no se pudo ubicar su cauce en el relieve")
    i = np.argmax(np.where(mascara, acc, -1))
    fila, col = divmod(int(i), r.flujo.forma[1])
    x, y = rasterio.transform.xy(r.flujo.transform, fila, col)
    punto = terreno.PuntoCierre(x, y, x, y, 0.0, float(acc[fila, col] * r.flujo.area_celda_km2), fila=fila, columna=col)
    try:
        bloque = terreno.delinear(r.flujo, punto)
    except terreno.ErrorTerreno:
        return Afluente(nombre, t.length / 1000, 1.0, 0.0, None, False, "su cuenca salió vacía")
    motivos = []
    en_bloque = float((mascara & bloque.mascara).sum()) / max(1, int(mascara.sum()))
    if en_bloque < CABECERA_FRACCION_TRAMO:
        motivos.append(f"solo {en_bloque:.0%} del trozo de río drena a ese bloque por el relieve".replace(".", ","))
    if bloque.cortada:
        motivos.append("toca el borde del modelo")
    if float((bloque.mascara & cuenca.mascara).sum()) / max(1, bloque.celdas) > 0.05:
        motivos.append("se cruza con la cuenca del río")
    distancia = bloque.poligono.distance(cuenca.poligono)
    if distancia > DISTANCIA_MAX_BLOQUE_M:
        motivos.append(f"queda a {distancia / 1000:.1f} km de la cuenca".replace(".", ","))
    if bloque.area_km2 > AREA_MAX_RELATIVA * cuenca.area_km2:
        motivos.append("es demasiado grande para ser una cabecera")
    clara = not motivos
    motivo = ("el IGAC dibuja el río naciendo fuera de la cuenca y el relieve drena el trozo de cabecera a ese bloque"
              if clara else "; ".join(motivos))
    return Afluente(nombre, t.length / 1000, 1.0, bloque.area_km2, bloque, clara, motivo)


def revision_afluentes(afluentes: list[Afluente] | None, incompleto: str | None = None) -> Revision:
    """Resumen de la regla 8 para la lista de revisiones. `None` si no se pudo consultar los cauces del IGAC."""
    nombre = "Afluentes del IGAC"
    if afluentes is None and incompleto:
        return Revision(nombre, AVISA, "Los cauces del IGAC alrededor de la cuenca llegaron incompletos (" + incompleto +
                        "): no se usaron y no se revisó si algún afluente quedó fuera. Vuelva a calcular.")
    if afluentes is None:
        return Revision(nombre, AVISA, "No se pudieron consultar los cauces del IGAC alrededor de la cuenca: no se revisó "
                        "si algún afluente quedó fuera.")
    if not afluentes:
        return Revision(nombre, PASA, "Ningún afluente del IGAC desemboca en el río y queda fuera de la cuenca.")
    cabecera = [a for a in afluentes if a.nombre == NOMBRE_CABECERA]
    sumados = [a for a in afluentes if a.clara and a.nombre != NOMBRE_CABECERA]
    nacen = [a for a in afluentes if not a.clara and a.nace_junto_al_rio]
    dudosos = [a for a in afluentes if not a.clara and not a.nace_junto_al_rio]
    partes = []
    if nacen:
        partes.append("No se sumó " + ", ".join(a.nombre for a in nacen) + ": el cauce del IGAC nace junto al río (su otro "
                      "extremo está más bajo), no desemboca en él.")
    if sumados:
        partes.append("Se sumó la cuenca de " + ", ".join(f"{a.nombre} ({a.area_km2:.1f} km²)".replace(".", ",")
                                                          for a in sumados) + ": el IGAC los dibuja desembocando en el río "
                      "pero el relieve mandaba su agua a otro lado.")
    if any(a.clara for a in cabecera):
        a = next(a for a in cabecera if a.clara)
        area = f"{a.area_km2:.1f}".replace(".", ",")
        partes.append(f"Se sumó la cabecera del río ({area} km²): el IGAC lo dibuja naciendo fuera de la cuenca y el relieve "
                      "drena ese trozo de cauce a ese terreno.")
    if dudosos:
        partes.append("Sin sumar por falta de evidencia: " + "; ".join(f"{a.nombre} ({a.motivo})" for a in dudosos) + ".")
    return Revision(nombre, AVISA if dudosos else PASA, " ".join(partes))


# ---------------------------------------------------------------------------------------------------------------
# Río partido en el dibujo del IGAC (regla 10)
# ---------------------------------------------------------------------------------------------------------------
PARTIDO_HUECO_M = 15000.0      # otro tramo con el mismo nombre a menos de esto del río dibujado
PARTIDO_LARGO_M = 5000.0       # y de al menos este largo


def revisar_rio_partido(geom_wgs84, otros_tramos):
    """Regla 10: el IGAC a veces dibuja un río en varios tramos separados (embalses, ciénagas, huecos del dibujo) y la
    búsqueda los entrega como ríos distintos. Si hay otros tramos con el mismo nombre cerca, la cuenca calculada es la del
    tramo elegido y puede dejar fuera la parte alta o baja. `otros_tramos`: geometrías WGS84 con el mismo nombre.
    Devuelve una Revision (AVISA) o None."""
    if not otros_tramos:
        return None
    import geopandas as gpd
    rio = gpd.GeoSeries([geom_wgs84], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
    cercanos = []
    for g in otros_tramos:
        t = gpd.GeoSeries([g], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
        if t.length >= PARTIDO_LARGO_M and rio.distance(t) <= PARTIDO_HUECO_M:
            cercanos.append((t.length, rio.distance(t)))
    if not cercanos:
        return None
    largo = sum(x[0] for x in cercanos) / 1000
    hueco = min(x[1] for x in cercanos) / 1000
    return Revision("Río partido", AVISA,
                    f"El IGAC dibuja {len(cercanos)} tramo{'s' if len(cercanos) > 1 else ''} más con el mismo nombre ({largo:.0f} km "
                    f"en total) a {f"{hueco:.1f}".replace(".", ",")} km del elegido: el río puede estar partido (un embalse, una ciénaga o un hueco del "
                    "dibujo) y esta cuenca ser solo la de un tramo, sin su parte alta o baja. Revisa el mapa.")


# ---------------------------------------------------------------------------------------------------------------
# Tramo plano que el relieve no sigue (regla 9)
# ---------------------------------------------------------------------------------------------------------------
PLANO_COTA_M = 10.0               # la llanura estimada llega hasta 10 m sobre la cota más baja del tramo dibujado
PLANO_DISTANCIA_MAX_M = 3000.0    # y hasta 3 km del tramo
PLANO_TRAMO_MIN_M = 1000.0        # el tramo dibujado que falta debe medir al menos 1 km


def tramo_sin_seguir(r: cuenca_rio.CuencaDeRio, geom_wgs84):
    """Parte del río dibujado que queda fuera de la cuenca (a más de 300 m adentro del borde), en EPSG:9377. None si no
    hay, si mide menos de `PLANO_TRAMO_MIN_M` o si no toca la cuenca (no es una continuación del río)."""
    import geopandas as gpd
    rio = gpd.GeoSeries([geom_wgs84], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
    tramo = rio.difference(r.cuenca.poligono.buffer(-300))
    if tramo.is_empty or tramo.length < PLANO_TRAMO_MIN_M or tramo.distance(r.cuenca.poligono) > 300:
        return None
    return tramo


def es_plano(r: cuenca_rio.CuencaDeRio, geom_wgs84) -> bool:
    """El mensaje de `revisar_desembocadura` dice «casi plano» cuando el tramo que falta baja poco."""
    rev = revisar_desembocadura(r, geom_wgs84)
    return rev.estado != PASA and "casi plano" in rev.mensaje


def estimar_tramo_plano(r: cuenca_rio.CuencaDeRio, geom_wgs84, lineas: list[tuple[str, object]] | None):
    """Regla 9. Si el río dibujado sigue más allá del cierre por una llanura casi plana, el relieve (D8) manda el agua
    de la llanura a otro lado y la cuenca queda corta. Estimación: se suman las celdas de la llanura (hasta
    `PLANO_COTA_M` sobre la cota más baja del tramo, a menos de `PLANO_DISTANCIA_MAX_M` de él), conectadas con el
    tramo, que están más cerca de él que de cualquier otro cauce largo del IGAC (`lineas`) y que no son ya de la cuenca.
    Devuelve {"poligono" (EPSG:9377), "area_km2", "tramo_km", "cota_m"} o None si no aplica. Es un estimado, no una
    delimitación: los parámetros son fijos y no se ajustaron a ningún río."""
    import geopandas as gpd
    from scipy import ndimage
    from shapely.geometry import shape as _shape
    from shapely.ops import unary_union
    if not es_plano(r, geom_wgs84):
        return None
    tramo = tramo_sin_seguir(r, geom_wgs84)
    if tramo is None:
        return None
    f = r.flujo

    def rasterizar(geoms):
        geoms = [g for g in geoms if not g.is_empty]
        if not geoms:
            return np.zeros(f.forma, dtype=bool)
        return rasterio.features.rasterize([(g, 1) for g in geoms], out_shape=f.forma, transform=f.transform, fill=0,
                                           all_touched=True).astype(bool)
    m_tramo = rasterizar(getattr(tramo, "geoms", [tramo]))
    dem = np.asarray(f.dem, dtype="float64")
    valido = dem != terreno.NODATA
    if not (m_tramo & valido).any():
        return None
    cota = float(np.min(dem[m_tramo & valido]))
    paso = f.transform.a
    d_tramo = ndimage.distance_transform_edt(~m_tramo) * paso
    d_otras = np.full(f.forma, np.inf)
    from shapely import make_valid
    rio_m = gpd.GeoSeries([geom_wgs84], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
    propio = unary_union([make_valid(x).buffer(100) for x in getattr(rio_m, 'geoms', [rio_m]) if not x.is_empty])
    largas = []
    if lineas:
        proy = gpd.GeoSeries([g for n, g in lineas if g is not None and not g.is_empty],
                             crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO)
        def es_propia(g):
            try:
                return make_valid(g).intersection(propio).length >= 0.5 * g.length
            except Exception:                                  # geometría rota del servicio: se toma como ajena
                return False
        largas = [g for g in proy if g.length >= 3000 and not es_propia(g)]
    if largas:
        d_otras = ndimage.distance_transform_edt(~rasterizar(largas)) * paso
    plano = valido & (dem <= cota + PLANO_COTA_M) & ~r.cuenca.mascara & (d_tramo < PLANO_DISTANCIA_MAX_M) & (d_tramo < d_otras)
    etiquetas, _ = ndimage.label(plano)
    tocan = set(np.unique(etiquetas[ndimage.binary_dilation(m_tramo, iterations=2)])) - {0}
    if not tocan:
        return None
    sel = np.isin(etiquetas, list(tocan))
    area = float(sel.sum() * f.area_celda_km2)
    if area <= 0:
        return None
    poligono = unary_union([_shape(g) for g, v in rasterio.features.shapes(sel.astype("uint8"), mask=sel,
                                                                           transform=f.transform) if v == 1])
    # largo del tramo: distancia en línea recta del cierre a lo más lejano que se dibuja (el perímetro de un cauce doble
    # contaría las dos orillas)
    p0 = r.cuenca.punto
    lejos = max(float(np.hypot(x - p0.x, y - p0.y)) for g in getattr(tramo, "geoms", [tramo]) for x, y in (
        g.exterior.coords if g.geom_type == "Polygon" else g.coords))
    return {"poligono": poligono, "area_km2": area, "tramo_km": lejos / 1000, "cota_m": cota}
