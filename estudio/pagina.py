"""Estudio hidrológico express, etapa 1: delimitar la cuenca. Es una herramienta del modo desarrollador del
descargador (modules/herramientas.py), que la abre con `pantalla()`.

Orden: cabecera con las etapas · datos de entrada y mapa · resultados · fuentes. El modelo de elevación se lee y se
acondiciona en segundo plano apenas hay área; un punto junto al título se enciende cuando está listo (sin pantallas de
carga). Los estilos, Ajustes y la clave son los del descargador.
"""
from __future__ import annotations

import hashlib
import math

import folium
import geopandas as gpd
import streamlit as st
from folium.plugins import Draw
from shapely.geometry import box
from streamlit_folium import st_folium

from estudio import almacen, core, fuentes, pasos, terreno, trabajos, ui
from modules import (buscador_lugares, buscar_rio, estilo, geo_input, ideam_catalog, map_view)

ETAPAS = ["Terreno", "Morfometría", "Datos", "Clima", "Suelos", "Lluvia de diseño", "Caudales", "Informe"]
RADIO_DEFECTO_M = 300
UMBRAL_DEFECTO_KM2 = 1.0           # red de drenaje del informe
UMBRAL_SUB_DEFECTO_KM2 = 5.0       # exploración de subcuencas: es un umbral distinto del de la red (plan, etapa 1, paso 7)
PREFIJO = "est_"   # todo lo del estudio en session_state lleva este prefijo: no choca con el descargador


class _Estado:
    """session_state del estudio: `ss.bbox` es st.session_state["est_bbox"]. Las claves de los controles también
    llevan el prefijo (key="est_radio_control")."""

    def __getattr__(self, nombre):
        try:
            return st.session_state[PREFIJO + nombre]
        except KeyError as e:
            raise AttributeError(nombre) from e

    def __setattr__(self, nombre, valor):
        st.session_state[PREFIJO + nombre] = valor

    def __getitem__(self, nombre):
        return st.session_state[PREFIJO + nombre]

    def __setitem__(self, nombre, valor):
        st.session_state[PREFIJO + nombre] = valor

    def __contains__(self, nombre):
        return PREFIJO + nombre in st.session_state

    def get(self, nombre, defecto=None):
        return st.session_state.get(PREFIJO + nombre, defecto)

    def setdefault(self, nombre, valor):
        return st.session_state.setdefault(PREFIJO + nombre, valor)


class _EstudioActual:
    """El `core.Estudio` de la sesión. Las funciones de abajo usan `E.decidir(...)` sin pasarlo de mano en mano."""

    def __getattr__(self, nombre):
        return getattr(st.session_state[PREFIJO + "estudio"], nombre)


ss = _Estado()

# Cada control guarda su valor en una clave propia ("<nombre>_control") y al principio de cada corrida se copia a la
# clave que usa la página. Dos razones: (1) Streamlit no muestra en un control el valor que se puso antes en
# session_state si el control aparece en una corrida posterior (los resultados salen después), así que el valor
# inicial se le pasa con `default`/`value`; (2) la copia va al principio porque partes de arriba de la página (el
# modelo en preparación, el mapa) necesitan ya el valor nuevo.
CONTROLES = ("modo_area", "fuente_dem", "modo_punto", "radio", "umbral", "umbral_sub")


def _preparar_estado():
    for clave, valor in {"estudio": None, "bbox": None, "modo_area": "Río o zona", "fuente_dem": "Copernicus",
                         "modo_punto": "Mapa", "punto": None, "radio": RADIO_DEFECTO_M,
                         "umbral": UMBRAL_DEFECTO_KM2, "umbral_sub": UMBRAL_SUB_DEFECTO_KM2, "resultado": None, "aviso": None, "vista": None,
                         "dem_subido": None, "auto_delinear": False, "version_mapa": 0, "rio_abierto": False,
                         "area_origen": None, "lugares": [], "lugar_error": False}.items():
        ss.setdefault(clave, valor)
    if ss.estudio is None:
        ss.estudio = core.Estudio(nombre="Estudio sin nombre")
    for c in CONTROLES:
        if f"{c}_control" in ss and ss[f"{c}_control"] is not None:
            ss[c] = ss[f"{c}_control"]



@st.cache_resource
def _trabajos() -> trabajos.Trabajos:
    return trabajos.Trabajos()


@st.cache_resource
def _almacen():
    return almacen.almacen_configurado()


# Estaciones donde se mide el nivel del río (limnimétricas LM y limnigráficas LG): son las que sirven de punto de
# cierre. Se usa el mismo catálogo del descargador, ya limpio (sin estaciones de prueba ni duplicadas).
CATEGORIAS_HIDROLOGICAS = ("LM", "LG")


@st.cache_data(show_spinner=False)
def _estaciones_hidrologicas():
    g = ideam_catalog.load_ideam_catalog()
    g = g[g["idcategoria"].isin(CATEGORIAS_HIDROLOGICAS)][["idestacion", "nombre", "idcategoria", "geometry"]].copy()
    g["idestacion"] = g["idestacion"].astype(str)
    return g


