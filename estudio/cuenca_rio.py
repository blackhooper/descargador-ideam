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
import os
import re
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
URL_HIDROGRAFIA = "https://dhime.ideam.gov.co/server/rest/services/Cartografia_Basica/Hidrografia/MapServer"
CAPA_ZONIFICACION = 0            # «Zonificación Hidrográfica 2025»; la capa 1 es la de 2013
PLAZO_S = (5, 30)
PLAZO_TOTAL_IGAC_S = 180          # tope de la consulta de cauces del IGAC: pasado esto se sigue sin afluentes
LOTE_IGAC = 200                   # cauces por consulta de geometrías

TOLERANCIA_CELDAS = 5            # el IGAC (1:100.000) y el modelo no coinciden al metro: se acepta 5 celdas (150 m)
COBERTURA_MINIMA = 0.8           # menos de esto del río dentro de su cuenca: se avisa
HUECO_MAX_CELDAS = 100           # ~3 km: lo más que se sigue el agua para saltar un hueco de la línea del IGAC
HUECOS_CORRECCION = (300, 600)   # si las reglas fallan con el hueco normal, se repite con estos (~9 y ~18 km): en llanuras
                                 # planas el agua serpentea y entre dos tramos del cauce puede recorrer más de 3 km
SALTO_ACUMULACION = 3.0          # al entregar al río receptor, la acumulación se multiplica al menos por esto
MARGEN_MIN_GRADOS = 0.06         # margen mínimo alrededor del río para que quepan sus afluentes (~7 km)
MARGEN_RELATIVO = 0.25           # y un cuarto de lo que mide el río
AMPLIACION_GRADOS = 0.1
MAX_AMPLIACIONES = 6
TOPE_ACUMULACION_RIO = 1.5       # el recorrido del agua se corta si la acumulación pasa de esto × la máxima de la línea del río
# Memoria: medido, ~97 MB por millón de celdas más ~0,6 GB de base (el Cravo Sur, 2,79 grados² = 38 millones de celdas,
# llegó a 4,3 GB). Streamlit Community Cloud da como máximo 2,7 GB por app, así que ahí el tope es 1,2 grados² (~2,1 GB).
# En un servidor con más memoria se sube con la variable de entorno ESTUDIO_MAX_GRADOS2 (3 alcanza para un río de 300 km).
MAX_GRADOS_CUADRADOS = float(os.environ.get("ESTUDIO_MAX_GRADOS2", "1.2"))
# Un río más grande se calcula con celdas más gruesas, para que quepa en la misma memoria: 60 m hasta 4 veces la ventana de
# 30 m (misma cantidad de celdas) y 90 m hasta 6 veces. Medido: Cravo Sur (5.148 km² oficiales) a 60 m coincide 0,90 y a
# 90 m solo 0,76; ríos de montaña pierden 0 a 2 puntos a 90 m.
FACTOR_VENTANA_GRUESA = 6
RESOLUCIONES_GRUESAS = ((4, 60.0), (FACTOR_VENTANA_GRUESA, 90.0))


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
    "afluentes": "Revisar afluentes del IGAC",
    "zonificacion": "Consultar la zonificación hidrográfica",
}


