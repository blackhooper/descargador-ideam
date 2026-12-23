"""IDEAM de mentira para probar la interfaz sin red: variables, parametros, series, descargas y relieve inventados
(siempre los mismos: salen de una semilla), con el catalogo real de estaciones del repositorio.

`instalar()` cambia las funciones de `modules` que salen a internet. Lo usa `app_simulada.py`.
Variables de entorno: `SIMULADO_ESPERA` (segundos por bloque descargado, 0.3) y `SIMULADO_API` (segundos por
consulta, 0.2).
"""
import datetime
import io
import json
import os
import random
import time

import openpyxl
from PIL import Image

from modules import buscador_lugares, buscador_rios, cuerpos_agua, dhime_enriquecimiento, ideam_downloader, terreno

ESPERA_BLOQUE = float(os.environ.get("SIMULADO_ESPERA", "0.3"))
ESPERA_API = float(os.environ.get("SIMULADO_API", "0.2"))

DEPARTAMENTOS = {5: "Antioquia", 11: "Bogota D.C.", 15: "Boyaca", 25: "Cundinamarca"}
VARIABLES = [{"IdVariable": "PRECIPITACION", "Nombre": "Precipitación"},
             {"IdVariable": "TEMPERATURA", "Nombre": "Temperatura"},
             {"IdVariable": "CAUDAL", "Nombre": "Caudal"}]
PARAMETROS = {
    "PRECIPITACION": [("PTPM_CON", "Día pluviométrico (convencional)", "mm", "Diario"),
                      ("PTPM_TT_M", "Precipitación total mensual", "mm", "Mensual"),
                      ("PT_10_TT_D", "Precipitación acumulada 10 minutos", "mm", "Cada 10 Minutos")],
    "TEMPERATURA": [("TMX_CON", "Temperatura máxima diaria", "°C", "Diario")],
    "CAUDAL": [("Q_MEDIA_D", "Caudal medio diario", "m3/s", "Diario")],
}
LIMITES = {"Diario": 30, "Mensual": 50, "Anual": 50, "Horario": 10, "Cada 10 Minutos": 0.083}
CALCULOS = [
    {"idparametro": "PRECIPITACION", "etiqueta": "PTPM_CON", "descripcion": "Día pluviométrico", "calculo": "SUM",
     "frecuencia": "Decadal"},
    {"idparametro": "PRECIPITACION", "etiqueta": "PTPM_TT_M", "descripcion": "Precipitación total mensual",
     "calculo": "NA", "frecuencia": "Multianual"},
]

_catalogo = None


def _estaciones():
    global _catalogo
    if _catalogo is None:
        with open("data/ideam_catalogo_completo.geojson", encoding="utf-8") as f:
            _catalogo = [e["properties"] for e in json.load(f)["features"]]
    return _catalogo


def _series(etiqueta):
    """Estaciones con esa serie: algo mas de la mitad del catalogo, cada una con sus años de registro."""
    azar, filas = random.Random(etiqueta), []
    for p in _estaciones():
        if azar.random() < .45:
            continue
        inicio = azar.randint(1950, 2012)
        fin = min(2026, inicio + azar.randint(3, 60))
        filas.append({"IdEstacion": p["idestacion"], "Nombre": p["nombre"], "InicioData": f"{inicio}-01-01T00:00:00",
                      "FinData": f"{fin}-06-30T00:00:00", "Periodo": 86400, "IdDepartamento": p["iddepartamento"],
                      "Departamento": DEPARTAMENTOS.get(p["iddepartamento"], f"Departamento {p['iddepartamento']}"),
                      "IdMunicipio": p["idmunicipio"], "Municipio": f"Municipio {p['idmunicipio']}"})
    return filas


def _historia_simulada(ruta):
    """Historia de estacion: las respuestas reales de Acapulco (21206280), guardadas en tests/datos."""
    nombre = ("historico" if "HistoricoEstacion" in ruta else "informacion" if "InformacionEstacion" in ruta
              else "observadores" if "Observadores" in ruta else "visitas")
    with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "datos", "historia_estacion",
                           f"{nombre}_21206280.json"), encoding="utf-8") as f:
        return json.load(f)