TR = _trabajos()
ALM = _almacen()
E = _EstudioActual()   # el estudio de esta sesión (se resuelve en cada uso)


# ---------------------------------------------------------------------------------------------------------------
# Trabajos de fondo: leer el modelo y acondicionarlo
# ---------------------------------------------------------------------------------------------------------------
def _bbox_txt(b):
    return ",".join(f"{v:.4f}" for v in b)


def _clave_flujo(papel: str) -> str | None:
    """Clave del trabajo de flujo. `papel`: "principal" o "comparacion"."""
    if not ss.bbox:
        return None
    if papel == "principal":
        origen = ss.fuente_dem if ss.fuente_dem == "Copernicus" else f"propio-{ss.dem_subido['hash'] if ss.dem_subido else ''}"
        if origen == "propio-":
            return None
    else:
        origen = "SRTM" if ss.fuente_dem == "Copernicus" else "Copernicus"
    return f"{E.id}|{papel}|{origen}|{_bbox_txt(ss.bbox)}"


def _mensaje(e: Exception) -> str:
    if isinstance(e, terreno.ErrorTerreno):
        return str(e)
    return "No se pudo preparar el modelo de elevación. Revisa la conexión e inténtalo de nuevo."


def _iniciar_flujos():
    bbox = tuple(ss.bbox)
    for papel in ("principal", "comparacion"):
        clave = _clave_flujo(papel)
        if not clave:
            continue
        nombre = f"terreno/dem_{papel}.tif"
        destino = ALM.ruta_local(E.id, nombre)
        origen = clave.split("|")[2]
        subido = ss.dem_subido

        def tarea(origen=origen, destino=destino):
            if origen == "Copernicus":
                dem = terreno.leer_copernicus(bbox, destino)
            elif origen == "SRTM":
                dem = terreno.leer_terrarium(bbox, destino)
            else:
                tmp = destino.with_suffix(".subido.tif")
                tmp.write_bytes(subido["datos"])
                dem = terreno.preparar_dem_propio(tmp, destino, bbox, subido["nombre"])
                tmp.unlink(missing_ok=True)
            return dem, terreno.acondicionar(dem.ruta)

        TR.iniciar(clave, tarea, _mensaje)


def _estado(papel: str):
    clave = _clave_flujo(papel)
    t = TR.obtener(clave) if clave else None
    return t


# ---------------------------------------------------------------------------------------------------------------
# Acciones
# ---------------------------------------------------------------------------------------------------------------
def _poner_bbox(b, como: str):
    b = tuple(round(float(v), 5) for v in b)
    if ss.bbox and tuple(ss.bbox) == b:
        return
    ss.bbox = b
    ss.resultado = None
    E.decidir("terreno.area", "rectangulo_wgs84", list(b), ["herramienta_control_borde"],
              nota=f"Área marcada: {como}.", por="hidrologo")
    ss.vista = _encuadre(b)
    ss.version_mapa += 1


def _encuadre(b, alto_px: int = 600):
    """Centro y zoom para que el rectángulo `b` (grados) quepa en el mapa: a zoom z, 256 px cubren 360/2^z grados."""
    o, s, e, n = b
    extension = max(e - o, (n - s) * 1.1, 1e-3)
    zoom = int(math.floor(math.log2(alto_px / 256 * 360 / extension)))
    return {"center": [(s + n) / 2, (o + e) / 2], "zoom": max(5, min(15, zoom))}


def _es(valor: float, decimales: int = 2) -> str:
    """Número con la convención colombiana: punto para miles y coma decimal."""
    return f"{valor:,.{decimales}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _delinear(radio_m: float | None = None):
    ss.aviso = None
    t = _estado("principal")
    if not ss.bbox:
        ss.aviso = ("Falta el área de trabajo: dibuja un rectángulo, sube un archivo o escribe sus coordenadas.", "")
        return
    if t is None or t.estado == "cargando":
        ss.auto_delinear = True    # se delimita sola apenas el modelo esté listo
        return
    if t.estado == "error":
        ss.aviso = (t.error, "")
        return
    if not ss.punto:
        ss.aviso = ("Falta el punto de cierre: haz clic en el río, elige una estación o escribe sus coordenadas.", "")
        return
    dem, flujo = t.resultado
    lon, lat = ss.punto["lon"], ss.punto["lat"]
    try:
        punto = terreno.ubicar_punto_cierre(flujo, lon, lat, radio_m=radio_m or ss.radio)
        cuenca = terreno.delinear(flujo, punto)
    except terreno.ErrorTerreno as e:
        ss.aviso = (str(e), "")
        ss.resultado = None
        return
    ss.resultado = {"clave": _clave_flujo("principal"), "cuenca": cuenca, "dem": dem}
    g = gpd.GeoSeries([cuenca.poligono], crs=terreno.CRS_TRABAJO).to_crs(terreno.CRS_GEOGRAFICO)
    ss.vista = _encuadre(tuple(g.total_bounds))    # el mapa se acerca a la cuenca
    ss.version_mapa += 1
    E.decidir("terreno.dem", "modelo", dem.descripcion, [dem.fuente, "minambiente_res940_2026", "igac_res471_2020"],
              por="hidrologo" if dem.fuente == "dem_propio" else "herramienta")
    E.decidir("terreno.punto", "punto_cierre_wgs84", [lon, lat], ["ideam_era_2013", "esri_snap_pour_point"],
              nota=f"Origen: {ss.punto['origen']}.", por="hidrologo")
    E.decidir("terreno.punto", "radio_ajuste_m", ss.radio, ["esri_snap_pour_point"],
              por="hidrologo" if ss.radio != RADIO_DEFECTO_M else "herramienta")
    E.resultados["terreno"] = {"area_km2": round(cuenca.area_km2, 4), "elev_min_m": round(cuenca.elev_min, 1),
                               "elev_max_m": round(cuenca.elev_max, 1), "cortada": cuenca.cortada,
                               "ajuste_punto_m": round(punto.distancia_m, 1)}


