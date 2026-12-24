"""Buscador de ríos, lagunas, ciénagas y embalses (hidrografía 1:100.000 del IGAC, publicada por el IDEAM).

Es el contenido del diálogo «Buscar un río» del descargador y de la herramienta del estudio hidrológico: una sola
implementación, con dos pestañas (por nombre y por departamento o municipio). Quien lo abre dice qué hacer con el
resultado pasando `al_usar(area_gdf, desembocadura)`: `area_gdf` es un GeoDataFrame en WGS84 y `desembocadura` el
punto (lon, lat) donde cierra la cuenca propia del río, o None cuando no se calculó una cuenca.
"""
import time
from html import escape

import streamlit as st
from streamlit_folium import st_folium
from streamlit_searchbox import st_searchbox

from modules import acceso, buscador_rios, cuerpos_agua, idioma, map_view, proceso_mapa
from modules.idioma import tr

ss = st.session_state


def _num(n):
    return idioma.num(n)


@st.cache_data(ttl=3600, show_spinner=False)
def _buscar_rios(texto, tipos=None, exacto=False):
    """Busqueda por nombre en la hidrografia del IDEAM (una hora en memoria: repetir la busqueda no vuelve a pedirla)."""
    return buscador_rios.buscar(texto, tipos, exacto)


def _otras_capas(texto, tipos):
    """Lagunas, cienagas y embalses (las capas lentas del IDEAM): si no responden, la busqueda sigue con lo que hay y
    se avisa que quedo incompleta."""
    try:
        return _buscar_rios(texto, tipos)
    except buscador_rios.ErrorBusqueda:
        return [], False, True


def _sugerencias(texto):
    """Opciones del buscador mientras se escribe: [(texto de la opcion, (nombre, tipo))]. La primera busca lo escrito
    tal cual (cubre lo que no este en el indice); las demas son nombres del indice, con su tipo."""
    texto = (texto or "").strip()
    if len(texto) < 2:
        return []
    literal = [(tr("Buscar «{nombre}»", nombre=texto), (texto, None))]
    return literal + [(f"{n} · {tr(buscador_rios.TIPOS[t])}", (n, t)) for n, t in buscador_rios.sugerir(texto)]


@st.cache_data(ttl=3600, show_spinner=False)
def _lista_departamentos():
    return cuerpos_agua.departamentos()


@st.cache_data(ttl=3600, show_spinner=False)
def _lista_municipios(departamento):
    return cuerpos_agua.municipios(departamento)


@st.cache_data(ttl=3600, show_spinner=False)
def _cuerpos_de_zona(departamento, municipio):
    """(limite, entidades, truncado, incompleta) de un departamento o municipio (una hora en memoria)."""
    area = cuerpos_agua.limite(departamento, municipio)
    return (area, *cuerpos_agua.cuerpos_de_agua(area))


