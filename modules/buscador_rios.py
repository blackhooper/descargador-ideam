"""Buscador de rios, lagunas, cienagas y embalses por nombre.

Usa la hidrografia del IGAC (1:100.000) que el IDEAM publica en el mismo servidor que ya usa el descargador, sin clave:
`Cartografia_Basica/Hidrografia/MapServer`. Solo cerca del 16 % de los tramos de drenaje tienen nombre, pero estan los
rios grandes y medianos, y las lagunas, cienagas y embalses. Nada se descarga por adelantado: cada busqueda es una
consulta al servicio por nombre.

El servicio no ignora las tildes ni las mayusculas, asi que la consulta usa «_» (cualquier letra) en lugar de las
vocales y la comparacion fina se hace aqui, sobre el texto sin tildes. Los tramos con el mismo nombre se agrupan en
candidatos por cercania: «Rio Negro» o «Quebrada La Honda» existen en muchas partes del pais.
"""
import csv
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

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
RUTA_INDICE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "nombres_hidrografia.csv")
MAX_SUGERENCIAS = 8
PLAZO_S = (5, 15)               # (conectar, leer) por consulta: un servicio colgado no deja la busqueda esperando minutos
REINTENTOS_CAPA = 2             # veces que se vuelve a pedir una capa que no respondio, antes de dar la busqueda por incompleta
INTENTOS = 4                    # el servidor del IDEAM falla a ratos (en una prueba, 1 de cada 3 consultas): se reintenta
MAX_PAGINAS = 5                 # el servicio da hasta 1.000 por consulta; con mas coincidencias se avisa y se pide afinar
MAX_CANDIDATOS = 25
SEPARACION_GRADOS = 0.003       # ~300 m: tramos del mismo nombre mas cerca que esto son el mismo cuerpo de agua
SIMPLIFICAR = 0.0005            # ~50 m: la geometria viaja simplificada (basta para ver y para elegir estaciones)
ANCHO_RIO_M = 100               # un rio es una linea: como area se usa una franja de esta mitad de ancho
# palabras que describen el tipo y no el nombre: no se mandan al servicio (traerian miles de tramos)
GENERICAS = {"rio", "quebrada", "cano", "caño", "laguna", "cienaga", "embalse", "canal", "arroyo", "de", "del", "la",
             "el", "los", "las", "y"}


class ErrorCapa(Exception):
    """Una capa del servicio no respondio tras los reintentos; el mensaje dice por que (para el registro y el aviso)."""


def causa_de(e):
    """Motivo corto de un fallo de red: «tiempo agotado», «HTTP 503», «sin conexión», «respuesta no válida»."""
    if isinstance(e, requests.Timeout):
        return "tiempo agotado"
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}"
    if isinstance(e, requests.ConnectionError):
        return "sin conexión"
    if isinstance(e, ValueError):
        return "respuesta no válida"
    return type(e).__name__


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
        for intento in range(INTENTOS):
            try:
                r = requests.get(f"{URL}/{capa}/query", params=params, timeout=PLAZO_S)
                r.raise_for_status()
                datos = r.json()
                if "error" in datos:
                    raise ValueError(datos["error"])
                break
            except (requests.RequestException, ValueError) as e:
                if intento == INTENTOS - 1:
                    raise ErrorCapa(causa_de(e)) from e
                time.sleep(.5 * (intento + 1))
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
    salida = []
    for (norm, tipo), datos in por_nombre.items():
        for grupo in _agrupar(datos["piezas"]):
            geom = unary_union([p["geom"] if p["geom"].is_valid else make_valid(p["geom"]) for p in grupo])
            lineas = tipo == "drenaje"
            salida.append({"nombre": datos["nombre"], "tipo": tipo, "geom": geom, "norm": norm,
                           "tamano": _longitud_km(geom) if lineas else _area_km2(geom), "es_linea": lineas,
                           "centro": (geom.representative_point().y, geom.representative_point().x)})
    return ordenar(salida, texto)


def ordenar(cands, texto):
    """Candidatos en orden: primero el nombre igual al escrito (con o sin «rio»), luego los mas grandes; con tope."""
    consulta = " ".join(palabras(texto))
    return sorted(cands, key=lambda c: (c["norm"] != consulta, c["norm"].replace("rio ", "", 1) != consulta,
                                        -c["tamano"]))[:MAX_CANDIDATOS]


def unir(texto, *respuestas):
    """Junta varias respuestas de `buscar` (primero los rios, luego las demas capas) en una sola, ya ordenada."""
    cands = [c for r in respuestas for c in r[0]]
    return ordenar(cands, texto), any(r[1] for r in respuestas), any(r[2] for r in respuestas)


