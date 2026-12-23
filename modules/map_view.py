import json

import folium
from branca.element import MacroElement
from jinja2 import Template
import pandas as pd
from folium.plugins import Draw, FastMarkerCluster, MarkerCluster
from shapely.geometry import shape
import geopandas as gpd
from modules.estilo import ATRIB_ESRI_NOMBRES, ATRIB_ESRI_RELIEVE, ATRIB_ESRI_SATELITE, ATRIB_NASA
from modules import idioma
from modules.calidad import clasificar_calidad
from modules.idioma import tr
from modules.ideam_downloader import codigo_de_estacion

# ===========================================================================
# MAPA 2D (Leaflet)
# ---------------------------------------------------------------------------
# El mapa "base" (capas de fondo + herramientas de dibujo + la cuenca como
# figura EDITABLE) solo cambia cuando cambia la cuenca, asi Streamlit no lo
# redibuja en cada clic. Estaciones y buffer van en una capa dinamica que se
# actualiza sin recargar el mapa (feature_group_to_add de st_folium).
# ===========================================================================

AZUL = "#1C6FD8"
NARANJA = "#FAB219"
GRIS = "#7C87A3"
# Texto secundario de las fichas (contraste AA sobre la ficha blanca) y borde claro de los pines, que se lee
# sobre el satelite (mapa base por defecto); en los mapas claros el relleno de color da el contraste
TINTA_2 = "#4F5D78"
BORDE_PIN = "#FFFFFF"
ALERTA = "#A4430F"
HALO_DUDOSA = "#FFE08A"   # halo punteado de las estaciones con altitud dudosa (claro: se lee sobre el satelite)
# Desde esta cantidad de estaciones los pines se agrupan al alejar el mapa (un departamento entero trae cientos y se
# tapan unos a otros); de cerca (ZOOM_SIN_GRUPOS) vuelven a verse todos sueltos
AGRUPAR_DESDE = 300
ZOOM_SIN_GRUPOS = 11


class CoordenadasDelMapa(MacroElement):
    """Coordenadas en el mapa, como en el visor del portal del IDEAM: la posicion del cursor (lat, lon, en el
    rincon de abajo a la izquierda) y, con un clic en un lugar vacio, un cuadro con las coordenadas de ese punto y
    un boton para copiarlas. Todo corre en el navegador: no recarga la pagina. No hace nada mientras se dibuja."""
    _template = Template("""
        {% macro script(this, kwargs) %}
        (function () {
          var mapa = {{ this._parent.get_name() }};
          var T = {{ this.textos }};
          var dibujando = false;
          var f = function (n) { return n.toFixed(5); };
          var Cursor = L.Control.extend({
            options: {position: "bottomleft"},
            onAdd: function () {
              var d = L.DomUtil.create("div", "y2k-coords");
              d.setAttribute("aria-live", "off");
              d.textContent = T.cursor;
              this._d = d; return d;
            }
          });
          var cursor = new Cursor(); cursor.addTo(mapa);
          mapa.on("mousemove", function (e) { cursor._d.textContent = f(e.latlng.lat) + ", " + f(e.latlng.lng); });
          mapa.on("mouseout", function () { cursor._d.textContent = T.cursor; });
          mapa.on("draw:drawstart", function () { dibujando = true; mapa.closePopup(); });
          mapa.on("draw:drawstop draw:created", function () { setTimeout(function () { dibujando = false; }, 0); });
          mapa.on("click", function (e) {
            if (dibujando) return;
            var texto = f(e.latlng.lat) + ", " + f(e.latlng.lng);
            var caja = L.DomUtil.create("div", "y2k-coords-popup");
            var b = L.DomUtil.create("b", "", caja); b.textContent = texto;
            var boton = L.DomUtil.create("button", "", caja);
            boton.type = "button"; boton.textContent = T.copiar;
            L.DomEvent.on(boton, "click", function (ev) {
              L.DomEvent.stop(ev);
              var listo = function () { boton.textContent = T.copiado; };
              if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(texto).then(listo, function () { copiarViejo(texto); listo(); });
              } else { copiarViejo(texto); listo(); }
            });
            L.popup({closeButton: true, autoPan: false, className: "y2k-coords-caja"})
              .setLatLng(e.latlng).setContent(caja).openOn(mapa);
          });
          function copiarViejo(t) {
            var a = document.createElement("textarea"); a.value = t; a.style.position = "fixed"; a.style.opacity = "0";
            document.body.appendChild(a); a.select();
            try { document.execCommand("copy"); } catch (x) {}
            document.body.removeChild(a);
          }
        })();
        {% endmacro %}
    """)

    def __init__(self):
        super().__init__()
        self._name = "CoordenadasDelMapa"
        self.textos = json.dumps({"cursor": tr("Lat, lon: mueve el cursor"), "copiar": tr("Copiar"),
                                  "copiado": tr("Copiado")}, ensure_ascii=False)