def _rio_por_zona(al_usar):
    """Pestana «Por departamento o municipio»: todos los cuerpos de agua dentro del limite, tengan nombre o no, para
    ubicar nacimientos de rios."""
    st.html('<p class="y2k-hint">' + tr("Elige un departamento o un municipio y mira todos los cuerpos de agua de adentro, "
                                        "tengan nombre o no. Sirve para ubicar el nacimiento de un río.") + '</p>')
    try:
        deps = _lista_departamentos()
    except buscador_rios.ErrorBusqueda as e:
        st.error(str(e))
        return
    dep = st.selectbox(tr("Departamento"), deps, index=None, placeholder=tr("Elige un departamento"), key="zona_dep")
    if not dep:
        return
    try:
        mpios = _lista_municipios(dep)
    except buscador_rios.ErrorBusqueda as e:
        st.error(str(e))
        return
    opciones = [cuerpos_agua.TODOS] + [c for c, _ in mpios]
    nombres = {c: n for c, n in mpios} | {cuerpos_agua.TODOS: tr("Todo el departamento")}
    mun = st.selectbox(tr("Municipio"), opciones, format_func=nombres.get, key=f"zona_mun_{dep}")
    zona = (dep, mun)
    if ss.zona_vista != zona:
        if mun == cuerpos_agua.TODOS:
            st.caption(tr("Un departamento entero trae muchísimos tramos y tarda más: si ya sabes el municipio, elígelo."))
        if st.button(tr("Mostrar los cuerpos de agua"), type="primary", width="stretch", key="zona_mostrar",
                     icon=":material/water:"):
            ss.zona_vista = zona
            st.rerun(scope="fragment")
        return
    try:
        with st.spinner(tr("Buscando los cuerpos de agua en la hidrografía del IDEAM…")):
            area, entidades, truncado, incompleta = _cuerpos_de_zona(dep, mun)
    except buscador_rios.ErrorBusqueda as e:
        st.error(str(e))
        return
    if incompleta:
        st.warning(tr("El servicio del IDEAM no respondió del todo: puede faltar algún resultado. Vuelve a intentarlo."))
    if truncado:
        st.warning(tr("Hay más tramos de los que se pueden mostrar de una vez: se muestran los primeros. "
                      "Elige un municipio para ver todos."))
    if not entidades:
        st.info(tr("No hay cuerpos de agua dentro de esta zona en la hidrografía del IDEAM."))
        return
    cuenta = cuerpos_agua.resumen(entidades)
    partes = [f"{total:,} {tr(buscador_rios.TIPOS[t]).lower()} ({con:,} {tr('con nombre')})".replace(",", ".")
              for t, (total, con) in cuenta.items()]
    st.html(f'<p class="y2k-hint"><b>{escape(" · ".join(partes))}</b></p>')
    st_folium(map_view.mapa_cuerpos_de_agua(area, entidades), key=f"zona_mapa_{dep}_{mun}", height=320,
              use_container_width=True, returned_objects=[])
    st.html('<p class="y2k-hint">' + tr("En azul fuerte, los que tienen nombre (pasa el cursor para verlo); en azul claro, "
                                         "los que no. Hidrografía 1:100.000 del IGAC, publicada por el IDEAM.")
            + " " + tr("Mapa: Esri, Maxar, Earthstar Geographics, HERE, Garmin y OpenStreetMap.") + '</p>')
    if st.button(tr("Usar esta zona como área"), width="stretch", key="usar_zona", icon=":material/check:"):
        import geopandas as gpd
        _usar(al_usar, gpd.GeoDataFrame(geometry=[area], crs="EPSG:4326"), None)


@st.cache_resource
def _registro_cuencas():
    """Trabajos de cuenca en segundo plano (y el avance de cada uno). Viven en el servidor: si se cierra el dialogo y se
    vuelve a abrir, el calculo sigue ahi o ya esta listo."""
    from estudio import trabajos
    return {"trabajos": trabajos.Trabajos(maximo=6), "avances": {}}


def _lanzar_cuenca(clave, wkt, fin=None, incompleto=False, otros=()):
    """Arranca (o recupera) el calculo de la cuenca de un rio. Devuelve (trabajo, avance)."""
    from shapely import wkt as _wkt
    from estudio import cuenca_rio
    from estudio.terreno import ErrorTerreno
    reg = _registro_cuencas()
    t = reg["trabajos"].obtener(clave)
    if t is None or t.estado == "error":
        avance = cuenca_rio.Avance()
        reg["avances"][clave] = avance
        for vieja in list(reg["avances"])[:-6]:         # las imágenes del avance pesan: solo se guardan los últimos
            reg["avances"].pop(vieja, None)
        t = reg["trabajos"].iniciar(
            clave, lambda: cuenca_rio.cuenca_completa(_wkt.loads(wkt), avance, fin_wgs84=fin, trazo_incompleto=incompleto,
                                                 otros_tramos=[_wkt.loads(w) for w in otros]),
            lambda e: str(e) if isinstance(e, ErrorTerreno) else "No se pudo calcular la cuenca ahora. Inténtalo de nuevo "
                                                                  "en un momento.")
    return t, reg["avances"].setdefault(clave, cuenca_rio.Avance())


