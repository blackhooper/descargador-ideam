"""Buscador de rios, lagunas, cienagas y embalses por nombre.

Usa la hidrografia del IGAC (1:100.000) que el IDEAM publica en el mismo servidor que ya usa el descargador, sin clave:
`Cartografia_Basica/Hidrografia/MapServer`. Solo cerca del 16 % de los tramos de drenaje tienen nombre, pero estan los
rios grandes y medianos, y las lagunas, cienagas y embalses. Nada se descarga por adelantado: cada busqueda es una
consulta al servicio por nombre.

El servicio no ignora las tildes ni las mayusculas, asi que la consulta usa «_» (cualquier letra) en lugar de las
vocales y la comparacion fina se hace aqui, sobre el texto sin tildes. Los tramos con el mismo nombre se agrupan en
candidatos por cercania: «Rio Negro» o «Quebrada La Honda» existen en muchas partes del pais.
"""
import re
import time
import unicodedata

import geopandas as gpd
import requests
from shapely import make_valid
from shapely.geometry import shape
from shapely.ops import unary_union
from shapely.strtree import STRtree

from modules.idioma import tr

URL = "https://dhime.ideam.gov.co/server/rest/services/Cartografia_Basica/Hidrografia/MapServer"
# capa del servicio -> clave del tipo de objeto
CAPAS = {0: "drenaje", 1: "drenaje", 2: "cienaga", 3: "embalse", 4: "laguna"}
TIPOS = {"drenaje": "Río o quebrada", "cienaga": "Ciénaga", "embalse": "Embalse", "laguna": "Laguna"}
MIN_LETRAS = 3
MAX_PAGINAS = 5                 # el servicio da hasta 1.000 por consulta; con mas coincidencias se avisa y se pide afinar
MAX_CANDIDATOS = 25
SEPARACION_GRADOS = 0.003       # ~300 m: tramos del mismo nombre mas cerca que esto son el mismo cuerpo de agua
SIMPLIFICAR = 0.0005            # ~50 m: la geometria viaja simplificada (basta para ver y para elegir estaciones)
ANCHO_RIO_M = 100               # un rio es una linea: como area se usa una franja de esta mitad de ancho
# palabras que describen el tipo y no el nombre: no se mandan al servicio (traerian miles de tramos)
GENERICAS = {"rio", "quebrada", "cano", "caño", "laguna", "cienaga", "embalse", "canal", "arroyo", "de", "del", "la",
             "el", "los", "las", "y"}


class ErrorBusqueda(Exception):
    """Fallo para el usuario: el mensaje ya viene listo para mostrar (en el idioma actual)."""