def capas_base(m):
    """Mapas base del descargador (menu «Mapa base»): satélite con nombres (el que arranca visible), satélite, relieve,
    calles y luces nocturnas. Los usan el mapa del descargador y el del estudio hidrológico."""
    # Mapas base sin clave (CARTO ahora exige API key y muestra una marca de agua)
    esri = "https://server.arcgisonline.com/ArcGIS/rest/services/{}/MapServer/tile/{{z}}/{{y}}/{{x}}"
    # "Satelite con nombres" arranca visible: la imagen con los rotulos de lugares y limites de Esri encima (las dos
    # capas van juntas en un grupo, que el control de capas trata como un solo mapa base). Los demas se eligen en el
    # menu "Mapa base" de la capsula de herramientas
    con_nombres = folium.FeatureGroup(name="Satélite con nombres", overlay=False, control=True)
    folium.TileLayer(tiles=esri.format("World_Imagery"), attr=ATRIB_ESRI_SATELITE).add_to(con_nombres)
    folium.TileLayer(tiles=esri.format("Reference/World_Boundaries_and_Places"), attr=ATRIB_ESRI_NOMBRES,
                     max_native_zoom=19).add_to(con_nombres)
    con_nombres.add_to(m)
    folium.TileLayer(tiles=esri.format("World_Imagery"), attr=ATRIB_ESRI_SATELITE, name="Satélite",
                     show=False).add_to(m)
    folium.TileLayer(tiles=esri.format("World_Topo_Map"), attr=ATRIB_ESRI_RELIEVE, name="Relieve",
                     show=False).add_to(m)
    folium.TileLayer("OpenStreetMap", name="Calles", show=False).add_to(m)
    # Luces nocturnas de la NASA (VIIRS Black Marble 2016): solo trae detalle hasta el nivel 8,
    # de cerca se ve borroso pero muestra bien los pueblos y ciudades iluminados
    folium.TileLayer(
        tiles="https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/VIIRS_Black_Marble/default/2016-01-01/"
              "GoogleMapsCompatible_Level8/{z}/{y}/{x}.png",
        attr=ATRIB_NASA, name="Satélite de noche", show=False, max_native_zoom=8, max_zoom=19,
    ).add_to(m)


def estilo_del_mapa(m):
    """Créditos en una línea, coordenadas del cursor y grupos del catálogo en un solo color neutro."""
    # Creditos de las capas: una linea chica en el borde (el texto completo va al final del panel)
    m.get_root().header.add_child(folium.Element(
        "<style>.leaflet-control-attribution{font:10px/1.4 Figtree,system-ui,sans-serif !important;"
        "white-space:nowrap;max-width:75%;overflow:hidden;text-overflow:ellipsis}"
        # Grupos del catalogo nacional en un solo color neutro: el verde, amarillo y naranja de Leaflet son los
        # mismos que despues significan cobertura alta, media y baja, y un grupo verde parecia "buena cobertura"
        ".marker-cluster-small,.marker-cluster-medium,.marker-cluster-large{background:rgba(28,111,216,.28) !important}"
        ".y2k-coords{font:11px/1.4 Figtree,system-ui,sans-serif;background:rgba(255,255,255,.82);color:#0B1324;"
        "padding:1px 6px;border-radius:4px;margin:0 6px 4px;font-variant-numeric:tabular-nums;pointer-events:none}"
        "@media (hover:none){.y2k-coords{display:none}}"   # en el celular no hay cursor: se usa el clic
        ".y2k-coords-popup{font:12px/1.5 Figtree,system-ui,sans-serif;color:#0B1324;display:flex;gap:8px;align-items:center}"
        ".y2k-coords-popup button{font:600 12px Figtree,system-ui,sans-serif;border:1px solid #1C6FD8;color:#1C6FD8;"
        "background:#fff;border-radius:6px;padding:2px 8px;cursor:pointer}"
        ".marker-cluster-small div,.marker-cluster-medium div,.marker-cluster-large div{background:rgba(28,111,216,.86) "
        "!important;color:#fff !important;font:600 12px/30px Figtree,system-ui,sans-serif !important}</style>"))