def _abrir_rio():
    ss.rio_abierto = True


def _cerrar_rio():
    ss.rio_abierto = False


def _usar_rio(area, desembocadura):
    """Lo elegido en «Buscar un río»: el área de trabajo es lo que lo rodea (con 3 km de margen) y, si se calculó la
    cuenca propia del río, su desembocadura es el punto de cierre y la cuenca se delimita sola."""
    ss.rio_abierto = False
    o, s, e, n = area.to_crs(terreno.CRS_GEOGRAFICO).total_bounds
    margen = 0.03
    ss.punto = None
    _poner_bbox((o - margen, s - margen, e + margen, n + margen), "río o zona elegidos en el buscador")
    ss.area_origen = "río o zona del buscador"
    if desembocadura is not None:
        ss.punto = {"lon": float(desembocadura[0]), "lat": float(desembocadura[1]),
                    "origen": "desembocadura del río elegido"}
        ss.modo_punto = "Mapa"
        ss.auto_delinear = True


def _buscar_lugar():
    """Enter en «Buscar un lugar»: lleva el mapa al primer resultado."""
    ss.lugares, ss.lugar_error = [], False
    try:
        ss.lugares = buscador_lugares.buscar(st.session_state.get("est_lugar_texto", ""))
    except buscador_lugares.ErrorBusqueda:
        ss.lugar_error = True
    _ir_a_lugar(0)


def _ir_a_lugar(i):
    if i is not None and i < len(ss.lugares):
        lugar = ss.lugares[i]
        ss.vista = {"center": [lugar["lat"], lugar["lon"]], "zoom": lugar["zoom"]}
        ss.version_mapa += 1


def _elegir_sub(id_: str):
    st.session_state["est_sub_sel"] = id_


def _cerrar_en_sub(id_: str):
    """Usa la salida de una subcuenca (una confluencia) como punto de cierre y delimita esa cuenca."""
    sub = ss.resultado["sub"]
    fila = sub.tabla[sub.tabla["id"] == id_].iloc[0]
    lon, lat = gpd.GeoSeries.from_xy([fila["cierre_x"]], [fila["cierre_y"]], crs=terreno.CRS_TRABAJO).to_crs(
        terreno.CRS_GEOGRAFICO).iloc[0].coords[0]
    ss.punto = {"lon": lon, "lat": lat, "origen": f"salida de la subcuenca {id_}"}
    st.session_state.pop("est_sub_sel", None)
    _delinear(radio_m=30)     # una celda: el punto ya está sobre el cauce, no se debe mover a otro río


def _ampliar():
    cuenca = ss.resultado["cuenca"]
    _poner_bbox(terreno.ampliar_bbox(ss.bbox, cuenca.lados_borde), "ampliado por la prueba de borde")
    ss.auto_delinear = True


def _red_y_comparacion(t_principal, t_comparacion):
    """Red de drenaje y cuenca con el segundo modelo. Se calculan antes de dibujar la página porque el mapa (arriba)
    y las cifras (abajo) muestran lo mismo; se guardan para no repetirlas en cada recarga."""
    res = ss.resultado
    cuenca, flujo = res["cuenca"], t_principal.resultado[1]
    if res.get("umbral_red") != ss.umbral:
        res["red"], res["umbral_red"] = terreno.red_drenaje(flujo, cuenca, ss.umbral), ss.umbral
    if res.get("umbral_sub") != ss.umbral_sub:
        res["umbral_sub"] = ss.umbral_sub
        res["confluencias"] = terreno.confluencias(flujo, cuenca, ss.umbral_sub)
        res["sub"] = terreno.subdividir(flujo, cuenca, ss.umbral_sub)
    if "comparacion" not in res and t_comparacion is not None and t_comparacion.estado == "listo":
        flujo2 = t_comparacion.resultado[1]
        try:
            # en el segundo modelo el punto se busca por área parecida (Lehner, 2011), con un radio de al menos 1 km
            p2 = terreno.ubicar_punto_cierre(flujo2, ss.punto["lon"], ss.punto["lat"], radio_m=max(ss.radio, 1000),
                                             area_objetivo_km2=cuenca.area_km2)
            c2 = terreno.delinear(flujo2, p2)
            res["comparacion"] = {"cuenca": c2, "cifras": terreno.comparar_cuencas(cuenca, c2), "error": ""}
            E.resultados["terreno_comparacion"] = {k: round(v, 3) for k, v in res["comparacion"]["cifras"].items()}
        except terreno.ErrorTerreno as e:
            res["comparacion"] = {"cuenca": None, "cifras": None, "error": str(e)}


