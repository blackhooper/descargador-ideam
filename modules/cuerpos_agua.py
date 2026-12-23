"""Cuerpos de agua dentro de un departamento o un municipio, tengan nombre o no.

Sirve para ubicar nacimientos: si se sabe que en cierto municipio nace un rio, se ve toda su hidrografia aunque el
tramo no tenga nombre. Los limites salen de la capa de municipios del IDEAM (`Cartografia_Basica/Municipios`; un
departamento es la union de sus municipios) y los cuerpos de agua de la misma hidrografia 1:100.000 del IGAC que usa
`buscador_rios`. Nada se descarga por adelantado.

Un departamento entero puede tener decenas de miles de tramos: se cuentan primero, las paginas se piden a la vez y hay
un tope por capa (MAX_TRAMOS). Si hay mas, se avisa y se pide elegir un municipio.
"""
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import requests
from shapely import make_valid
from shapely.geometry import shape
from shapely.ops import unary_union
from shapely.prepared import prep

from modules.buscador_rios import CAPAS, INTENTOS, ErrorBusqueda, causa_de, normalizar
from modules.buscador_rios import URL as URL_HIDROGRAFIA
from modules.idioma import tr

URL_MUNICIPIOS = "https://dhime.ideam.gov.co/server/rest/services/Cartografia_Basica/Municipios/MapServer/0/query"
PLAZO_S = (5, 20)
POR_PAGINA = 1000
MAX_TRAMOS = 6000                # por capa; los rios de cauce sencillo son la capa grande (un departamento tiene decenas de miles)
SIMPLIFICAR_LIMITE = 0.002       # ~200 m
SIMPLIFICAR_MUNICIPIO = 0.0005
TODOS = "*"                      # «todo el departamento»


def _pedir(url, params):
    """JSON del servicio; reintenta ante un fallo de red (el servidor del IDEAM falla a ratos). Lanza
    requests.RequestException o ValueError."""
    for intento in range(INTENTOS):
        try:
            r = requests.get(url, params={"f": "json", **params}, timeout=PLAZO_S)
            r.raise_for_status()
            datos = r.json()
            if "error" in datos:
                raise ValueError(datos["error"])
            return datos
        except (requests.RequestException, ValueError):
            if intento == INTENTOS - 1:
                raise
            time.sleep(.5 * (intento + 1))


def _sql(texto):
    return str(texto).replace("'", "''")


@lru_cache(maxsize=1)
def _lista_municipios():
    """[(num_dane, municipio, departamento)] de todo el pais, sin geometria (un par de miles de filas pequenas)."""
    filas, desplazo = [], 0
    while True:
        datos = _pedir(URL_MUNICIPIOS, {"where": "1=1", "outFields": "nom_mpio,nom_dpto,num_dane",
                                        "returnGeometry": "false", "resultOffset": desplazo,
                                        "orderByFields": "num_dane"})
        pagina = [f["attributes"] for f in datos.get("features") or []]
        filas += pagina
        if len(pagina) < POR_PAGINA and not datos.get("exceededTransferLimit"):
            break
        desplazo += len(pagina)
    return tuple((a["num_dane"], a["nom_mpio"], a["nom_dpto"]) for a in filas
                 if a.get("num_dane") and a.get("nom_mpio") and a.get("nom_dpto") not in (None, "", "N/A"))


def departamentos():
    """Nombres de los departamentos, en orden alfabetico (sin tildes). Lanza ErrorBusqueda si el servicio no responde."""
    try:
        nombres = {d for _, _, d in _lista_municipios()}
    except (requests.RequestException, ValueError) as e:
        raise ErrorBusqueda(tr("No se pudo consultar la lista de departamentos del IDEAM ({causa}). Inténtalo de nuevo.", causa=causa_de(e))) from e
    return sorted(nombres, key=normalizar)


def municipios(departamento):
    """[(num_dane, nombre)] de los municipios del departamento, en orden alfabetico (sin tildes)."""
    try:
        filas = _lista_municipios()
    except (requests.RequestException, ValueError) as e:
        raise ErrorBusqueda(tr("No se pudo consultar la lista de municipios del IDEAM ({causa}). Inténtalo de nuevo.", causa=causa_de(e))) from e
    return sorted(((c, m) for c, m, d in filas if d == departamento), key=lambda x: normalizar(x[1]))


def _limpia(geom):
    return geom if geom.is_valid else make_valid(geom)


@lru_cache(maxsize=64)
def limite(departamento, municipio=TODOS):
    """Geometria (WGS84, simplificada) del municipio (por su codigo DANE) o, con TODOS, de todo el departamento.
    Lanza ErrorBusqueda si el servicio no responde o no la encuentra."""
    if municipio == TODOS:
        where, simple = f"nom_dpto = '{_sql(departamento)}'", SIMPLIFICAR_LIMITE
    else:
        where, simple = f"num_dane = '{_sql(municipio)}'", SIMPLIFICAR_MUNICIPIO
    try:
        datos = _pedir(URL_MUNICIPIOS, {"where": where, "outFields": "num_dane", "returnGeometry": "true",
                                        "outSR": 4326, "maxAllowableOffset": simple, "f": "geojson"})
    except (requests.RequestException, ValueError) as e:
        raise ErrorBusqueda(tr("No se pudo consultar el límite en el IDEAM ({causa}). Inténtalo de nuevo.", causa=causa_de(e))) from e
    geoms = [_limpia(shape(f["geometry"])) for f in datos.get("features") or [] if f.get("geometry")]
    if not geoms:
        raise ErrorBusqueda(tr("El IDEAM no devolvió el límite de esa zona."))
    return unary_union(geoms)