@lru_cache(maxsize=1)
def indice():
    """Nombres de la hidrografia del IDEAM [(nombre sin tildes, nombre, tipo)], para sugerir mientras se escribe sin
    consultar al servicio (`data/nombres_hidrografia.csv`: los nombres distintos de cada capa, una sola vez). Sin el
    archivo, queda vacio y el buscador sigue funcionando sin sugerencias."""
    try:
        with open(RUTA_INDICE, encoding="utf-8", newline="") as f:
            return tuple((normalizar(r["nombre"]), r["nombre"], r["tipo"]) for r in csv.DictReader(f))
    except OSError:
        return ()


def sugerir(texto, n=MAX_SUGERENCIAS):
    """Hasta `n` nombres del indice que encajan con lo escrito hasta ahora, [(nombre, tipo)]. Cada palabra escrita debe
    estar en el nombre; van antes los que empiezan igual, luego los que tienen una palabra que empieza asi y al final
    los que solo la contienen (los mas cortos primero: «Rio Bogota» antes que «Quebrada Bogotacito»)."""
    buscadas = palabras(texto)
    if sum(len(p) for p in buscadas) < 2:
        return []
    completo = " ".join(buscadas)
    puntuados = []
    for norm, nombre, tipo in indice():
        if not all(p in norm for p in buscadas):
            continue
        pal = norm.split()
        if norm == completo or norm.replace("rio ", "", 1) == completo:
            nivel = 0
        elif norm.startswith(completo) or all(any(w.startswith(p) for w in pal) for p in buscadas):
            nivel = 1
        else:
            nivel = 2
        puntuados.append((nivel, len(norm), nombre, tipo))
    puntuados.sort()
    return [(nombre, tipo) for _, _, nombre, tipo in puntuados[:n]]


def buscar(texto, tipos=None, exacto=False):
    """Busca por nombre. Devuelve (candidatos, truncado, incompleta). `truncado`: hay mas coincidencias de las que se
    trajeron. `incompleta`: alguna capa no respondio, asi que faltan lagunas, cienagas, embalses o rios.
    Las capas se consultan a la vez (el servicio tarda unos 3 s por consulta: en fila eran 15 s o mas). `tipos`: solo
    las capas de esos tipos (el indice ya dice de que tipo es un nombre, y asi no se espera a las capas que se cuelgan).
    `exacto`: solo los que se llaman igual que `texto`, no los que lo contienen. Lanza ErrorBusqueda con un mensaje para el usuario si ninguna capa responde."""
    where = clausula_where(texto)
    if where is None:
        raise ErrorBusqueda(tr("Escribe al menos {n} letras del nombre.", n=MIN_LETRAS))

    def una(capa):
        try:
            return _consultar(capa, where)
        except (requests.RequestException, ValueError, ErrorCapa) as e:
            causas.append(str(e) if isinstance(e, ErrorCapa) else causa_de(e))
            return None

    causas = []
    capas = [c for c, t in CAPAS.items() if tipos is None or t in tipos]
    with ThreadPoolExecutor(max_workers=len(capas)) as pool:
        respuestas = list(pool.map(una, capas))
        for _ in range(REINTENTOS_CAPA):      # una capa que no responde deja rios sin piezas: se vuelve a pedir solo esa
            faltan = [i for i, r in enumerate(respuestas) if r is None]
            if not faltan:
                break
            time.sleep(1.5)
            for i, r in zip(faltan, pool.map(una, [capas[i] for i in faltan])):
                respuestas[i] = r
    if all(r is None for r in respuestas):
        print(f"[buscador_rios] sin respuesta del IDEAM para {texto!r}: {causas}", flush=True)   # al registro del servidor
        raise ErrorBusqueda(tr("No se pudo consultar la hidrografía del IDEAM ({causa}). Vuelve a intentarlo: el servidor "
                               "del IDEAM falla a ratos.", causa=", ".join(sorted(set(causas)))))
    entidades, truncado = [], False
    for capa, respuesta in zip(capas, respuestas):
        tipo = CAPAS[capa]
        if respuesta is None:
            continue
        hallados, corto = respuesta
        truncado = truncado or corto
        for f in hallados:
            nombre = (f.get("properties") or {}).get("nombre_geografico")
            if nombre and f.get("geometry"):
                entidades.append((tipo, str(nombre).strip(), shape(f["geometry"])))
    cands = candidatos(texto, entidades)
    for c in cands:      # un rio de una busqueda incompleta puede venir con piezas de menos (cuenca de un trozo)
        c["incompleta"] = any(r is None for r in respuestas)
    if exacto:
        cands = [c for c in cands if c["norm"] == normalizar(texto)]
    return cands, truncado, any(r is None for r in respuestas)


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