def consultar_api(ruta, params=None, token=None):
    time.sleep(ESPERA_API)
    if any(k in ruta for k in ("ConsultarHistoricoEstacion", "ConsultarInformacionEstacion",
                               "ConsultarObservadoresPorIdEstacion", "ConsultarVisitasEstacion")):
        return _historia_simulada(ruta)
    if ruta.startswith("PortalDescargas"):
        return VARIABLES
    if ruta.startswith("GestionDatos/Consultar"):
        return [{"Etiqueta": e, "Descripcion": d, "Unidad": u, "Periodicidad": f, "Visible": True,
                 "Habilitar": e != "PT_10_TT_D"}
                for e, d, u, f in PARAMETROS[params["idparametro"]]]
    if ruta.startswith("Restricciones"):
        return [{"descripcion": k, "nroAnual": v} for k, v in LIMITES.items()]
    if ruta.startswith("Reportes/ObtenerEstacionesSerieTiempo"):
        return _series(params["idEtiqueta"])
    raise RuntimeError(f"El IDEAM simulado no conoce la ruta {ruta}")


def descargar_excel(fecha_ini, fecha_fin, token, param, codigo, inicio_serie=None, fin_serie=None,
                    al_terminar_bloque=None, detener=None):
    """Excel con el formato del IDEAM (siete filas de encabezado y la tabla), con huecos; una de cada ocho estaciones
    no trae datos."""
    bloques = ideam_downloader.bloques_de(param, fecha_ini, fecha_fin, inicio_serie, fin_serie)
    azar = random.Random(codigo)
    if azar.random() < .12:
        for _ in bloques:
            if al_terminar_bloque:
                al_terminar_bloque(1)
        return None, "Sin datos (simulado)"
    libro = openpyxl.Workbook()
    hoja = libro.active
    for i in range(7):
        hoja.append([f"Meta {i}", "x"])
    hoja.append(["Fecha", "Grado", "Valor", "Calificador", "Nivel de Aprobación"])
    for desde, hasta in bloques:
        if detener is not None and detener.is_set():
            return None, "Descarga detenida"
        time.sleep(ESPERA_BLOQUE)
        dia = desde
        while dia <= hasta:
            if azar.random() > .2 and dia.year % 7 != azar.randint(0, 6):
                hoja.append([datetime.datetime(dia.year, dia.month, dia.day), 50, round(azar.random() * 30, 1), "",
                             azar.choice(["Definitivo", "Preliminar"])])
            dia += datetime.timedelta(days=1)
        if al_terminar_bloque:
            al_terminar_bloque(1)
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue(), "OK simulado"