def _consultar_pagina(capa, caja, desplazo):
    """Entidades GeoJSON de una pagina de una capa dentro de la caja (oeste, sur, este, norte)."""
    params = {"where": "1=1", "outFields": "nombre_geografico", "returnGeometry": "true", "outSR": 4326,
              "geometry": ",".join(f"{v:.6f}" for v in caja), "geometryType": "esriGeometryEnvelope", "inSR": 4326,
              "spatialRel": "esriSpatialRelIntersects", "maxAllowableOffset": SIMPLIFICAR_MUNICIPIO,
              "resultOffset": desplazo, "resultRecordCount": POR_PAGINA, "orderByFields": "objectid", "f": "geojson"}
    return _pedir(f"{URL_HIDROGRAFIA}/{capa}/query", params).get("features") or []


def _consultar_capa(capa, caja):
    """(entidades, truncada) de una capa dentro de la caja. Si la primera pagina no se llena ya esta todo (una sola
    consulta); si no, se cuenta y el resto de las paginas se piden a la vez."""
    primera = _consultar_pagina(capa, caja, 0)
    if len(primera) < POR_PAGINA:
        return primera, False
    cuenta = _pedir(f"{URL_HIDROGRAFIA}/{capa}/query",
                    {"where": "1=1", "geometry": ",".join(f"{v:.6f}" for v in caja),
                     "geometryType": "esriGeometryEnvelope", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects",
                     "returnCountOnly": "true"}).get("count") or 0
    desplazos = list(range(POR_PAGINA, min(cuenta, MAX_TRAMOS), POR_PAGINA))
    if not desplazos:
        return primera, False
    with ThreadPoolExecutor(max_workers=min(len(desplazos), 6)) as pool:
        resto = list(pool.map(lambda d: _consultar_pagina(capa, caja, d), desplazos))
    return primera + [f for p in resto for f in p], cuenta > MAX_TRAMOS


def recortar(entidades, area):
    """Las entidades [(tipo, nombre|None, geometria)] que tocan `area`, con la parte de afuera recortada."""
    preparada = prep(area)
    salida = []
    for tipo, nombre, geom in entidades:
        if geom.is_empty or not preparada.intersects(geom):
            continue
        if not preparada.contains(geom):
            geom = _limpia(geom).intersection(area)
            if geom.is_empty:
                continue
        salida.append((tipo, nombre, geom))
    return salida


def cuerpos_de_agua(area):
    """Cuerpos de agua dentro de `area` (geometria WGS84). Devuelve (entidades, truncado, incompleta) con las
    entidades [(tipo, nombre o None, geometria)] ya recortadas al limite. `truncado`: alguna capa tiene mas tramos de los
    que se traen (se elige un municipio mas pequeno); `incompleta`: alguna capa no respondio. Lanza ErrorBusqueda si
    ninguna responde."""
    caja = area.bounds

    causas = []

    def una(capa):
        try:
            return _consultar_capa(capa, caja)
        except (requests.RequestException, ValueError) as e:
            causas.append(causa_de(e))
            return None

    capas = list(CAPAS)
    with ThreadPoolExecutor(max_workers=len(capas)) as pool:
        respuestas = list(pool.map(una, capas))
    if all(r is None for r in respuestas):
        print(f"[cuerpos_agua] sin respuesta del IDEAM: {causas}", flush=True)   # al registro del servidor
        raise ErrorBusqueda(tr("No se pudo consultar la hidrografía del IDEAM ({causa}). Vuelve a intentarlo: el servidor "
                               "del IDEAM falla a ratos.", causa=", ".join(sorted(set(causas)))))
    entidades, truncado = [], False
    for capa, respuesta in zip(capas, respuestas):
        if respuesta is None:
            continue
        hallados, corto = respuesta
        truncado = truncado or corto
        for f in hallados:
            if f.get("geometry"):
                nombre = ((f.get("properties") or {}).get("nombre_geografico") or "").strip() or None
                entidades.append((CAPAS[capa], nombre, shape(f["geometry"])))
    return recortar(entidades, area), truncado, any(r is None for r in respuestas)


def resumen(entidades):
    """{tipo: (cuantos, con nombre)} para decir que hay dentro de la zona."""
    cuenta = {}
    for tipo, nombre, _ in entidades:
        total, con = cuenta.get(tipo, (0, 0))
        cuenta[tipo] = (total + 1, con + (nombre is not None))
    return cuenta