def mapa_base(cuenca_gdf=None, tema="claro"):
    """Mapa base de Leaflet. Si `cuenca_gdf` cambia, el componente se reconstruye (ver app.py)."""
    if cuenca_gdf is not None and not cuenca_gdf.empty:
        minx, miny, maxx, maxy = cuenca_gdf.total_bounds
        centro, zoom = [(miny + maxy) / 2, (minx + maxx) / 2], 11
    else:
        centro, zoom = [4.6, -74.1], 6

    # Sin control de zoom de Leaflet: el zoom, las capas y el dibujo se manejan desde la capsula de herramientas
    # de la pagina (estilo.herramientas_2d), que pulsa estos controles ocultos. La escala la pone el guion de la
    # interfaz (recursos/ui.js, vigilar2d) junto a los creditos
    m = folium.Map(location=centro, zoom_start=zoom, tiles=None, prefer_canvas=True, zoom_control=False)
    capas_base(m)

    # La cuenca va dentro del grupo de dibujo: asi se pueden mover sus esquinas ("Ajustar las esquinas")
    editables = folium.FeatureGroup(name="Cuenca")
    if cuenca_gdf is not None:
        for geom in cuenca_gdf.geometry:
            for parte in getattr(geom, "geoms", [geom]):
                if parte.geom_type == "Polygon":
                    folium.Polygon(
                        locations=[(lat, lon) for lon, lat in parte.exterior.coords],
                        color=AZUL, weight=3, fill=True, fill_color=AZUL, fill_opacity=0.12,
                    ).add_to(editables)
    editables.add_to(m)

    estilo = {"color": AZUL, "weight": 3, "fillColor": AZUL, "fillOpacity": 0.12}
    Draw(
        feature_group=editables,
        position="topright",   # oculta; sus acciones ("Guardar", "Cancelar") salen junto a la capsula
        draw_options={
            "polyline": False, "circle": False, "circlemarker": False, "marker": False, "polygon": False,
            "rectangle": {"shapeOptions": estilo},
        },
        edit_options={"edit": True, "remove": True},
        # sin esto, un clic en la cuenca abre una alerta del navegador con sus coordenadas en GeoJSON
        show_geometry_on_click=False,
    ).add_to(m)
    folium.LayerControl(position="topright", collapsed=True).add_to(m)
    CoordenadasDelMapa().add_to(m)
    estilo_del_mapa(m)
    if cuenca_gdf is not None and not cuenca_gdf.empty:
        minx, miny, maxx, maxy = cuenca_gdf.total_bounds
        m.fit_bounds([[miny, minx], [maxy, maxx]], padding=(30, 30))
    return m