def _avance_de_la_cuenca(t, avance, elegido, clave):
    """Mientras el calculo corre: los pasos con su estado y el tiempo, y debajo el mapa del proceso (`proceso_mapa`),
    que muestra sobre el mapa lo que el calculo hace de verdad: teselas, relieve, hundimientos, agua, cuenca creciendo.
    Se vuelve a llamar cada segundo, pero el mapa solo recibe los eventos nuevos."""
    pasos, _, segundos = avance.instantanea()
    marca = {"pendiente": "○", "activo": "✱", "hecho": "✓"}
    filas = []
    for p in pasos:
        tiempo = f' · {p["segundos"]:.0f} s' if p["estado"] != "pendiente" and p["segundos"] >= 1 else ""
        filas.append(f'<span style="opacity:{1 if p["estado"] != "pendiente" else .5};white-space:nowrap">{marca[p["estado"]]} '
                     f'<b>{escape(tr(p["titulo"]))}</b>{tiempo}</span>')
    st.html('<div style="display:flex;flex-wrap:wrap;gap:4px 14px">' + "".join(filas) + '</div>'
            f'<p class="y2k-hint">{tr("Lleva {s} s. Puedes cerrar esta ventana: el cálculo sigue.", s=f"{segundos:.0f}")}</p>')
    proceso_mapa.mostrar(avance, elegido["geom"], key=f"proceso_{clave}")


def _decimal(x, n=1):
    """Cifra con n decimales: coma en espanol, punto en ingles (y separador de miles al reves)."""
    texto = f"{x:,.{n}f}"
    return texto if idioma.actual() == "en" else texto.replace(",", "X").replace(".", ",").replace("X", ".")


def _revisiones_cuenca(revisiones, nivel):
    """Que se vea qué revisó la herramienta de la cuenca y qué no pasó (reglas de `estudio/reglas_cuenca.py`)."""
    titulo = {"alta": "Confianza alta: pasó todas las revisiones", "revisar": "Confianza media: revisa los avisos",
              "baja": "Confianza baja: no uses esta cuenca sin revisarla"}[nivel]
    marca = {"pasa": "✓", "avisa": "!", "falla": "✗"}
    with st.expander(tr(titulo), expanded=nivel != "alta"):
        for x in revisiones:
            st.markdown(f'{marca[x["estado"]]} **{tr(x["regla"])}.** {tr(x["mensaje"])}')


def _elegir_opcion(opciones, clave):
    """Si hay más de una forma razonable de la cuenca (A es la más probable), deja elegir y devuelve la elegida."""
    if len(opciones) < 2:
        return opciones[0] if opciones else None
    etiquetas = {o["clave"]: f'{o["clave"]}. {tr(o["titulo"])} · {_decimal(o["area_km2"], 1)} km²' for o in opciones}
    por_clave = {o["clave"]: o for o in opciones}
    k = st.radio(tr("Opciones de cuenca"), list(etiquetas), format_func=etiquetas.get, key=f"opcion_cuenca_{clave}")
    st.html(f'<p class="y2k-hint">{escape(tr(por_clave[k]["detalle"]))}</p>')
    return por_clave[k]


def _marcar_extremos(r, elegido, clave, fin):
    """Inicio y final del río propuestos desde el trazo del IGAC y el relieve; la persona puede mover el final tocando el mapa y
    recalcular (hunde el cauce dibujado hasta ahí: sale como una opción más). Sin propuesta no muestra nada."""
    ext = r.get("extremos")
    if not ext:
        return
    with st.expander(tr("Marcar dónde acaba el río"), expanded=bool(fin)):
        st.html('<p class="y2k-hint">' + tr("El punto verde es dónde propongo que empieza el río y el rojo dónde acaba, "
                                              "según el trazo del IGAC y el relieve. Toca el mapa para mover el final y "
                                              "recalcula: el cauce dibujado se hunde en el relieve hasta ese punto.") + '</p>')
        puntos = [(ext["inicio"][0], ext["inicio"][1], "#2fbf71", tr("Inicio propuesto")),
                  (ext["fin"][0], ext["fin"][1], "#ff4d4d", tr("Final propuesto"))]
        pend = ss.get(f"rio_fin_pend_{clave}")
        if fin or pend:
            marca = fin or pend
            puntos.append((marca[0], marca[1], "#2f9bff", tr("Final marcado")))
        salida = st_folium(map_view.mapa_previa(elegido["geom"], puntos=puntos), key=f"rio_extremos_{clave}", height=260,
                           use_container_width=True, returned_objects=["last_clicked"])
        click = (salida or {}).get("last_clicked")
        if click and (click["lng"], click["lat"]) != tuple(pend or ()):
            ss[f"rio_fin_pend_{clave}"] = (click["lng"], click["lat"])
            st.rerun(scope="fragment")
        if pend and pend != fin:
            st.html(f'<p class="y2k-hint">{tr("Final marcado")}: {pend[1]:.4f}, {pend[0]:.4f}</p>')
            if st.button(tr("Recalcular con este final"), key=f"recalcular_fin_{clave}", icon=":material/refresh:"):
                ss[f"rio_fin_{clave}"] = pend
                st.rerun(scope="fragment")
        if fin and st.button(tr("Volver a la propuesta"), key=f"quitar_fin_{clave}", icon=":material/undo:"):
            ss.pop(f"rio_fin_{clave}", None)
            ss.pop(f"rio_fin_pend_{clave}", None)
            st.rerun(scope="fragment")