# ---------------------------------------------------------------------------------------------------------------
# Página
# ---------------------------------------------------------------------------------------------------------------
def pantalla():
    _preparar_estado()
    ui.aplicar_css()
    if ss.bbox:
        _iniciar_flujos()
    t_principal, t_comparacion = _estado("principal"), _estado("comparacion")
    if ss.auto_delinear and t_principal is not None and t_principal.estado != "cargando":
        ss.auto_delinear = False
        if ss.punto:
            _delinear()
    # un resultado de otro modelo o de otra área ya no vale
    if ss.resultado and (ss.resultado["clave"] != _clave_flujo("principal") or t_principal is None
                         or t_principal.estado != "listo"):
        ss.resultado = None
    if ss.resultado:
        _red_y_comparacion(t_principal, t_comparacion)

    ui.cabecera("Estudio hidrológico", "Delimitar la cuenca",
                "Del modelo de elevación a la cuenca y su red de drenaje, en Magna-Sirgas origen nacional. Cada resultado "
                "muestra su fuente; el botón «i» de cada paso explica qué hace y por qué.", ETAPAS, 0)

    col_izq, col_der = st.columns([0.42, 0.58], gap="medium")

    with col_izq, st.container(key="est_entrada"):
        # 1. Área de trabajo
        ui.seccion("terreno.area", 1)
        st.segmented_control("Cómo marcar el área", ["Río o zona", "Dibujar", "Archivo", "Coordenadas"],
                             default=ss.modo_area, key="est_modo_area_control", required=True,
                             label_visibility="collapsed", width="stretch")
        if ss.modo_area == "Río o zona":
            st.button("Buscar un río, laguna o zona", key="est_buscar_rio", type="primary", width="stretch",
                      icon=":material/search:", on_click=_abrir_rio)
            estilo.md('<p class="y2k-hint">Busca por nombre o por departamento y municipio. Con «Calcular la cuenca de este '
                      'río», el punto de cierre es su desembocadura y la cuenca se delimita sola.</p>')
        elif ss.modo_area == "Dibujar":
            st.text_input("Buscar un lugar", key="est_lugar_texto", label_visibility="collapsed",
                          on_change=_buscar_lugar, placeholder="Un municipio, un río… y Enter", icon=":material/search:")
            if ss.lugar_error:
                st.caption("No se pudo buscar ahora. Prueba de nuevo en un momento.")
            elif len(ss.lugares) > 1:
                st.selectbox("Resultados", range(len(ss.lugares)), key="est_lugar_sel", label_visibility="collapsed",
                             format_func=lambda i: ss.lugares[i]["nombre"],
                             on_change=lambda: _ir_a_lugar(st.session_state.est_lugar_sel))
            estilo.md('<p class="y2k-hint">Llega a la zona y dibuja con el rectángulo o el polígono del mapa: encierra toda '
                      'la cuenca, con margen. Con el polígono se toma el rectángulo que lo contiene.</p>')
        elif ss.modo_area == "Archivo":
            archivos = st.file_uploader("Contorno aproximado de la cuenca (shapefile en ZIP, GeoJSON, KML/KMZ o GeoPackage)",
                                        type=geo_input.EXTENSIONES_ACEPTADAS, accept_multiple_files=True, key="est_area_archivo")
            if archivos:
                gdf = geo_input.load_vector_file(archivos)
                if gdf is not None and len(gdf):
                    o, s, e, n = gdf.to_crs(terreno.CRS_GEOGRAFICO).total_bounds
                    margen = 0.03   # ~3 km alrededor del contorno subido
                    _poner_bbox((o - margen, s - margen, e + margen, n + margen), "contorno subido con 3 km de margen")
        else:
            b = ss.bbox or (-74.12, 4.52, -73.80, 5.00)
            # dos filas (oeste-este, sur-norte): en el celular las columnas se apilan en ese mismo orden
            c1, c2 = st.columns(2)
            oeste = c1.number_input("Oeste (longitud)", value=float(b[0]), format="%.4f", step=0.01)
            este = c2.number_input("Este (longitud)", value=float(b[2]), format="%.4f", step=0.01)
            c1, c2 = st.columns(2)
            sur = c1.number_input("Sur (latitud)", value=float(b[1]), format="%.4f", step=0.01)
            norte = c2.number_input("Norte (latitud)", value=float(b[3]), format="%.4f", step=0.01)
            if st.button("Usar estas coordenadas", key="est_usar_coord", width="stretch"):
                try:
                    terreno._validar_bbox((oeste, sur, este, norte))
                    _poner_bbox((oeste, sur, este, norte), "coordenadas escritas")
                    ss.version_mapa += 1
                except terreno.ErrorTerreno as e:
                    ss.aviso = (str(e), "")
        if ss.bbox:
            o, s, e, n = ss.bbox
            estilo.md(f'<p class="y2k-hint"><b>Área marcada:</b> {_es(abs(e - o), 2)}° × {_es(abs(n - s), 2)}°. '
                      'Se ve en el mapa con línea punteada.</p>')

        # 2. Modelo de elevación
        ui.seccion("terreno.dem", 2, estado=t_principal.estado if t_principal else None)
        with st.expander("Cambiar el modelo de elevación"):
            st.segmented_control("Fuente del modelo", ["Copernicus", "Archivo propio"], default=ss.fuente_dem,
                                 key="est_fuente_dem_control", required=True,
                                 label_visibility="collapsed", width="stretch")
            if ss.fuente_dem == "Archivo propio":
                tif = st.file_uploader("Modelo de elevación (GeoTIFF)", type=["tif", "tiff"], key="est_dem_archivo")
                if tif is not None:
                    datos = tif.getvalue()
                    ss.dem_subido = {"nombre": tif.name, "datos": datos, "hash": hashlib.sha1(datos).hexdigest()[:10]}
        if t_principal is not None and t_principal.estado == "listo":
            dem, flujo = t_principal.resultado
            ui.linea_fuentes([dem.fuente], f"{dem.descripcion} ·")
            for nota in dem.notas:
                estilo.aviso(nota, tono="info")
        elif t_principal is not None and t_principal.estado == "error":
            estilo.aviso(t_principal.error, tono="error")

        # 3. Punto de cierre
        ui.seccion("terreno.punto", 3)
        st.segmented_control("Cómo elegir el punto", ["Mapa", "Estación", "Coordenadas"], default=ss.modo_punto,
                             key="est_modo_punto_control", required=True, label_visibility="collapsed", width="stretch")
        if ss.modo_punto == "Estación":
            if ss.bbox:
                est = _estaciones_hidrologicas()
                est = est[est.intersects(box(*ss.bbox))]
                if len(est):
                    opciones = {" ".join(str(r.nombre).split()): (r.geometry.x, r.geometry.y) for r in est.itertuples()}
                    elegida = st.selectbox("Estación hidrológica del área", list(opciones), index=None,
                                           placeholder="Elige una estación", key="est_estacion_cierre")
                    if elegida:
                        lon, lat = opciones[elegida]
                        if not ss.punto or ss.punto.get("origen") != f"estación {elegida}":
                            ss.punto = {"lon": lon, "lat": lat, "origen": f"estación {elegida}"}
                else:
                    estilo.aviso("No hay estaciones hidrológicas del IDEAM dentro del área.", tono="info")
            else:
                estilo.md('<p class="y2k-hint">Primero marca el área de trabajo.</p>')
        elif ss.modo_punto == "Coordenadas":
            c1, c2 = st.columns(2)
            lon = c1.number_input("Longitud", value=float(ss.punto["lon"]) if ss.punto else -73.9987, format="%.5f", step=0.001)
            lat = c2.number_input("Latitud", value=float(ss.punto["lat"]) if ss.punto else 4.9429, format="%.5f", step=0.001)
            if st.button("Usar este punto", key="est_usar_punto", width="stretch"):
                ss.punto = {"lon": lon, "lat": lat, "origen": "coordenadas escritas"}
        else:
            estilo.md('<p class="y2k-hint">Haz clic sobre el río, en el sitio donde termina la cuenca.</p>')
        if ss.punto:
            estilo.md(f'<p class="y2k-hint"><b>Punto elegido:</b> {ss.punto["origen"]}.</p>')
        with st.expander("Ajustar el punto al cauce"):
            st.number_input("Radio de ajuste al cauce (m)", min_value=30, max_value=2000, step=30, value=int(ss.radio),
                            key="est_radio_control",
                            help="La página mueve el punto a la celda del cauce con más acumulación dentro de este radio. "
                                 "Si el punto salta a otro río, redúcelo.")

        if ss.aviso:
            estilo.aviso(ss.aviso[0], ss.aviso[1], tono="alerta")
        st.button("Delimitar la cuenca", key="est_delinear", type="primary", width="stretch", on_click=_delinear)

    # --------------------------------------------- Mapa ---------------------------------------------
    with col_der, st.container(key="est_mapa"):
        centro = ss.vista["center"] if ss.vista else [4.6, -74.1]
        zoom = ss.vista["zoom"] if ss.vista else 6
        # el mismo mapa del descargador: sus mapas base (satélite con nombres, relieve, calles, de noche), las coordenadas
        # del cursor y el control de capas; el dibujo es el rectángulo y el polígono
        m = folium.Map(location=centro, zoom_start=zoom, tiles=None, prefer_canvas=True, control_scale=True)
        map_view.capas_base(m)
        Draw(draw_options={"polyline": False, "circle": False, "marker": False, "circlemarker": False,
                           "polygon": {"shapeOptions": {"color": "#1258D6", "weight": 2, "fillOpacity": 0.04}},
                           "rectangle": {"shapeOptions": {"color": "#1258D6", "weight": 2, "fillOpacity": 0.04}}},
             edit_options={"edit": False}, show_geometry_on_click=False).add_to(m)
        folium.LayerControl(position="topright", collapsed=True).add_to(m)
        map_view.CoordenadasDelMapa().add_to(m)
        map_view.estilo_del_mapa(m)

        capa = folium.FeatureGroup(name="estudio")
        if ss.bbox:
            o, s, e, n = ss.bbox
            folium.Rectangle([[s, o], [n, e]], color="#1258D6", weight=1.5, fill=False, dash_array="6 4",
                             tooltip="Área de trabajo").add_to(capa)
        res = ss.resultado
        if res:
            cuenca = res["cuenca"]
            g = gpd.GeoSeries([cuenca.poligono], crs=terreno.CRS_TRABAJO).to_crs(terreno.CRS_GEOGRAFICO)
            folium.GeoJson(g.__geo_interface__, style_function=lambda _: {"color": "#0E6B36", "weight": 2.5,
                                                                          "fillColor": "#22C55E", "fillOpacity": 0.12},
                           tooltip="Cuenca").add_to(capa)
            sub = res.get("sub")
            if sub is not None and len(sub) > 1:
                elegida = st.session_state.get("est_sub_sel")
                gs = sub.poligonos.to_crs(terreno.CRS_GEOGRAFICO)
                folium.GeoJson(
                    gs[["id", "area_km2", "geometry"]].round(2).__geo_interface__,
                    style_function=lambda f: {"color": "#7A4B00", "weight": 1.2, "fillColor": "#F59E0B",
                                              "fillOpacity": 0.28 if f["properties"]["id"] == elegida else 0.06},
                    tooltip=folium.GeoJsonTooltip(["id", "area_km2"], ["Subcuenca", "Área propia (km²)"])).add_to(capa)
                if len(res["confluencias"]):
                    for cf in res["confluencias"].to_crs(terreno.CRS_GEOGRAFICO).itertuples():
                        folium.CircleMarker([cf.geometry.y, cf.geometry.x], radius=3, color="#7A4B00", weight=1,
                                            fill=True, fill_color="#FFFFFF", fill_opacity=1,
                                            tooltip=f"Confluencia: afluente menor {cf.area_menor_km2:.1f} km²").add_to(capa)
            if len(res["red"]):
                folium.GeoJson(res["red"].to_crs(terreno.CRS_GEOGRAFICO).__geo_interface__,
                               style_function=lambda f: {"color": "#0891B2", "weight": 0.8 + 0.6 * f["properties"]["orden"]},
                               tooltip=folium.GeoJsonTooltip(["orden", "longitud_km"], ["Orden", "Longitud (km)"])
                               ).add_to(capa)
            if res.get("comparacion") and res["comparacion"]["cuenca"] is not None:
                g2 = gpd.GeoSeries([res["comparacion"]["cuenca"].poligono], crs=terreno.CRS_TRABAJO).to_crs(terreno.CRS_GEOGRAFICO)
                folium.GeoJson(g2.__geo_interface__, style_function=lambda _: {"color": "#B27DFF", "weight": 1.5,
                                                                               "dashArray": "5 4", "fillOpacity": 0},
                               tooltip="Cuenca con el segundo modelo").add_to(capa)
            p = cuenca.punto
            lonp, latp = gpd.GeoSeries.from_xy([p.x], [p.y], crs=terreno.CRS_TRABAJO).to_crs(terreno.CRS_GEOGRAFICO).iloc[0].coords[0]
            folium.CircleMarker([latp, lonp], radius=6, color="#FFFFFF", weight=2, fill=True, fill_color="#A8201A",
                                fill_opacity=1, tooltip="Punto de cierre ajustado al cauce").add_to(capa)
        if ss.punto:
            folium.CircleMarker([ss.punto["lat"], ss.punto["lon"]], radius=4, color="#A8201A", weight=1.5, fill=False,
                                tooltip="Punto elegido").add_to(capa)

        salida = st_folium(m, height=620, use_container_width=True, feature_group_to_add=capa,
                           returned_objects=["all_drawings", "last_clicked"], key=f"est_mapa_{ss.version_mapa}")
        if salida:
            dibujos = salida.get("all_drawings") or []
            if ss.modo_area == "Dibujar" and dibujos:
                coords = dibujos[-1]["geometry"]["coordinates"][0]
                xs, ys = [c[0] for c in coords], [c[1] for c in coords]
                nuevo = (min(xs), min(ys), max(xs), max(ys))
                if not ss.bbox or tuple(round(v, 5) for v in nuevo) != tuple(ss.bbox):
                    try:
                        terreno._validar_bbox(nuevo)
                        _poner_bbox(nuevo, "rectángulo dibujado en el mapa")
                        st.rerun()
                    except terreno.ErrorTerreno as e:
                        ss.aviso = (str(e), "")
            clic = salida.get("last_clicked")
            if ss.modo_punto == "Mapa" and clic and not dibujos[len(dibujos):]:
                nuevo = {"lon": clic["lng"], "lat": clic["lat"], "origen": "clic en el mapa"}
                if ss.punto != nuevo and (ss.get("_ultimo_clic") != (clic["lng"], clic["lat"])):
                    ss._ultimo_clic = (clic["lng"], clic["lat"])
                    ss.punto = nuevo
                    st.rerun()

    if ss.rio_abierto:
        buscar_rio.dialogo(_usar_rio, _cerrar_rio)

    # --------------------------------------------- Resultados ---------------------------------------------
    if ss.resultado:
        cuenca = ss.resultado["cuenca"]
        flujo = t_principal.resultado[1]
        with st.container(key="est_resultado"):
            ui.seccion("terreno.cuenca", 4, "Cuenca delimitada")
            p = cuenca.punto
            ui.kpis([(f"{cuenca.area_km2:,.2f} km²".replace(",", "X").replace(".", ",").replace("X", "."),
                      "Área", f"{cuenca.area_km2 * 100:,.2f} ha".replace(",", "X").replace(".", ",").replace("X", ".")),
                     (f"{cuenca.elev_min:,.0f} – {cuenca.elev_max:,.0f} m".replace(",", "."), "Elevación",
                      "Mínima y máxima del modelo"),
                     (f"{p.distancia_m:,.0f} m".replace(",", "."), "Ajuste del punto",
                      f"Movido al cauce; radio {ss.radio} m")])
            ui.linea_fuentes(["ideam_era_2013", "barnes_2014_priority_flood", "ocallaghan_mark_1984"],
                             "Procedimiento:")
            if cuenca.cortada:
                estilo.aviso(f"La cuenca toca el borde del área ({', '.join(cuenca.lados_borde)}): puede faltar terreno "
                             "aguas arriba.", "Amplía el área hacia ese lado y se vuelve a delimitar con el mismo punto.",
                             tono="alerta")
                st.button("Ampliar el área y delimitar de nuevo", key="est_ampliar", on_click=_ampliar)
            else:
                estilo.aviso("La cuenca no toca el borde del área: está completa dentro del modelo.", tono="info")

            # Red de drenaje
            ui.seccion("terreno.red", 5)
            st.slider("Umbral de área para formar cauce (km²)", 0.05, 5.0, value=float(ss.umbral), step=0.05,
                      key="est_umbral_control", format="%.2f",
                      help="Más bajo: red más densa. Queda declarado en el informe, porque la densidad de drenaje depende "
                           "de este valor.")
            red = ss.resultado["red"]
            E.decidir("terreno.red", "umbral_km2", ss.umbral, ["mads_rondas_2018"],
                      por="hidrologo" if ss.umbral != UMBRAL_DEFECTO_KM2 else "herramienta")
            largo = float(red["longitud_km"].sum()) if len(red) else 0.0
            ui.kpis([(f"{largo:,.1f} km".replace(",", "X").replace(".", ",").replace("X", "."), "Longitud de cauces",
                      f"{len(red)} tramos"),
                     (f"{int(red['orden'].max()) if len(red) else 0}", "Orden máximo", "Strahler (1957)"),
                     (f"{largo / cuenca.area_km2:.2f}".replace(".", ","), "Densidad de drenaje", "km/km² con este umbral")])
            ui.linea_fuentes(["mads_rondas_2018", "strahler_1957"])

            # Subcuencas
            ui.seccion("terreno.subcuencas", 6)
            tope = max(1.0, round(cuenca.area_km2 / 2, 1))
            st.slider("Área mínima de cada afluente para dividir (km²)", 0.5, tope, value=min(float(ss.umbral_sub), tope),
                      step=0.5, key="est_umbral_sub_control", format="%.1f",
                      help="Más bajo: más subcuencas y más pequeñas. Es un umbral distinto al de la red de drenaje: este "
                           "solo sirve para explorar y dividir la cuenca.")
            E.decidir("terreno.subcuencas", "umbral_km2", ss.umbral_sub, ["hec_geohms_2013"],
                      por="hidrologo" if ss.umbral_sub != UMBRAL_SUB_DEFECTO_KM2 else "herramienta")
            sub = ss.resultado["sub"]
            ui.kpis([(f"{len(sub)}", "Subcuencas", f"Afluentes de al menos {_es(ss.umbral_sub, 1)} km²"),
                     (f"{len(ss.resultado['confluencias'])}", "Confluencias", "Candidatas a punto de cierre"),
                     (f"{_es(float(sub.tabla['area_km2'].min()))} km²", "Subcuenca más pequeña",
                      f"La mayor: {_es(float(sub.tabla['area_km2'].max()))} km²")])
            ui.linea_fuentes(["hec_geohms_2013", "ideam_era_2013"])
            if len(sub) > 1:
                tabla = sub.tabla[["id", "area_km2", "area_acumulada_km2", "madre", "hijas", "elev_media_m"]].rename(
                    columns={"id": "Subcuenca", "area_km2": "Área propia (km²)", "area_acumulada_km2": "Área acumulada (km²)",
                             "madre": "Drena a", "hijas": "Recibe de", "elev_media_m": "Elevación media (m)"})
                st.dataframe(tabla, hide_index=True, width="stretch", height=min(320, 38 + 35 * len(tabla)),
                             column_config={"Área propia (km²)": st.column_config.NumberColumn(format="%.2f"),
                                            "Área acumulada (km²)": st.column_config.NumberColumn(format="%.2f"),
                                            "Elevación media (m)": st.column_config.NumberColumn(format="%.0f")})
                ids = list(sub.tabla["id"])
                if st.session_state.get("est_sub_sel") not in ids:
                    st.session_state.pop("est_sub_sel", None)
                sel = st.selectbox("Subcuenca", ids, index=None, placeholder="Elige una subcuenca para verla en el mapa",
                                   key="est_sub_sel")
                if sel:
                    madre, hijas = sub.madre(sel), sub.hijas(sel)
                    botones = ([("madre", madre)] if madre else []) + [("hija", h) for h in hijas[:5]]
                    if botones:
                        cols = st.columns(len(botones))
                        for col, (rol, k) in zip(cols, botones):
                            col.button(("Subir a " if rol == "madre" else "Bajar a ") + k, key=f"est_ir_{k}",
                                       on_click=_elegir_sub, args=(k,), width="stretch",
                                       icon=":material/arrow_upward:" if rol == "madre" else ":material/arrow_downward:")
                    st.button(f"Delimitar la cuenca que cierra en {sel}", key="est_cerrar_sub", on_click=_cerrar_en_sub,
                              args=(sel,), width="stretch", icon=":material/target:",
                              help="Usa la salida de esta subcuenca como punto de cierre y delimita su cuenca completa.")

            # Comparación con el segundo modelo
            ui.seccion("terreno.comparacion", 7)
            otro = "SRTM (NASA)" if ss.fuente_dem == "Copernicus" else "Copernicus GLO-30"
            comp = ss.resultado.get("comparacion")
            if comp is None and (t_comparacion is None or t_comparacion.estado == "cargando"):
                ui.etiqueta(f"Delimitando con {otro}", "cargando", "Segundo modelo")
            elif comp is None:
                estilo.aviso(f"No se pudo leer {otro}: la comparación queda pendiente.", t_comparacion.error, tono="alerta")
            elif comp["error"]:
                estilo.aviso(f"Con {otro} no se pudo delimitar la cuenca.", comp["error"], tono="alerta")
            else:
                c2, cifras = comp["cuenca"], comp["cifras"]
                ui.kpis([(f"{_es(c2.area_km2)} km²", f"Área con {otro}",
                          f"Punto ajustado {_es(c2.punto.distancia_m, 0)} m"),
                         (f"{cifras['diferencia_pct']:+.1f} %".replace(".", ","), "Diferencia de área",
                          "Frente al modelo principal"),
                         (f"{_es(cifras['coincidencia_pct'], 1)} %", "Coincidencia", "Intersección sobre unión")])
                ui.linea_fuentes(["ideam_protocolo_2018", "herramienta_comparar_dem", "lehner_2011_snapping"])

            # Exportar
            ui.seccion("terreno.exportar", 8)
            capas = terreno.capas(cuenca, red, ss.resultado["dem"].fuente, ss.umbral, ss.resultado["sub"],
                                  ss.resultado["confluencias"])
            gpkg = terreno.exportar_gpkg(capas, ALM.ruta_local(E.id, "terreno/cuenca.gpkg"))
            kml = terreno.exportar_kml(capas, ALM.ruta_local(E.id, "terreno/cuenca.kml"))
            c1, c2, c3 = st.columns(3)
            c1.download_button("GeoPackage (QGIS)", gpkg.read_bytes(), "cuenca.gpkg", "application/geopackage+sqlite3",
                               width="stretch", icon=":material/layers:")
            c2.download_button("KML (Google Earth)", kml.read_bytes(), "cuenca.kml",
                               "application/vnd.google-earth.kml+xml", width="stretch", icon=":material/public:")
            c3.download_button("Estudio completo (ZIP)", almacen.exportar_zip(ALM, E), f"{E.nombre}.zip",
                               "application/zip", width="stretch", icon=":material/folder_zip:",
                               help="Guarda el estudio para seguirlo otro día: sube este ZIP y queda como lo dejaste.")
            ui.linea_fuentes(["minambiente_res940_2026", "igac_res471_2020"], "Formato y sistema:")

    # --------------------------------------------- Fuentes ---------------------------------------------
    with st.container(key="est_fuentes"):
        estilo.md('<p class="est-sec" role="heading" aria-level="2">Fuentes de esta etapa</p>')
        estilo.md('<p class="y2k-hint">Cada fuente lleva su marca. Prioridad: entidades ambientales, luego otras '
                  'entidades oficiales; lo que no tiene norma colombiana se declara.</p>')
        claves = sorted({c for p_ in ("terreno.area", "terreno.dem", "terreno.flujo", "terreno.punto", "terreno.cuenca",
                                      "terreno.red", "terreno.subcuencas", "terreno.comparacion", "terreno.exportar")
                         for c in pasos.paso(p_).fuentes})
        ui.bibliografia(claves)


    # Vigía: mientras haya un modelo en preparación, revisa cada segundo y recarga una sola vez cuando termina
    @st.fragment(run_every=1.0)
    def _vigia():
        claves = [c for c in (_clave_flujo("principal"), _clave_flujo("comparacion")) if c]
        pendientes = TR.pendientes(claves)
        if ss.get("_habia_pendientes") and not pendientes:
            ss._habia_pendientes = False
            st.rerun(scope="app")
        ss._habia_pendientes = pendientes


    with st.container(key="est_ocultos"):
        ui.guiones()
        _vigia()