def mapa_previa(geom, cuenca=None, desembocadura=None, ventana=None, puntos=None):
    """Mapa pequeno (satelite) con la geometria de un rio, laguna o embalse, para confirmar cual es en el buscador.
    Con `cuenca` (poligono WGS84) dibuja tambien la cuenca calculada del rio, y con `desembocadura` ((lon, lat)) el punto
    donde cierra; el mapa se ajusta a la cuenca. Con `ventana` ((oeste, sur, este, norte)) dibuja el rectangulo de relieve
    que se esta leyendo."""
    minx, miny, maxx, maxy = (cuenca or geom).bounds
    if ventana is not None and cuenca is None:
        minx, miny, maxx, maxy = ventana
    m = folium.Map(tiles=None, zoom_control=True, scrollWheelZoom=False, attributionControl=False)   # los creditos van en el texto del dialogo
    esri = "https://server.arcgisonline.com/ArcGIS/rest/services/{}/MapServer/tile/{{z}}/{{y}}/{{x}}"
    folium.TileLayer(tiles=esri.format("World_Imagery"), attr=ATRIB_ESRI_SATELITE).add_to(m)
    folium.TileLayer(tiles=esri.format("Reference/World_Boundaries_and_Places"), attr=ATRIB_ESRI_NOMBRES,
                     max_native_zoom=19).add_to(m)
    # Un rio real mezcla lineas (cauce sencillo) y poligonos (cauce doble): es una GeometryCollection, que folium no sabe
    # medir (KeyError: 'coordinates'). Se parte en sus piezas simples, una entidad cada una
    partes = [g for g in getattr(geom, "geoms", [geom]) for g in getattr(g, "geoms", [g])]
    folium.GeoJson({"type": "FeatureCollection",
                    "features": [{"type": "Feature", "properties": {}, "geometry": g.__geo_interface__} for g in partes]},
                   style_function=lambda _: {"color": "#2f9bff", "weight": 4, "fillOpacity": .35},
                   interactive=False).add_to(m)
    if ventana is not None:
        folium.Rectangle([[ventana[1], ventana[0]], [ventana[3], ventana[2]]], color="#ffffff", weight=2, dash_array="6 6",
                         fill=False, interactive=False).add_to(m)
    if cuenca is not None:
        folium.GeoJson(cuenca.__geo_interface__, interactive=False,
                       style_function=lambda _: {"color": "#ffb020", "weight": 3, "fillColor": "#ffb020",
                                                 "fillOpacity": .15}).add_to(m)
    if desembocadura is not None:
        folium.CircleMarker([desembocadura[1], desembocadura[0]], radius=7, color="#ffffff", weight=2, fill=True,
                            fill_color="#ff4d4d", fill_opacity=1, interactive=False).add_to(m)
    for lon, lat, color, nombre in puntos or []:         # inicio y final propuestos o marcados
        folium.CircleMarker([lat, lon], radius=8, color="#ffffff", weight=2, fill=True, fill_color=color, fill_opacity=1,
                            tooltip=nombre, interactive=True).add_to(m)
    m.fit_bounds([[miny, minx], [maxy, maxx]], padding=(20, 20), max_zoom=15)
    return m


def mapa_cuerpos_de_agua(limite, entidades):
    """Mapa (satelite) del limite de un departamento o municipio con los cuerpos de agua de dentro: los que tienen nombre
    en azul fuerte y con su nombre al pasar el cursor, los que no, mas finos y claros. Lienzo (canvas) porque pueden ser miles."""
    minx, miny, maxx, maxy = limite.bounds
    m = folium.Map(tiles=None, zoom_control=True, scrollWheelZoom=False, attributionControl=False, prefer_canvas=True)
    esri = "https://server.arcgisonline.com/ArcGIS/rest/services/{}/MapServer/tile/{{z}}/{{y}}/{{x}}"
    folium.TileLayer(tiles=esri.format("World_Imagery"), attr=ATRIB_ESRI_SATELITE).add_to(m)
    folium.TileLayer(tiles=esri.format("Reference/World_Boundaries_and_Places"), attr=ATRIB_ESRI_NOMBRES,
                     max_native_zoom=19).add_to(m)
    folium.GeoJson(limite.__geo_interface__, interactive=False,
                   style_function=lambda _: {"color": "#ffffff", "weight": 2, "dashArray": "6 5", "fillOpacity": 0}).add_to(m)

    def piezas(con_nombre):
        feats = []
        for tipo, nombre, geom in entidades:
            if (nombre is not None) != con_nombre:
                continue
            for g in (g for g in getattr(geom, "geoms", [geom]) for g in getattr(g, "geoms", [g])):
                feats.append({"type": "Feature", "properties": {"nombre": nombre or "", "tipo": tipo},
                              "geometry": g.__geo_interface__})
        return feats

    for con_nombre, color, grosor in ((False, "#8fd0ff", 1.5), (True, "#2f9bff", 3.5)):
        feats = piezas(con_nombre)
        if not feats:
            continue
        opciones = {"style_function": lambda _, c=color, w=grosor: {"color": c, "weight": w, "fillOpacity": .45}}
        if con_nombre:
            opciones["tooltip"] = folium.GeoJsonTooltip(fields=["nombre"], labels=False, sticky=True)
        else:
            opciones["interactive"] = False
        folium.GeoJson({"type": "FeatureCollection", "features": feats}, **opciones).add_to(m)
    m.fit_bounds([[miny, minx], [maxy, maxx]], padding=(10, 10))
    return m