def _otros_tramos(elegido):
    """Otros tramos con el mismo nombre que el río elegido (WKT), de la misma búsqueda: el IGAC a veces parte un río."""
    try:
        cands = _buscar_rios(elegido["nombre"], ("drenaje",), True)[0]
        norm = elegido.get("norm") or buscador_rios.normalizar(elegido["nombre"])
        return tuple(c["geom"].wkt for c in cands if c.get("norm") == norm and c["geom"].wkt != elegido["geom"].wkt)
    except Exception:       # es solo un aviso extra: nunca debe impedir calcular la cuenca
        return ()


def _cuenca_del_rio_panel(elegido):
    """Bajo el mapa de un rio: boton para calcular su cuenca y, ya calculada, el area, a que zona hidrografica oficial
    pertenece y el boton para usarla como area. Devuelve (GeoDataFrame de la cuenca, desembocadura) si se pidio usarla,
    o None."""
    from shapely import wkt as _wkt
    clave = f"{buscador_rios.normalizar(elegido['nombre'])}_{elegido['centro'][0]:.4f}_{elegido['centro'][1]:.4f}"
    if ss.get("rio_cuenca_clave") != clave:
        if st.button(tr("Calcular la cuenca de este río"), width="stretch", key="calcular_cuenca_rio",
                     icon=":material/water:"):
            ss.rio_cuenca_clave = clave
            st.rerun(scope="fragment")
        st.html('<p class="y2k-hint">' + tr("Delimita con el relieve (Copernicus, 30 m) todo lo que drena hasta la "
                                              "desembocadura del río y dice a qué zona hidrográfica del IDEAM pertenece. "
                                              "Puede tardar hasta un minuto.") + '</p>')
        return None
    fin = ss.get(f"rio_fin_{clave}")                        # el final que la persona marcó (lon, lat), si lo marcó
    clave_trabajo = clave if not fin else f"{clave}_fin_{fin[0]:.4f}_{fin[1]:.4f}"
    incompleto = bool(elegido.get("incompleta"))
    if incompleto:
        clave_trabajo += "_incompleta"                      # al repetir la busqueda y llegar completa, se calcula de nuevo
    t, avance = _lanzar_cuenca(clave_trabajo, elegido["geom"].wkt, tuple(fin) if fin else None, incompleto,
                               _otros_tramos(elegido))
    if t.estado == "cargando":
        _avance_de_la_cuenca(t, avance, elegido, clave_trabajo)
        time.sleep(1)
        st.rerun(scope="fragment")
    if t.estado == "error":
        st.error(tr(t.error))
        if st.button(tr("Reintentar"), key="reintentar_cuenca_rio", icon=":material/refresh:"):
            st.rerun(scope="fragment")
        return None
    r = t.resultado
    opcion = _elegir_opcion(r.get("opciones") or [], clave)
    cuenca = _wkt.loads(opcion["poligono"] if opcion else r["poligono"])
    area_km2 = opcion["area_km2"] if opcion else r["area_km2"]
    st_folium(map_view.mapa_previa(elegido["geom"], cuenca, r["desembocadura"]), key=f"rio_cuenca_mapa_{clave}_{opcion['clave'] if opcion else 0}",
              height=300, use_container_width=True, returned_objects=[])
    st.html(f'<p class="y2k-hint"><b>{tr("Cuenca propia del río")}:</b> {_decimal(area_km2, 1)} km² · '
            f'{tr("elevación")} {_num(r["elev_min"])} – {_num(r["elev_max"])} m</p>')
    for aviso in r["avisos"]:
        st.warning(tr(aviso))
    _revisiones_cuenca(r["revisiones"], r["nivel"])
    _marcar_extremos(r, elegido, clave, fin)
    zonas = r["zonas"]
    if zonas is None:
        st.info(tr("No se pudo consultar la zonificación hidrográfica del IDEAM, pero la cuenca sí se calculó."))
    elif zonas:
        z = zonas[0]
        st.html('<p class="y2k-hint"><b>' + tr("Pertenece a") + f':</b> {escape(z["area"])} › {escape(z["zona"])} › '
                f'{escape(z["subzona"])} ({z["cod_szh"]}) · ' + tr("{p} % de la cuenca cae en esa subzona",
                                                                  p=_decimal(100 * z["fraccion_cuenca"], 0)) + '</p>')
        resto = [u for u in zonas[1:] if u["fraccion_cuenca"] >= 0.01]
        if resto:
            st.html('<p class="y2k-hint">' + tr("También toca") + ": " + "; ".join(
                f'{escape(u["subzona"])} ({_decimal(100 * u["fraccion_cuenca"], 0)} %)' for u in resto) + '</p>')
    st.html('<p class="y2k-hint">' + tr("Relieve: Copernicus GLO-30 (ESA). Zonificación hidrográfica: IDEAM, 2025. El área "
                                          "depende del modelo de elevación y de la línea del río del IGAC (1:100.000): es "
                                          "una estimación, no una cifra oficial.") + '</p>')
    if st.button(tr("Usar la cuenca como área"), type="primary", width="stretch", key="usar_cuenca_rio",
                 icon=":material/check:"):
        import geopandas as gpd
        return gpd.GeoDataFrame(geometry=[cuenca], crs="EPSG:4326"), tuple(r["desembocadura"])
    return None