EXPLICACIONES = {   # clave -> (qué está pasando, por qué se hace así): corto y sin jerga, para que quien mira aprenda
    "relieve": ("Se descarga la altura del terreno",
                "Un modelo de elevación es como una foto del terreno hecha desde el espacio: cada cuadro de 30 m guarda su "
                "altura sobre el nivel del mar. Lo publica la Agencia Espacial Europea (Copernicus) en teselas de 1° y solo "
                "se lee la parte que cubre el río."),
    "preparar": ("Se calcula por dónde correría el agua",
                 "El agua siempre baja por el lado más empinado. Pero el modelo tiene hoyos falsos donde el agua quedaría "
                 "atrapada (en rosado): se rellenan. Luego, en cada cuadro se anota hacia cuál de sus 8 vecinos baja el agua "
                 "y se cuenta cuánta le llega de arriba. Donde llega mucha, hay un río (en azul)."),
    "desembocadura": ("Se busca dónde el río entrega su agua",
                      "El cauce del IGAC se pone sobre el relieve y se sigue el agua a lo largo de él. La desembocadura es "
                      "el cuadro donde el río termina, justo antes de caer a un río más grande (que no cuenta como suyo)."),
    "cuenca": ("Se junta todo lo que drena hasta ahí",
               "La cuenca es el terreno cuya agua llega a la desembocadura. Se parte de ese cuadro y se suman los vecinos "
               "que le entregan su agua, y los que se la entregan a ellos, hacia arriba hasta las crestas que dividen las "
               "aguas. Lo que se ve crecer es el recorrido real del agua."),
    "afluentes": ("Se revisan los afluentes que el relieve pudo perder",
                  "A veces el IGAC dibuja un afluente que desemboca en el río, pero el relieve manda su agua a otro lado "
                  "(pasa en llanuras muy planas). Se buscan esos afluentes y se calcula su cuenca aparte, para ofrecerla "
                  "como opción. El servicio de mapas del IDEAM a veces tarda o reinicia la conexión: se reintenta."),
    "zonificacion": ("Se compara con la división oficial del país",
                     "El IDEAM divide Colombia en áreas, zonas y subzonas hidrográficas. Así se sabe a cuál pertenece la "
                     "cuenca calculada y se revisa si coincide con lo oficial."),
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
        self._eventos: list[dict] = []
        self.inicio = time.time()
        self.aviso_actual = ""

    def evento(self, tipo: str, **datos):
        """Algo que se puede dibujar o contar en el mapa (una tesela, una imagen, un trazo, una línea del registro). La
        página los repite en orden y por eso llevan número."""
        with self._candado:
            self._eventos.append({"n": len(self._eventos), "tipo": tipo, "t": round(time.time() - self.inicio, 1), **datos})

    def registro(self, texto: str):
        self.evento("log", texto=texto)

    def eventos(self, desde: int = 0) -> list[dict]:
        with self._candado:
            return list(self._eventos[desde:])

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
        titulo, texto = EXPLICACIONES.get(clave, ("", ""))
        self.evento("fase", clave=clave, titulo=titulo, texto=texto)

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


def _n(x, dec: int = 0) -> str:
    """Cifra al estilo colombiano para el registro: 1.234,5 (punto para miles, coma para decimales)."""
    return f"{x:,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _avisar_copernicus(avance: Avance):
    """Convierte lo que cuenta `terreno.leer_copernicus` en líneas del registro y teselas en el mapa."""
    def avisar(evento, **d):
        nombre = d.get("nombre", "")
        m = re.search(r"_([NS]\d+)_00_([EW]\d+)_00_", nombre)
        corto = f"{m.group(1)} {m.group(2)}" if m else nombre
        if evento == "conectando":
            avance.registro(f"Conectando con Copernicus GLO-30 (copernicus-dem-30m.s3.amazonaws.com) y pidiendo la tesela "
                            f"{corto}…")
            avance.evento("tesela", nombre=corto, caja=d["caja"], estado="abriendo")
        elif evento == "abierta":
            avance.registro(f"Tesela {corto} abierta: es un cuadro de 1° × 1° (unos 111 × 111 km). No se baja entera.")
            avance.evento("tesela", nombre=corto, caja=d["caja"], estado="lista")
        elif evento == "faltan":
            avance.registro(f"La tesela {corto} no existe: es mar abierto.")
            avance.evento("tesela", nombre=corto, caja=d["caja"], estado="mar")
        elif evento == "leyendo":
            avance.registro(f"Leyendo solo la ventana marcada de {d['teselas']} tesela(s): alturas en metros, una por cada "
                            "cuadro de 1 segundo de arco (~30 m).")
        elif evento == "reproyectando":
            avance.registro(f"Llegaron {_n(d['filas'])} × {_n(d['columnas'])} alturas. Se pasan a una grilla en metros "
                            "(EPSG:9377, Magna-SIRGAS origen nacional) para medir áreas reales.")
    return avisar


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


def _resolucion_para(bbox) -> float:
    """30 m si la ventana cabe en la memoria con celdas de 30 m; si no, 60 o 90 m (ver `RESOLUCIONES_GRUESAS`)."""
    grados2 = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    if grados2 <= MAX_GRADOS_CUADRADOS:
        return terreno.RESOLUCION_M
    return next((m for factor, m in RESOLUCIONES_GRUESAS if grados2 <= factor * MAX_GRADOS_CUADRADOS), RESOLUCIONES_GRUESAS[-1][1])


def _comprobar_tamano(bbox):
    grados2 = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    if grados2 > MAX_GRADOS_CUADRADOS * FACTOR_VENTANA_GRUESA:
        raise ErrorTerreno(
            f"La cuenca de este río es demasiado grande para calcularla aquí (la ventana pasaría de "
            f"{MAX_GRADOS_CUADRADOS * FACTOR_VENTANA_GRUESA * 12_300:,.0f} km²).".replace(",", ".") +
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
        tolerancia_celdas = max(1, round(tolerancia_celdas * terreno.RESOLUCION_M / abs(flujo.transform.a)))   # en metros
        mascara = ndimage.binary_dilation(mascara, structure=np.ones((3, 3), bool), iterations=tolerancia_celdas)
    return mascara


def _siguiente_del_rio(c: int, destino: np.ndarray, plano: np.ndarray, acc: np.ndarray, salto: float,
                       hueco_max: int = HUECO_MAX_CELDAS, tope: float = float("inf")) -> int:
    """Celda del río a la que drena la celda `c`, o -1 si ahí termina el río (su desembocadura).

    Si el agua pasa a una celda con `salto` veces más acumulación, ya es del río receptor: -1. Si sale de las celdas del
    río, se sigue su camino hasta HUECO_MAX_CELDAS: la línea del IGAC (1:100.000) tiene huecos de más de un kilómetro,
    y si el agua vuelve a las celdas del río, el hueco no es el final del río. Si no vuelve, o antes pasa al receptor, sí
    lo es."""
    actual = c
    for paso in range(hueco_max + 1):
        d = destino[actual]
        if d < 0 or acc[d] >= salto * acc[actual] or acc[d] > tope:
            return -1
        if plano[d]:
            return int(d)
        actual = d
    return -1


def ubicar_desembocadura(flujo: terreno.Flujo, geom_wgs84, salto: float = SALTO_ACUMULACION,
                         hueco_max: int = HUECO_MAX_CELDAS) -> tuple[terreno.PuntoCierre, float]:
    """Celda donde el río entrega su agua, y qué fracción de su cauce drena hasta ahí.

    Se parte de las celdas que cubre el río del IGAC. En cada una se sigue el agua (D8) mientras siga dentro del río y
    se cuenta cuántas celdas del río llegan a cada celda. La desembocadura es la celda donde termina el recorrido y se
    juntan más celdas del río. Así no depende de cuál extremo de la línea es el de aguas abajo: lo dice el relieve.

    Cuidado con el río receptor: cerca de la confluencia el margen de tolerancia toca el cauce del río grande, y ese
    cauce tiene muchísima más acumulación. Si el agua pasa de una celda a otra cuya acumulación es `salto` veces
    mayor, esa celda ya es del receptor: el recorrido termina antes, en el último tramo propio del río. Un
    afluente de igual tamaño (que solo duplica la acumulación) no corta el recorrido.

    Hay un segundo corte, para cuando la ventana recorta al receptor y este solo parece 2 o 3 veces mayor: el río no puede
    llevar en su desembocadura mucho más agua que la que ya lleva su propia línea. Si la acumulación pasa de
    `TOPE_ACUMULACION_RIO` veces la máxima de las celdas de la línea (sin margen de tolerancia), esa celda es del receptor."""
    mascara = mascara_del_rio(flujo, geom_wgs84)
    if mascara.sum() < 4:
        raise ErrorTerreno("El río no cae dentro del modelo de elevación.")
    hueco_max = max(1, round(hueco_max * terreno.RESOLUCION_M / abs(flujo.transform.a)))      # en metros, no en celdas
    acc = np.asarray(flujo.acc, dtype="float64").ravel()
    destino = terreno._destinos(flujo, np.ones(flujo.forma, dtype=bool))
    plano = mascara.ravel()
    celdas = np.flatnonzero(plano)
    linea = mascara_del_rio(flujo, geom_wgs84, 0).ravel()
    tope = TOPE_ACUMULACION_RIO * float(acc[linea].max()) if TOPE_ACUMULACION_RIO and linea.any() else float("inf")
    orden = celdas[np.argsort(acc[celdas], kind="stable")]       # de aguas arriba a aguas abajo (la acumulación crece)
    masa = np.zeros(plano.size)
    masa[celdas] = 1.0
    salidas = []
    for c in orden:
        d = _siguiente_del_rio(c, destino, plano, acc, salto, hueco_max, tope)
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
def _cobertura(flujo, geom_wgs84, cuenca) -> float:
    rio = mascara_del_rio(flujo, geom_wgs84, 1)
    return float((rio & cuenca.mascara).sum() / max(1, rio.sum()))


def _cierre_corregido(flujo, geom_wgs84, dem, bbox, ampliaciones, avance, rej=None):
    """Ubica la desembocadura, delimita y revisa con las reglas «Desembocadura» y «Río completo». Si fallan, repite con
    huecos más largos (`HUECOS_CORRECCION`) y se queda con el intento que no falle o, si ninguno, con el que menos falla
    (y más cauce cubre). Devuelve (punto, cuenca, cobertura, hueco usado)."""
    from estudio import reglas_cuenca
    mejor = None
    for hueco in (HUECO_MAX_CELDAS,) + HUECOS_CORRECCION:
        avance.paso("desembocadura", "Sigue el agua sobre el río del IGAC y busca la celda donde lo entrega al río receptor."
                    + ("" if hueco == HUECO_MAX_CELDAS else f" Las revisiones fallaron: se repite siguiendo el agua hasta "
                                                              f"{hueco * 30 / 1000:.0f} km entre tramos."))
        punto, fraccion = ubicar_desembocadura(flujo, geom_wgs84, hueco_max=hueco)
        avance.dato("desembocadura", _a_wgs84(punto.x, punto.y))
        avance.registro(f"Desembocadura probable: lon {_a_wgs84(punto.x, punto.y)[0]:.4f}, lat "
                        f"{_a_wgs84(punto.x, punto.y)[1]:.4f}; ahí llega el agua de {_n(punto.area_aportante_km2, 1)} km².")
        avance.paso("cuenca", "Junta todas las celdas que drenan hasta la desembocadura.")
        cuenca = terreno.delinear(flujo, punto)
        cobertura = _cobertura(flujo, geom_wgs84, cuenca)
        prueba = CuencaDeRio(cuenca, _a_wgs84(punto.x, punto.y), bbox, dem, flujo, cobertura, ampliaciones, [])
        fallas = sum(r.estado == reglas_cuenca.FALLA for r in (
            reglas_cuenca.revisar_desembocadura(prueba, geom_wgs84), reglas_cuenca.revisar_cobertura(prueba)))
        avance.registro(f"Revisiones de la cuenca ({_n(cuenca.area_km2, 1)} km²): "
                        + ("todas pasan." if fallas == 0 else f"{fallas} no pasan."))
        if mejor is None or (fallas, -cobertura) < (mejor[0], -mejor[3]):
            mejor = (fallas, punto, cuenca, cobertura, hueco)
        if fallas == 0:
            break
    _, punto, cuenca, cobertura, hueco = mejor
    poligono = gpd.GeoSeries([cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0]
    avance.dato("poligono", poligono)
    lon, lat = _a_wgs84(punto.x, punto.y)
    avance.evento("desembocadura", lon=lon, lat=lat)
    if rej is not None:
        try:
            from estudio import proceso_visual
            crecer = proceso_visual.imagen_cuenca(flujo, cuenca, rej)
            avance.registro(f"La cuenca suma {_n(cuenca.celdas)} cuadros de 30 m: {_n(cuenca.area_km2, 2)} km². El agua "
                            f"más lejana recorre {_n(crecer['recorrido_max_km'])} km hasta la desembocadura.")
            avance.evento("cuenca", **crecer, poligono=poligono.__geo_interface__)
        except Exception:       # dibujar es un extra: nunca debe tumbar el cálculo
            pass
    return punto, cuenca, cobertura, hueco


def _avisar_etapas(avance: Avance):
    textos = {"relleno": "Relleno de hundimientos y planicies (Priority-Flood con pendiente mínima)",
              "direccion": "Dirección del agua en cada cuadro (D8, hacia el vecino más bajo)",
              "acumulacion": "Acumulación: cuántos cuadros desembocan en cada uno"}

    def avisar(etapa, segundos):
        avance.registro(f"{textos[etapa]}: {_n(segundos, 1)} s.")
    return avisar


def _mostrar_relieve(avance: Avance, dem: terreno.DemPreparado):
    """El relieve recién leído sobre el mapa. Devuelve la rejilla de longitud y latitud para las imágenes que siguen
    (None si no se pudo dibujar: el cálculo sigue igual)."""
    try:
        from estudio import proceso_visual
        with rasterio.open(dem.ruta) as src:
            z, transform = src.read(1), src.transform
        rej = proceso_visual.Rejilla(transform, z.shape, dem.bbox_wgs84)
        imagen = proceso_visual.imagen_relieve(z, rej)
        if imagen:
            avance.registro(f"Alturas de {_n(dem.elev_min)} a {_n(dem.elev_max)} m sobre el nivel del mar; "
                            f"{_n(dem.porcentaje_sin_dato, 1)} % de la ventana sin dato.")
            avance.evento("imagen", id="relieve", **imagen)
        return rej
    except Exception:           # dibujar es un extra: nunca debe tumbar el cálculo
        return None


def _mostrar_flujo(avance: Avance, flujo: terreno.Flujo, rej, ventana_km2: float):
    """Lo que hizo la preparación del relieve: hundimientos corregidos y cauces por donde corre el agua."""
    if rej is None:
        return
    try:
        from estudio import proceso_visual
        relleno = proceso_visual.imagen_relleno(flujo, rej)
        if relleno:
            avance.registro(f"Preparación lista. {_n(relleno['hundimientos'])} cuadros eran hundimientos de más de 0,5 m "
                            f"(rosado; el más hondo, {_n(relleno['profundidad_max_m'])} m): hoyos falsos del modelo donde el "
                            f"agua quedaría atrapada. Otros {_n(relleno['planas'])} cuadros de planicie recibieron una "
                            "pendiente mínima (azul claro) para que el agua no se quede quieta.")
            avance.evento("imagen", id="relleno", **relleno)
        avance.registro("Cada cuadro apunta ahora hacia el vecino por el que baja el agua (un color por dirección).")
        avance.evento("imagen", id="direccion", **proceso_visual.imagen_direccion(flujo, rej))
        acumulada = proceso_visual.imagen_acumulacion(flujo, rej)
        avance.registro(f"Sumando de arriba hacia abajo cuánta agua llega a cada cuadro: en el punto más bajo llegan "
                        f"{_n(acumulada['max_km2'])} km².")
        avance.evento("imagen", id="acumulacion", **acumulada)
        agua = proceso_visual.red_agua(flujo, ventana_km2)
        avance.registro(f"El agua se junta en {_n(len(agua['tramos']))} tramos de cauce (cuadros que reciben el agua de al "
                        f"menos {_n(agua['umbral_km2'], 1)} km²).")
        avance.evento("agua", **agua)
    except Exception:
        pass


def calcular(geom_wgs84, leer_dem=terreno.leer_copernicus, carpeta: Path | None = None,
             avance: Avance | None = None, resolucion_m: float | None = None) -> CuencaDeRio:
    """Cuenca propia de un río. Lee el modelo de elevación de una ventana alrededor del río y, si la cuenca sale
    cortada por el borde, amplía la ventana hacia ese lado y repite (hasta MAX_AMPLIACIONES veces o hasta que la
    ventana ya no quepa)."""
    carpeta = Path(carpeta or tempfile.mkdtemp(prefix="cuenca_rio_"))
    avance = avance or Avance()
    bbox = ventana_inicial(geom_wgs84)
    avisos = []
    for ampliaciones in range(MAX_AMPLIACIONES + 1):
        ancho, alto = _km(bbox)
        res = resolucion_m or _resolucion_para(bbox)
        avance.dato("ventana", bbox)
        avance.paso("relieve", f"Copernicus GLO-30 (ESA), {'30 m' if res == terreno.RESOLUCION_M else f'30 m promediado a {res:.0f} m porque la cuenca es muy grande'}, desde copernicus-dem-30m.s3.amazonaws.com. Solo se lee la "
                               f"ventana del mapa: {ancho:.0f} × {alto:.0f} km."
                    + (f" Ampliada {ampliaciones} {'vez' if ampliaciones == 1 else 'veces'} porque la cuenca tocaba el "
                       "borde." if ampliaciones else ""))
        avance.evento("ventana", bbox=list(bbox), ancho_km=round(ancho), alto_km=round(alto), ampliaciones=ampliaciones)
        if leer_dem is terreno.leer_copernicus:
            dem = leer_dem(bbox, carpeta / f"dem_{ampliaciones}.tif", avisar=_avisar_copernicus(avance), resolucion=res)
        else:
            dem = leer_dem(bbox, carpeta / f"dem_{ampliaciones}.tif")
        rej = _mostrar_relieve(avance, dem)
        avance.paso("preparar", "Rellena depresiones y planicies y calcula hacia dónde corre el agua en cada celda (D8) y "
                                "cuánta llega. La primera vez de la sesión tarda más porque compila el cálculo.")
        from estudio import calentar
        if calentar.estado()["fase"] == "calentando":
            avance.registro("El cálculo se está compilando: pasa una sola vez cada vez que se inicia la app y tarda cerca "
                            "de un minuto. Las siguientes cuencas ya no esperan.")
        flujo = terreno.acondicionar(dem.ruta, robusto=True, avisar=_avisar_etapas(avance))
        _mostrar_flujo(avance, flujo, rej, ancho * alto)
        punto, cuenca, cobertura, hueco = _cierre_corregido(flujo, geom_wgs84, dem, bbox, ampliaciones, avance, rej)
        if hueco != HUECO_MAX_CELDAS:
            avisos.append(f"Las revisiones del primer intento fallaron (el agua serpentea entre tramos del río del IGAC) y "
                          f"se recalculó siguiendo el agua hasta {hueco * 30 / 1000:.0f} km entre tramos.")
        avance.dato("poligono", gpd.GeoSeries([cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0])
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
    if res != terreno.RESOLUCION_M:
        avisos.append(f"La cuenca es muy grande para la memoria: se calculó con celdas de {res:.0f} m en vez de 30 m. En ríos "
                      "medidos el área cambió pocos puntos, pero los límites son menos finos.")
    lon, lat = _a_wgs84(punto.x, punto.y)
    if cobertura < COBERTURA_MINIMA:
        avisos.append(f"Solo el {cobertura:.0%} del río dibujado por el IGAC cae dentro de la cuenca calculada: el río del "
                      "mapa y el del relieve se parecen poco. Revisa el mapa antes de usar la cuenca.")
    return CuencaDeRio(cuenca, (lon, lat), bbox, dem, flujo, cobertura, ampliaciones, avisos)


def cuenca_completa(geom_wgs84, avance: Avance | None = None, fin_wgs84: tuple | None = None,
                    trazo_incompleto: bool = False, otros_tramos=None, **kw) -> dict:
    """Cuenca propia del río y su zonificación oficial, como datos simples (cabe en una caché o en un trabajo). Si el
    servicio de zonificación falla, `zonas` queda en None y la cuenca se muestra igual."""
    avance = avance or Avance()
    r = calcular(geom_wgs84, avance=avance, **kw)
    poligono_base = r.poligono_wgs84()
    avance.paso("afluentes", "Busca en los cauces del IGAC (dhime.ideam.gov.co, Hidrografía) afluentes que desembocan en el "
                             "río pero que el relieve no entregó a su cuenca.")
    from estudio import reglas_cuenca
    avance.registro("Pidiendo al servicio de mapas del IDEAM (dhime.ideam.gov.co, Hidrografía 1:100.000 del IGAC) los cauces "
                    "que pasan junto al río…")
    informe_igac = {}
    lineas = lineas_igac(geom_wgs84, avisar=_avisar_igac(avance), informe=informe_igac)
    if lineas is None and informe_igac.get("motivo"):
        avance.registro("Los cauces del IGAC llegaron incompletos (" + informe_igac["motivo"] + "): no se usan.")
    afluentes = reglas_cuenca.afluentes_perdidos(r, geom_wgs84, lineas) if lineas is not None else None
    cabecera = reglas_cuenca.cabecera_perdida(r, geom_wgs84)
    if cabecera is not None:
        afluentes = (afluentes or []) + [cabecera]
    _mostrar_afluentes(avance, lineas, afluentes)
    poligono, area = poligono_base, r.cuenca.area_km2
    for a in afluentes or []:
        if a.clara and a is not cabecera:
            poligono = poligono.union(gpd.GeoSeries([a.cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0])
            area += a.area_km2
    sin_cabecera, area_sin_cabecera = poligono, area       # la opción A antes de sumar la cabecera (para medir)
    if cabecera is not None and cabecera.clara:
        poligono = poligono.union(gpd.GeoSeries([cabecera.cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0])
        area += cabecera.area_km2
    plano = _tramo_plano(r, geom_wgs84)
    quemado = _cuenca_quemada(r, geom_wgs84, avance, fin_wgs84)
    opciones = _opciones(poligono_base, r.cuenca.area_km2, poligono, area, afluentes, plano, quemado)
    avance.paso("zonificacion", "Pregunta al servicio de mapas del IDEAM (dhime.ideam.gov.co, Zonificación Hidrográfica "
                                "2025) qué área, zona y subzona toca la cuenca.")
    avance.registro("Preguntando al servicio de mapas del IDEAM qué subzonas hidrográficas toca la cuenca…")
    try:
        zonas = [vars(u) for u in zonificacion(poligono, avisar=lambda u, g: avance.evento(
            "zona", nombre=u.subzona, codigo=u.cod_szh, fraccion=round(u.fraccion_cuenca, 3),
            poligono=g.__geo_interface__))]
        if zonas:
            avance.registro("La cuenca toca " + ", ".join(f"{z['subzona']} ({z['fraccion_cuenca']:.0%})" for z in zonas[:4])
                            + ".")
    except ErrorTerreno:
        zonas = None
        avance.registro("El servicio de zonificación no respondió: se muestra la cuenca sin ella.")
    revisiones = reglas_cuenca.revisar(r, geom_wgs84, [UnidadOficial(**z) for z in zonas] if zonas else None)
    revisiones.append(reglas_cuenca.revision_afluentes(afluentes, informe_igac.get("motivo")))
    if plano:
        revisiones.append(reglas_cuenca.Revision(
            "Tramo plano", reglas_cuenca.AVISA, f"El río dibujado sigue {_coma(plano['tramo_km'])} km más allá del cierre por "
            f"una llanura casi plana; se estimó que ~{plano['area_km2']:.0f} km² de llanura drenan a ese tramo "
            "(opción aparte, estimada)."))
    if quemado:
        revisiones.append(reglas_cuenca.Revision(
            "Final marcado" if quemado.get("marcado") else "Cauce hasta el receptor", reglas_cuenca.AVISA,
            f"Con el final que usted marcó, hundiendo el cauce dibujado hasta ahí, la cuenca da {quemado['area_km2']:.0f} km² "
            "(opción aparte, estimada)." if quemado.get("marcado") else
            f"El cierre quedaba lejos del final del río dibujado. Con el cauce "
            f"dibujado hundido en el relieve hasta {quemado['receptor'] or 'su final'} el cierre llega a su desembocadura "
            f"y la cuenca da {quemado['area_km2']:.0f} km² (opción aparte, estimada)."))
    partido = reglas_cuenca.revisar_rio_partido(geom_wgs84, otros_tramos)
    if partido:
        revisiones.append(partido)
    if trazo_incompleto:
        revisiones.append(reglas_cuenca.Revision(
            "Trazo del río", reglas_cuenca.AVISA,
            "La búsqueda del río no llegó completa (el servicio del IDEAM no respondió en alguna capa): el trazo puede estar "
            "cortado y la cuenca ser la de un trozo. Vuelva a buscar el río y a calcular su cuenca."))
    avance.terminar()
    return {"revisiones": [vars(x) for x in revisiones], "nivel": reglas_cuenca.nivel(revisiones),
            "poligono": poligono.wkt, "area_km2": area, "poligono_base": poligono_base.wkt,
            "area_base_km2": r.cuenca.area_km2, "opciones": opciones,
            "cabecera": None if cabecera is None else {"clara": cabecera.clara, "area_km2": cabecera.area_km2,
                                                       "motivo": cabecera.motivo, "sin_cabecera": sin_cabecera.wkt,
                                                       "area_sin_cabecera_km2": area_sin_cabecera},
            "afluentes": None if afluentes is None else [
                {"nombre": a.nombre, "longitud_km": a.longitud_km, "area_km2": a.area_km2, "clara": a.clara,
                 "motivo": a.motivo, "desnivel_m": a.desnivel_m, "poligono": None if a.cuenca is None else gpd.GeoSeries(
                     [a.cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0].wkt} for a in afluentes], "elev_min": r.cuenca.elev_min,
            "elev_max": r.cuenca.elev_max, "desembocadura": r.desembocadura_wgs84, "cobertura": r.cobertura_cauce,
            "avisos": r.avisos, "zonas": zonas, "extremos": _extremos(r, geom_wgs84)}


def _extremos(r, geom_wgs84):
    """Dónde empieza y dónde acaba el río dibujado, propuestos desde el trazo y el relieve (`cauce_quemado.extremos_del_trazo`),
    para que la persona los corrija. None si no se pueden calcular."""
    try:
        from estudio import cauce_quemado
        return cauce_quemado.extremos_del_trazo(r, geom_wgs84)
    except Exception:
        return None


def _avisar_igac(avance: Avance):
    def avisar(evento, **d):
        if evento == "reintento":
            avance.registro(f"El servicio de mapas del IDEAM no respondió ({d['error']}, capa {d['capa']}, intento "
                            f"{d['intento']} de {d['de']}). Espero {d['espera']} s y vuelvo a pedir.")
        elif evento == "listas":
            avance.registro(f"Llegaron {d['n']} cauces del IGAC junto al río.")
        elif evento == "fallo":
            avance.registro("El servicio no respondió tras los reintentos: se sigue sin revisar los afluentes del IGAC.")
    return avisar


def _mostrar_afluentes(avance: Avance, lineas, afluentes):
    """Los cauces del IGAC junto al río y la cuenca de cada afluente que el relieve había perdido."""
    try:
        if lineas:
            trazos = []
            for _, g in lineas:
                for l in getattr(g, "geoms", [g]):
                    if l.geom_type == "LineString" and len(l.coords) >= 2:
                        trazos.append([[round(y, 5), round(x, 5)] for x, y in l.coords])
            avance.evento("lineas", trazos=trazos[:400])
        if afluentes is None:
            return
        if not afluentes:
            avance.registro("Ningún afluente del IGAC desemboca en el río y queda fuera de la cuenca.")
        for a in afluentes:
            poligono = None
            if a.cuenca is not None:
                poligono = gpd.GeoSeries([a.cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0]
            avance.registro(f"Afluente {a.nombre}: {'se suma' if a.clara else 'no se suma'} ({a.motivo}).")
            avance.evento("afluente", nombre=a.nombre, clara=bool(a.clara), area_km2=round(a.area_km2, 2),
                          poligono=None if poligono is None else poligono.__geo_interface__)
    except Exception:
        pass


def _coma(x, n=1):
    return f"{x:.{n}f}".replace(".", ",")


def _tramo_plano(r, geom_wgs84):
    """Estimado del tramo plano que el relieve no sigue (`reglas_cuenca.estimar_tramo_plano`), con su polígono en WGS84.
    None si no aplica o si no se pudieron consultar los cauces vecinos."""
    from estudio import reglas_cuenca
    if not reglas_cuenca.es_plano(r, geom_wgs84):
        return None
    tramo = reglas_cuenca.tramo_sin_seguir(r, geom_wgs84)
    if tramo is None:
        return None
    vecinos = lineas_igac(gpd.GeoSeries([tramo], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0], margen_grados=0.04)
    est = reglas_cuenca.estimar_tramo_plano(r, geom_wgs84, vecinos)
    if est is None:
        return None
    est["poligono"] = gpd.GeoSeries([est["poligono"]], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0]
    est["con_vecinos"] = vecinos is not None
    return est


def _cuenca_quemada(r, geom_wgs84, avance=None, fin_wgs84=None):
    """Cuenca con el cauce dibujado hundido en el relieve hasta el río receptor (`estudio.cauce_quemado`), solo si la regla
    «Desembocadura» falla con la cuenca normal (o avisa y el río no queda completo) y el resultado la mejora (cierre en el
    tramo bajo del río y no menos del río dentro de la cuenca). Devuelve {poligono (WGS84), area_km2, receptor, desembocadura} o None. Cualquier fallo → None."""
    from estudio import cauce_quemado, reglas_cuenca
    try:
        marcado = fin_wgs84 is not None            # la persona marcó dónde acaba el río: se prueba siempre
        antes = reglas_cuenca.revisar_desembocadura(r, geom_wgs84).estado
        falla = antes == reglas_cuenca.FALLA
        # también cuando solo avisa (cierre a 0,5-2 km del final del río) y el río no queda completo dentro de la cuenca
        dudosa = antes == reglas_cuenca.AVISA and reglas_cuenca.revisar_cobertura(r).estado != reglas_cuenca.PASA
        if not (marcado or falla or dudosa):
            return None
        if avance:
            avance.registro("El cierre quedó lejos del final del río dibujado: pruebo con el cauce dibujado hundido en el "
                            "relieve hasta el río que lo recibe.")
        lineas = lineas_igac(geom_wgs84, margen_grados=0.02)
        if lineas is None:
            return None
        q = cauce_quemado.delinear_quemado(r, geom_wgs84, lineas, fin_wgs84=fin_wgs84)
        if q is None:
            return None
        cu = q["cuenca"]
        pr = CuencaDeRio(cu, _a_wgs84(q["punto"].x, q["punto"].y), r.bbox, r.dem, q["flujo"], q["cobertura"], 0, [])
        nuevo = reglas_cuenca.revisar_desembocadura(pr, geom_wgs84)
        mejora = nuevo.estado != reglas_cuenca.FALLA if falla else nuevo.estado == reglas_cuenca.PASA
        if marcado:
            mejora = True                          # la persona pidió ver este resultado: se muestra aunque no mejore las reglas
        if not mejora or (q["cobertura"] < r.cobertura_cauce and not marcado) or cu.cortada:
            return None
        return {"poligono": pr.poligono_wgs84(), "area_km2": cu.area_km2, "receptor": q["receptor"],
                "desembocadura": pr.desembocadura_wgs84, "cobertura": q["cobertura"], "marcado": marcado}
    except Exception as e:        # es un estimado extra: nunca debe tumbar la cuenca normal
        if avance:
            avance.registro(f"No se pudo probar el cauce hundido ({type(e).__name__}); se sigue con la cuenca normal.")
        return None


def _opciones(poligono_base, area_base, poligono, area, afluentes, plano=None, quemado=None) -> list[dict]:
    """Opciones para elegir (A siempre es la más probable): A la cuenca con lo que tiene evidencia clara; B solo el río
    (sin los afluentes sumados), si se sumó alguno; C además con los afluentes dudosos que se pudieron delimitar."""
    sumados = [a for a in afluentes or [] if a.clara]
    dudosos = [a for a in afluentes or [] if not a.clara and a.cuenca is not None]
    nombres = lambda lista: ", ".join(a.nombre for a in lista)
    opciones = [{"clave": "A", "titulo": "Más probable", "poligono": poligono.wkt, "area_km2": area,
                 "detalle": ("Cuenca del río hasta su desembocadura" + (f" más {nombres(sumados)}" if sumados else ""))}]
    if sumados:
        opciones.append({"clave": "B", "titulo": "Solo el río", "poligono": poligono_base.wkt, "area_km2": area_base,
                         "detalle": f"Sin sumar {nombres(sumados)}: lo que el relieve entrega al río"})
    if dudosos:
        p, a_ = poligono, area
        for a in dudosos:
            p = p.union(gpd.GeoSeries([a.cuenca.poligono], crs=CRS_TRABAJO).to_crs(CRS_GEOGRAFICO).iloc[0])
            a_ += a.area_km2
        opciones.append({"clave": "C", "titulo": "Con afluentes dudosos", "poligono": p.wkt, "area_km2": a_,
                         "detalle": f"Suma también {nombres(dudosos)}, que no tienen evidencia suficiente"})
    if plano:
        opciones.append({"clave": "P", "titulo": "Con el tramo plano (estimado)",
                         "poligono": poligono.union(plano["poligono"]).wkt, "area_km2": area + plano["area_km2"],
                         "detalle": f"Suma ~{plano['area_km2']:.0f} km² de llanura que drena al tramo de {_coma(plano['tramo_km'])} km "
                                    "que el relieve no sigue. Es un estimado en zona plana, no una delimitación"})
    if quemado:
        opciones.append({"clave": "Q", "titulo": ("Con el final que usted marcó" if quemado.get("marcado")
                                                  else "Con el cauce hasta el receptor (estimado)"),
                         "poligono": quemado["poligono"].wkt, "area_km2": quemado["area_km2"],
                         "detalle": "Hunde el cauce dibujado en el relieve hasta " + (quemado["receptor"] or "su final")
                                    + " para que el cierre llegue a la desembocadura. Es un estimado: el dibujo es 1:100.000"})
    for k, o in enumerate(opciones):                 # letras seguidas: A, B, C…
        o["clave"] = "ABCDEFG"[k]
    return opciones


def lineas_igac(geom_wgs84, margen_grados: float = 0.003, post=requests.post, reintentos: int = 4, avisar=None,
                plazo_total_s: float = PLAZO_TOTAL_IGAC_S, informe: dict | None = None):
    """Cauces del IGAC (hidrografía 1:100.000) que pasan junto al río (a ~300 m), como [(nombre, línea WGS84)]: los
    afluentes que le desembocan y el propio río. Solo se pide ese corredor, no toda la cuenca. None si el servicio no
    responde (a veces reinicia la conexión: se reintenta con espera) o si pasa `plazo_total_s`.

    Primero se piden solo los identificadores de los cauces que tocan el corredor y luego sus geometrías por
    identificador, de a `LOTE_IGAC`. Paginar el filtro espacial no sirve con un corredor largo: el servicio devolvía ~12
    cauces por consulta, sin llegar a un final, y un río de 295 km tardó más de 40 minutos.

    Comprobación de que llegó completo (el servicio puede responder bien pero recortado, sin error): el servicio avisa con
    `exceededTransferLimit` cuando corta la respuesta, y de cada lote deben volver tantos cauces como identificadores se
    pidieron. Si no cuadra, se repite el lote por mitades y, si aun así faltan, el resultado es None (como si no hubiera
    respondido), nunca una lista recortada que parezca completa. `informe`, si se pasa, queda con `esperados`,
    `recibidos` y `motivo` (None si todo cuadró) para mostrarlo."""
    import time
    from shapely.geometry import shape
    inicio = time.time()
    corredor = _esri(geom_wgs84.simplify(0.0005).buffer(margen_grados).simplify(0.0005))

    def pedir(capa, datos_):
        for intento in range(reintentos):
            if time.time() - inicio > plazo_total_s:
                return None
            try:
                r = post(f"{URL_HIDROGRAFIA}/{capa}/query", data=datos_, timeout=PLAZO_S)
                r.raise_for_status()
                datos = r.json()
                if "error" in datos:
                    raise ValueError(datos["error"])
                return datos
            except (requests.RequestException, ValueError) as e:
                if avisar:
                    avisar("reintento", capa=capa, intento=intento + 1, de=reintentos, espera=2 * (intento + 1),
                           error=type(e).__name__)
                time.sleep(2 * (intento + 1))
        return None

    def cortada(datos):
        return bool(datos.get("exceededTransferLimit") or (datos.get("properties") or {}).get("exceededTransferLimit"))

    def lote(capa, ids_):
        """Cauces de esos identificadores, o None si no llegaron todos (se parte el lote una vez antes de rendirse)."""
        datos = pedir(capa, {"objectIds": ",".join(map(str, ids_)), "outFields": "nombre_geografico",
                             "returnGeometry": "true", "outSR": 4326, "f": "geojson", "maxAllowableOffset": 0.0003})
        if datos is None:
            return None
        feats = datos.get("features") or []
        if len(feats) == len(ids_) and not cortada(datos):
            return feats
        if len(ids_) == 1:
            descuadre.append(ids_[0])        # el servicio contestó bien pero sin ese cauce
            return None
        mitad = len(ids_) // 2
        a, b = lote(capa, ids_[:mitad]), lote(capa, ids_[mitad:])
        return None if a is None or b is None else a + b

    def una_capa(capa):
        ids = pedir(capa, {"where": "1=1", "geometry": corredor, "geometryType": "esriGeometryPolygon", "inSR": 4326,
                           "spatialRel": "esriSpatialRelIntersects", "returnIdsOnly": "true", "f": "json"})
        if ids is None:
            return None
        if cortada(ids):
            fallos.append(f"capa {capa}: el servicio avisó que cortó la lista de cauces")
            return None
        ids = sorted(set(ids.get("objectIds") or []))
        esperados[0] += len(ids)
        salida = []
        for k in range(0, len(ids), LOTE_IGAC):
            feats = lote(capa, ids[k:k + LOTE_IGAC])
            if feats is None:
                fallos.append(f"capa {capa}: el servicio respondió sin algunos cauces pedidos" if descuadre
                              else f"capa {capa}: el servicio no respondió a tiempo")
                return None
            recibidos[0] += len(feats)
            salida += [((f.get("properties") or {}).get("nombre_geografico"), shape(f["geometry"]))
                       for f in feats if f.get("geometry")]
        return salida

    fallos, esperados, recibidos, descuadre = [], [0], [0], []

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        capas = list(pool.map(una_capa, (0, 1)))
    if avisar:
        avisar("listas" if all(c is not None for c in capas) else "fallo", n=sum(len(c) for c in capas if c))
    if informe is not None:
        informe.update(esperados=esperados[0], recibidos=recibidos[0], motivo="; ".join(fallos) or None)
    return None if any(c is None for c in capas) else capas[0] + capas[1]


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


def zonificacion(poligono_wgs84, capa: int = CAPA_ZONIFICACION, post=requests.post, avisar=None) -> list[UnidadOficial]:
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
        if avisar:
            avisar(unidades[-1], shape(f["geometry"]))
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