def cuenca_desde_dibujos(dibujos):
    """GeoDataFrame con los poligonos dibujados en el mapa (None si no hay)."""
    geoms = []
    for feature in dibujos or []:
        try:
            geom = shape(feature["geometry"])
        except Exception:
            continue
        if geom.geom_type in ("Polygon", "MultiPolygon") and not geom.is_empty:
            geoms.append(geom if geom.is_valid else geom.buffer(0))
    if not geoms:
        return None
    return gpd.GeoDataFrame(geometry=geoms, crs="EPSG:4326")


def _tarjeta(row, codigo, excluida=False):
    nombre = str(row.get("nombre", codigo))
    partes = [f"<b style='font-size:13px'>{nombre}</b>",
              f"<span style='color:{TINTA_2}'>{codigo} · {_altitud_txt(row)}</span>"]
    if excluida:
        partes.append(f"<span style='color:{TINTA_2}'>{tr('Excluida de la descarga')}</span>")
    if "Porcentaje (%)" in row and pd.notna(row["Porcentaje (%)"]):
        if row.get("Serie DHIME") == "No":
            partes.append(f"<span style='color:#B42318'>{tr('Sin serie de esta variable en DHIME')}</span>")
        else:
            partes.append(tr("Cobertura estimada <b>{p} %</b> ({clase})", p=f"{row['Porcentaje (%)']:.0f}",
                             clase=tr(row.get('Clase calidad', '')).lower()))
            if row.get("Inicio serie"):
                partes.append(f"<span style='color:{TINTA_2}'>{tr('Serie')} {str(row['Inicio serie'])[:4]}–"
                              f"{str(row['Fin serie'])[:4]}</span>")
    lugar = {"cuenca": "En el área", "buffer": "En el buffer"}.get(row.get("zona"))
    if lugar:
        partes.append(f"<span style='color:{TINTA_2}'>{tr(lugar)}</span>")
    if row.get("altitud_dudosa") and row.get("terreno") is not None:
        partes.append(f"<span style='color:{ALERTA}'>"
                      + tr("⚠ Altitud dudosa: el relieve marca {m} m", m=idioma.num(row['terreno'])) + "</span>")
    return ("<div style='font-family:Figtree,sans-serif;font-size:12px;line-height:1.45;color:#0E1A2F'>"
            + "<br>".join(partes) + "</div>")


def _altitud_txt(row):
    try:
        return f"{idioma.num(float(row.get('altitud')))} m"
    except (TypeError, ValueError):
        return tr("altitud sin dato")


def _marca(marcador, pin=False):
    """Marca el marcador como estacion ("pin") para que el escaner (modules/escaner.py) lo revele.
    folium descarta los kwargs que no conoce, por eso se escribe directo en las opciones.
    OJO: no usar un panel propio para los pines: con prefer_canvas cada panel tiene su canvas del
    tamano del mapa y el de encima se come los clics del lapiz y la basurita del dibujo."""
    if pin:
        marcador.options["y2k"] = "pin"
    return marcador