def _rio_por_nombre(al_usar):
    st.html('<p class="y2k-hint">' + tr("Empieza a escribir el nombre y elige una opción. Ej.: Teusacá, Bogotá, Tota") + '</p>')
    # opciones a cada letra (sin tocar el IDEAM: salen del indice local); al elegir una se trae su geometria
    elegida = st_searchbox(_sugerencias, placeholder=tr("Nombre del río, laguna, ciénaga o embalse"),
                           key=f"rio_texto_{ss.version_rio}", rerun_scope="fragment", debounce=120)
    if not elegida:
        return
    texto, tipo = elegida
    # Lo escrito tal cual (tipo None) llega por etapas: primero los rios (lo que casi siempre se busca) y, debajo,
    # «Cargando más resultados…» mientras llegan lagunas, cienagas y embalses, que son las capas lentas del IDEAM
    clave = buscador_rios.normalizar(texto)
    completos = ss.setdefault("_rio_completos", set())
    por_etapas = tipo is None
    cargando = por_etapas and clave not in completos
    OTRAS = tuple(t for t in buscador_rios.TIPOS if t != "drenaje")
    try:
        if por_etapas:
            with st.spinner(tr("Buscando en la hidrografía del IDEAM…")):
                respuestas = [_buscar_rios(texto, ("drenaje",))]
            if not cargando:   # ya llegaron las demas capas (estan en memoria): se suman
                respuestas.append(_otras_capas(texto, OTRAS))
            candidatos, truncado, incompleta = buscador_rios.unir(texto, *respuestas)
        else:
            with st.spinner(tr("Buscando en la hidrografía del IDEAM…")):
                candidatos, truncado, incompleta = _buscar_rios(texto, (tipo,), True)
    except buscador_rios.ErrorBusqueda as e:
        st.error(str(e))
        return
    if incompleta:
        st.warning(tr("El servicio del IDEAM no respondió del todo: puede faltar algún resultado. Vuelve a intentarlo."))
    if not candidatos and not cargando:
        st.info(tr("No hay ningún río, laguna, ciénaga ni embalse con ese nombre. Prueba con menos letras o sin «río» "
                   "ni «quebrada»."))
        return
    if not candidatos:   # sin rios con ese nombre: se sigue con las demas capas
        with st.spinner(tr("Cargando más resultados…")):
            _otras_capas(texto, OTRAS)
            completos.add(clave)
        st.rerun(scope="fragment")
    if truncado:
        st.warning(tr("Hay muchas coincidencias: se muestran las {n} primeras. Escribe más del nombre para afinar.",
                      n=len(candidatos)))
    # varios con el mismo nombre (Rio Negro, Quebrada La Honda…): la lista dice cual es cual y el mapa lo confirma
    elegido = candidatos[0]
    if len(candidatos) > 1:
        elegido = st.selectbox(tr("Hay {n} coincidencias: elige la que buscas", n=len(candidatos)), candidatos,
                               format_func=buscador_rios.etiqueta, key=f"rio_sel_{ss.version_rio}_{buscador_rios.normalizar(texto)}")
    else:
        st.html(f'<p class="y2k-hint"><b>{escape(buscador_rios.etiqueta(elegido))}</b></p>')
    st_folium(map_view.mapa_previa(elegido["geom"]), key=f"rio_mapa_{ss.version_rio}_{buscador_rios.normalizar(elegido['nombre'])}_{elegido['centro'][0]:.4f}_{elegido['centro'][1]:.4f}", height=260,
              use_container_width=True, returned_objects=[])
    st.html('<p class="y2k-hint">' + (tr("Un río es una línea: el área será una franja de 100 m a cada lado. El buffer "
                                          "del panel suma las estaciones cercanas.") if elegido["es_linea"] else "")
            + (" " if elegido["es_linea"] else "")
            + tr("Hidrografía 1:100.000 del IGAC, publicada por el IDEAM. Solo una parte de los tramos tiene nombre.")
            + " " + tr("Mapa: Esri, Maxar, Earthstar Geographics, HERE, Garmin y OpenStreetMap.") + '</p>')
    de_la_cuenca = _cuenca_del_rio_panel(elegido) if elegido["tipo"] == "drenaje" and acceso.es_desarrollador() else None
    if de_la_cuenca is not None:
        _usar(al_usar, *de_la_cuenca)
    if st.button(tr("Usar este río como área") if elegido["es_linea"] else tr("Usar esta zona como área"), type="primary",
                 width="stretch", key="usar_rio", icon=":material/check:"):
        _usar(al_usar, buscador_rios.como_area(elegido), None)
    if cargando:
        with st.spinner(tr("Cargando más resultados…")):
            _otras_capas(texto, OTRAS)
            completos.add(clave)
        st.rerun(scope="fragment")



def _usar(al_usar, area, desembocadura):
    """Entrega el resultado a quien abrió el buscador y cierra el diálogo."""
    ss.version_rio += 1
    al_usar(area, desembocadura)
    st.rerun()


def contenido(al_usar):
    """Las dos pestañas del buscador. Va dentro de un diálogo (ver `dialogo`)."""
    if acceso.es_desarrollador():
        # compila el cálculo de cuencas mientras se busca el río: así «Preparar el relieve» no espera casi un minuto
        from estudio import calentar
        calentar.iniciar()
    por_nombre, por_zona = st.tabs([tr("Por nombre"), tr("Por departamento o municipio")])
    with por_nombre:
        _rio_por_nombre(al_usar)
    with por_zona:
        _rio_por_zona(al_usar)


def dialogo(al_usar, al_cerrar):
    """Abre el diálogo «Buscar un río». `al_usar(area_gdf, desembocadura)` recibe lo elegido (y debe dejar de pedir el
    diálogo); `al_cerrar()` se llama al cerrarlo con la ✕ o fuera de él."""
    @st.dialog(tr("Buscar un río, laguna o embalse"), width="medium", on_dismiss=al_cerrar)
    def _dialogo():
        contenido(al_usar)
    _dialogo()