def normalizar(texto):
    """Minusculas, sin tildes ni enies y con un solo espacio entre palabras."""
    texto = unicodedata.normalize("NFKD", str(texto or "").lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", texto)).strip()


def palabras(texto):
    return normalizar(texto).split()


def _patron_sql(palabra):
    """«bogota» -> «%B_G_T_%»: cada vocal es «_» para que la tilde no importe (la enie es «_» tambien)."""
    return "%" + re.sub(r"[AEIOU]", "_", palabra.upper()) + "%"


def clausula_where(texto):
    """Condicion SQL del servicio para el texto escrito, o None si no hay nada que buscar."""
    claves = [p for p in palabras(texto) if p not in GENERICAS and len(p) >= 2]
    if sum(len(p) for p in claves) < MIN_LETRAS:
        return None
    return " AND ".join(f"UPPER(nombre_geografico) LIKE '{_patron_sql(p)}'" for p in claves)


def _consultar(capa, where):
    """Entidades GeoJSON de una capa que cumplen `where` (con paginacion). Reintenta una vez ante un fallo de red."""
    entidades, desplazo = [], 0
    for _ in range(MAX_PAGINAS):
        params = {"where": where, "outFields": "nombre_geografico", "returnGeometry": "true", "outSR": 4326,
                  "maxAllowableOffset": SIMPLIFICAR, "resultOffset": desplazo, "orderByFields": "objectid", "f": "geojson"}
        for intento in range(2):
            try:
                r = requests.get(f"{URL}/{capa}/query", params=params, timeout=30)
                r.raise_for_status()
                datos = r.json()
                if "error" in datos:
                    raise ValueError(datos["error"])
                break
            except (requests.RequestException, ValueError):
                if intento:
                    raise
                time.sleep(1)
        pagina = datos.get("features") or []
        entidades += pagina
        if len(pagina) < 1000 and not datos.get("exceededTransferLimit"):
            return entidades, False
        desplazo += len(pagina)
    return entidades, True


def _agrupar(piezas):
    """Reparte las piezas [(geometria, ...)] en grupos que se tocan o quedan a menos de SEPARACION_GRADOS."""
    geoms = [p["geom"] for p in piezas]
    arbol = STRtree(geoms)
    padre = list(range(len(piezas)))

    def raiz(i):
        while padre[i] != i:
            padre[i] = padre[padre[i]]
            i = padre[i]
        return i

    for i, g in enumerate(geoms):
        for j in arbol.query(g.buffer(SEPARACION_GRADOS)):
            padre[raiz(int(j))] = raiz(i)
    grupos = {}
    for i, p in enumerate(piezas):
        grupos.setdefault(raiz(i), []).append(p)
    return list(grupos.values())


def _longitud_km(geom):
    """Largo de un rio en km. Un rio de cauce doble es un poligono: su largo es la mitad del perimetro."""
    g = gpd.GeoSeries([geom], crs="EPSG:4326").to_crs(epsg=3116).iloc[0]
    partes = getattr(g, "geoms", [g])
    metros = sum(x.length / 2 if x.geom_type.endswith("Polygon") else x.length for x in partes)
    return metros / 1000


def _area_km2(geom):
    return gpd.GeoSeries([geom], crs="EPSG:4326").to_crs(epsg=3116).area.iloc[0] / 1e6


def candidatos(texto, entidades):
    """Candidatos (rios, lagunas…) a partir de las entidades [(tipo, nombre, geometria)]: los que contienen todas las
    palabras escritas, agrupados por nombre y cercania y ordenados: primero el nombre igual al escrito y luego los
    mas grandes."""
    buscadas = palabras(texto)
    por_nombre = {}
    for tipo, nombre, geom in entidades:
        norm = normalizar(nombre)
        if not geom.is_empty and all(p in norm for p in buscadas):
            por_nombre.setdefault((norm, tipo), {"nombre": nombre, "piezas": []})["piezas"].append(
                {"geom": geom, "tipo": tipo})
    consulta = " ".join(buscadas)
    salida = []
    for (norm, tipo), datos in por_nombre.items():
        for grupo in _agrupar(datos["piezas"]):
            geom = unary_union([p["geom"] if p["geom"].is_valid else make_valid(p["geom"]) for p in grupo])
            lineas = tipo == "drenaje"
            salida.append({"nombre": datos["nombre"], "tipo": tipo, "geom": geom, "norm": norm,
                           "tamano": _longitud_km(geom) if lineas else _area_km2(geom), "es_linea": lineas,
                           "centro": (geom.representative_point().y, geom.representative_point().x)})
    salida.sort(key=lambda c: (c["norm"] != consulta, c["norm"].replace("rio ", "", 1) != consulta, -c["tamano"]))
    return salida[:MAX_CANDIDATOS]


def buscar(texto):
    """Busca por nombre. Devuelve (candidatos, truncado). `truncado`: hay mas coincidencias de las que se trajeron.
    Lanza ErrorBusqueda con un mensaje para el usuario si no hay red o el servicio falla."""
    where = clausula_where(texto)
    if where is None:
        raise ErrorBusqueda(tr("Escribe al menos {n} letras del nombre.", n=MIN_LETRAS))
    entidades, truncado = [], False
    try:
        for capa, tipo in CAPAS.items():
            hallados, corto = _consultar(capa, where)
            truncado = truncado or corto
            for f in hallados:
                nombre = (f.get("properties") or {}).get("nombre_geografico")
                if nombre and f.get("geometry"):
                    entidades.append((tipo, str(nombre).strip(), shape(f["geometry"])))
    except (requests.RequestException, ValueError):
        raise ErrorBusqueda(tr("No se pudo consultar la hidrografía del IDEAM. Revisa la conexión e inténtalo de nuevo."))
    return candidatos(texto, entidades), truncado


def etiqueta(c):
    """Texto de una opcion de la lista: «Río Bogotá · río o quebrada · 330 km · 4,61° N, 74,07° O»."""
    from modules.idioma import actual
    tam = f"{c['tamano']:,.0f}" if c["tamano"] >= 10 else f"{c['tamano']:.1f}"
    tam = tam.replace(",", ".") if actual() != "en" else tam
    if actual() != "en":
        tam = tam.replace(".", ",") if c["tamano"] < 10 else tam
    medida = f"{tam} km" if c["es_linea"] else f"{tam} km²"
    lat, lon = c["centro"]
    ns, eo = ("N" if lat >= 0 else "S"), (tr("O") if lon < 0 else "E")
    coord = f"{abs(lat):.2f}° {ns}, {abs(lon):.2f}° {eo}"
    if actual() != "en":
        coord = coord.replace(".", ",")
    return f"{c['nombre']} · {tr(TIPOS[c['tipo']])} · {medida} · {coord}"


def como_area(c):
    """GeoDataFrame de poligonos (WGS84) para usar el candidato como area de estudio. Un rio es una linea: se le da
    una franja de ANCHO_RIO_M a cada lado; el buffer de la app agrega las estaciones cercanas."""
    geom = c["geom"]
    # un rio puede mezclar lineas (cauce sencillo) y poligonos (cauce doble): todo pasa a poligono
    partes = getattr(geom, "geoms", [geom])
    poligonos = [g for g in partes if g.geom_type in ("Polygon", "MultiPolygon")]
    lineas = [g for g in partes if g.geom_type in ("LineString", "MultiLineString")]
    if lineas:
        franjas = gpd.GeoSeries(lineas, crs="EPSG:4326").to_crs(epsg=3116).buffer(ANCHO_RIO_M).to_crs(epsg=4326)
        poligonos += list(franjas)
    geom = unary_union(poligonos)
    return gpd.GeoDataFrame(geometry=[geom if geom.is_valid else geom.buffer(0)], crs="EPSG:4326")