def capa_dinamica(area_gdf=None, estaciones=None, seleccionada=None, catalogo=None, excluidas=()):
    """Capa que cambia sin recargar el mapa: buffer, estaciones y la seleccionada. Las `excluidas` (codigos que la
    persona quito de la descarga) se dibujan huecas y con borde punteado."""
    fg = folium.FeatureGroup(name="Estaciones")
    if area_gdf is not None:
        folium.GeoJson(
            area_gdf.__geo_interface__,
            style_function=lambda _: {"color": NARANJA, "weight": 2, "dashArray": "6 5",
                                      "fillColor": NARANJA, "fillOpacity": 0.10},
            interactive=False,
        ).add_to(fg)

    if estaciones is not None and not estaciones.empty:
        evaluadas = "Porcentaje (%)" in estaciones.columns
        # Con muchas estaciones los pines van a un agrupador; la elegida queda fuera, siempre a la vista
        grupos = None
        if len(estaciones) >= AGRUPAR_DESDE:
            grupos = MarkerCluster(name="Estaciones agrupadas", control=False, options={
                "disableClusteringAtZoom": ZOOM_SIN_GRUPOS, "maxClusterRadius": 46, "showCoverageOnHover": False,
                "spiderfyOnMaxZoom": False, "chunkedLoading": True}).add_to(fg)
        for idx, row in estaciones.iterrows():
            codigo = codigo_de_estacion(row, idx)
            pct = row["Porcentaje (%)"] if evaluadas else None
            ok = evaluadas and row.get("Serie DHIME") == "Sí" and row.get("Cantidad Probable", 0) > 0
            fuera = ok and codigo in excluidas
            color = clasificar_calidad(pct)["color"] if ok else GRIS
            es_sel = codigo == seleccionada
            destino = fg if grupos is None or es_sel else grupos
            dudosa = bool(row.get("altitud_dudosa"))
            if es_sel:
                _marca(folium.CircleMarker(location=[row.geometry.y, row.geometry.x], radius=16, color=AZUL,
                                              weight=3, fill=True, fill_color="#FFFFFF", fill_opacity=0.35)).add_to(fg)
            if fuera:
                # excluida de la descarga: hueca, con borde punteado
                marcador = folium.CircleMarker(
                    location=[row.geometry.y, row.geometry.x], radius=9 if es_sel else 6, color="#7C87A3", weight=2,
                    dash_array="3 3", fill=True, fill_color="#FFFFFF", fill_opacity=0.35,
                    tooltip=folium.Tooltip(_tarjeta(row, codigo, excluida=True), sticky=True))
            else:
                if dudosa and destino is fg:
                    # Altitud dudosa: un halo punteado oscuro alrededor del pin. Antes era un borde naranja, casi el
                    # mismo tono del relleno de la cobertura baja. No es interactivo: los clics pasan al pin
                    _marca(folium.CircleMarker(location=[row.geometry.y, row.geometry.x], radius=12, color=HALO_DUDOSA,
                                               weight=2, dash_array="2 5", fill=False, interactive=False)).add_to(fg)
                # agrupada, el halo contaria como otra estacion: la duda va en el borde del propio pin, punteado
                en_borde = dudosa and destino is not fg
                marcador = folium.CircleMarker(
                    location=[row.geometry.y, row.geometry.x],
                    radius=9 if es_sel else 7 if ok else 5,
                    color=HALO_DUDOSA if en_borde else BORDE_PIN if ok or es_sel else "#E6ECF7",   # borde claro: se lee sobre el satelite
                    weight=2.5 if es_sel or en_borde else 1.6 if ok else 1.4,
                    dash_array="3 4" if en_borde else None,
                    fill=ok or es_sel, fill_color=color, fill_opacity=0.95 if ok else 0.4,
                    tooltip=folium.Tooltip(_tarjeta(row, codigo), sticky=True))
            _marca(marcador, pin=True).add_to(destino)
    elif catalogo is not None and not catalogo.empty:
        # Sin cuenca todavia: el catalogo nacional agrupado, para ubicarse
        FastMarkerCluster(data=list(zip(catalogo.geometry.y, catalogo.geometry.x)), name="Catálogo nacional").add_to(fg)
    return fg