def _tesela(z, x, y):
    """Tesela de relieve (formato Terrarium) con una altitud lisa entre 500 y 3.000 m."""
    valor = 500 + (x * 37 + y * 91) % 2500 + 32768
    return Image.new("RGB", (256, 256), (valor // 256, valor % 256, 0))


def _tablas(*_a, **_k):
    """Lo que mide cada estacion, su subred y sus codigos homologados (dhime_enriquecimiento.cargar_tablas): de todo
    un poco, para ver la ficha llena, a medias y vacia."""
    azar = random.Random("enriquecimiento")
    variables = sorted(set(dhime_enriquecimiento.VARIABLE_POR_CODIGO.values()))
    programas, subredes, homologacion = {}, {}, {}
    for p in _estaciones():
        codigo = str(p.get("idestacion") or "").split(".")[0]
        suerte = azar.random()
        if not codigo or suerte < .2:
            continue
        programas[codigo] = {"programas": sorted(azar.sample(variables, azar.choice([1, 2, 3, 6, 9]))), "tipos": []}
        if suerte > .5:
            subredes[codigo] = ["Red hidrometeorológica de la sabana"] + (["Alertas tempranas"] if suerte > .8 else [])
        if suerte > .7:
            homologacion[codigo] = {"homologa_con": [codigo[:-1] + "5", "21205000"][: 1 + (suerte > .9)], "grupo": codigo}
    return {"creado": time.time(), "programas": programas, "subredes": subredes, "homologacion": homologacion}


def _hidrografia(capa, where):
    """Un solo rio con nombre (el Teusaca, cerca de Bogota): un tramo de linea y otro de cauce doble; el resto, vacio."""
    if "T__S_C_" not in where or capa not in (0, 1):
        return [], False
    if capa == 1:   # el cauce doble (poligono): el Teusaca real mezcla lineas y poligonos, y el mapa previo debe aguantarlo
        poligono = {"type": "Polygon", "coordinates": [[[-73.94, 4.90], [-73.93, 4.91], [-73.94, 4.92], [-73.94, 4.90]]]}
        return [{"properties": {"nombre_geografico": "Río Teusacá"}, "geometry": poligono}], False
    linea = {"type": "LineString", "coordinates": [[-73.98, 4.80], [-73.96, 4.85], [-73.94, 4.90]]}
    return [{"properties": {"nombre_geografico": "Río Teusacá"}, "geometry": linea}], False


def _servicio_zonas(url, params):
    """Municipios y hidrografia del IDEAM de mentira: Cundinamarca con un municipio (Tabio) que tiene un rio sin nombre y
    una quebrada con nombre."""
    if "Municipios" in url:
        if params.get("returnGeometry") == "false":
            return {"features": [{"attributes": {"nom_mpio": "Tabio", "nom_dpto": "Cundinamarca", "num_dane": "25785"}}]}
        cuadro = {"type": "Polygon", "coordinates": [[[-74.12, 4.90], [-74.12, 5.0], [-74.03, 5.0], [-74.03, 4.90],
                                                       [-74.12, 4.90]]]}
        return {"features": [{"type": "Feature", "properties": {}, "geometry": cuadro}]}
    if params.get("returnCountOnly"):
        return {"count": 2}
    if "/0/" not in url:
        return {"features": []}
    return {"features": [
        {"type": "Feature", "properties": {"nombre_geografico": "Quebrada La Honda"},
         "geometry": {"type": "LineString", "coordinates": [[-74.10, 4.92], [-74.07, 4.95]]}},
        {"type": "Feature", "properties": {"nombre_geografico": None},
         "geometry": {"type": "LineString", "coordinates": [[-74.08, 4.97], [-74.05, 4.93]]}}]}


LUGARES = {"zipaquira": [{"nombre": "Zipaquirá, Cundinamarca, Colombia", "lat": 5.0235, "lon": -74.004, "tipo": "town", "zoom": 12},
                         {"nombre": "Zipaquirá (vereda), Boyacá, Colombia", "lat": 5.6, "lon": -73.0, "tipo": "hamlet", "zoom": 14}]}


def buscar_lugar(texto, limite=5):
    """Buscador de lugares de mentira (sin salir a Nominatim)."""
    clave = " ".join(str(texto).lower().replace("á", "a").replace("í", "i").split())
    if clave == "falla":
        raise buscador_lugares.ErrorBusqueda("simulado")
    return LUGARES.get(clave, [])


def _cuenca_completa(geom, avance=None, fin_wgs84=None, **kw):
    """Cálculo de cuenca de mentira, lento a propósito: cada paso tarda 2 s y emite los mismos eventos que el real (con
    imágenes lisas), para ver el avance en pantalla."""
    import numpy as np
    from shapely.geometry import box
    from estudio import proceso_visual as pv
    bbox = (-74.2, 4.5, -73.8, 5.0)
    bounds = [[4.5, -74.2], [5.0, -73.8]]
    degradado = np.zeros((90, 80, 4), dtype="uint8")
    degradado[..., 0] = np.linspace(40, 240, 80)[None, :]
    degradado[..., 1] = np.linspace(120, 200, 90)[:, None]
    degradado[..., 3] = 255
    crece = degradado.copy()
    crece[..., 0] = np.linspace(0, 254, 80)[None, :]
    crece[..., 1:3] = 0
    cuenca = box(-74.0, 4.6, -73.95, 4.94)
    for clave in ("relieve", "preparar", "desembocadura", "cuenca", "afluentes", "zonificacion"):
        avance.paso(clave, f"detalle de {clave}")
        avance.registro(f"registro de {clave}")
        if clave == "relieve":
            avance.dato("ventana", bbox)
            avance.evento("ventana", bbox=list(bbox), ancho_km=44, alto_km=55, ampliaciones=0)
            avance.evento("tesela", nombre="N04W075", caja=[[4, -75], [5, -74]], estado="abriendo")
            avance.evento("tesela", nombre="N04W075", caja=[[4, -75], [5, -74]], estado="lista")
            avance.evento("imagen", id="relieve", png=pv.png_base64(degradado), bounds=bounds,
                          leyenda={"min": 2548, "max": 3668, "colores": [[38, 115, 76], [120, 160, 80], [214, 200, 110],
                                                                            [160, 110, 70], [245, 245, 245]]})
        if clave == "preparar":
            avance.evento("agua", tramos=[{"c": [[4.95, -74.0], [4.8, -74.02], [4.6, -73.98]], "o": 3}], umbral_km2=1.0)
        if clave == "desembocadura":
            avance.dato("desembocadura", (-74.0, 4.94))
            avance.evento("desembocadura", lon=-74.0, lat=4.94)
        if clave == "cuenca":
            avance.dato("poligono", cuenca)
            avance.evento("cuenca", png=pv.png_base64(crece), bounds=[[4.6, -74.0], [4.94, -73.95]], celdas=1000,
                          recorrido_max_km=60.0, poligono=cuenca.__geo_interface__)
        time.sleep(2)
    avance.terminar()
    return {"poligono": cuenca.wkt, "area_km2": 359.4, "elev_min": 2548.0, "elev_max": 3668.0,
            "desembocadura": (-74.0, 4.94), "cobertura": 0.99, "avisos": [], "extremos": {"inicio": (-74.0, 4.6), "fin": (-74.0, 4.94)},
            "revisiones": [{"regla": "Área", "estado": "pasa", "mensaje": "Coincide con la referencia."}], "nivel": "alta",
            "opciones": [{"clave": "A", "titulo": "Más probable", "poligono": cuenca.wkt, "area_km2": 359.4,
                          "detalle": "Cuenca del río hasta su desembocadura más Río Frío"},
                         {"clave": "B", "titulo": "Solo el río", "poligono": box(-74.0, 4.6, -73.97, 4.94).wkt,
                          "area_km2": 300.0, "detalle": "Sin sumar Río Frío"},
                         {"clave": "C", "titulo": "Con afluentes dudosos", "poligono": box(-74.0, 4.6, -73.93, 4.94).wkt,
                          "area_km2": 400.0, "detalle": "Suma también Quebrada X"}],
            "zonas": [{"area": "Magdalena Cauca", "zona": "Alto Magdalena", "subzona": "Río Bogotá", "cod_szh": 2120,
                       "fraccion_cuenca": 0.98}]}


def instalar():
    """Cambia las salidas a internet por las simuladas (una sola vez por servidor)."""
    if getattr(ideam_downloader, "_simulado", False):
        return
    ideam_downloader._simulado = True
    ideam_downloader.obtener_token = lambda: "token-simulado"
    ideam_downloader.consultar_api = consultar_api
    ideam_downloader.obtener_series_calculo = lambda: CALCULOS
    ideam_downloader.descargar_excel_ideam = descargar_excel
    ideam_downloader.registrar_descargas_ideam = lambda *a, **k: None
    terreno._tile = _tesela
    buscador_rios._consultar = _hidrografia
    cuerpos_agua._pedir = _servicio_zonas
    buscador_lugares.buscar = buscar_lugar
    dhime_enriquecimiento.cargar_tablas = _tablas
    from estudio import cuenca_rio
    if not os.environ.get("CUENCA_REAL"):      # con CUENCA_REAL=1 se usa el cálculo de verdad (a mano, con internet)
        cuenca_rio.cuenca_completa = _cuenca_completa
