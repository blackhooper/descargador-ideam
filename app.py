import json
import os
import re
import threading
import time
from datetime import date

import pandas as pd
from html import escape
import streamlit as st
from streamlit_folium import st_folium
from streamlit_searchbox import st_searchbox

from modules import (buscador_rios, escaner, estilo, geo_input, geo_utils, map_view, ideam_catalog, ideam_parameters,
                     ideam_downloader, idioma, logica, mapa_huecos, tabla_consolidada, panel_estadisticas, terreno, acceso, herramientas, guion,
                     trabajo, buscador_lugares, cuerpos_agua)
from modules.calidad import CLASES_CALIDAD, filtrar_descargables, clasificar_calidad
from modules.idioma import tr

st.set_page_config(page_title="IDEAM Data Downloader" if st.query_params.get("lang") == "en" else "Descargador IDEAM",
                   page_icon="🌧️", layout="wide", initial_sidebar_state="collapsed")

# ===========================================================================
# TRES PANTALLAS SOBRE UN MISMO MAPA
#   parametros -> mapa -> descarga ("Exportacion")
# El mapa 2D va siempre en el mismo lugar del arbol de Streamlit (el escenario), asi no se vuelve a cargar al
# cambiar de pantalla: en Parametros se carga por detras mientras la persona elige que descargar.
# ===========================================================================
ss = st.session_state
# Preferencias de apariencia, rendimiento e idioma: viajan en la direccion (?tema=, ?contraste=, ?lite=, ?lang=) para
# que sobrevivan a una recarga. Sin parametro = lo que pida el equipo (tema y contraste), calidad completa y espanol.
_q = st.query_params
for clave, valor in {"paso": "parametros", "vista": "2D", "cuenca": None, "version_mapa": 0, "version_subida": 0,
                     "estacion_sel": None, "_prev_sel": {}, "consulta": None, "descarga": None, "trabajo": None,
                     "excluidas": set(), "version_lista": 0, "subida_abierta": False, "rio_abierto": False, "version_rio": 0, "zona_vista": None,
                     "saltos": 0, "vista_dev": "descargador",
                     "tema": _q.get("tema") if _q.get("tema") in estilo.TEMAS else "sistema",
                     "contraste": _q.get("contraste") if _q.get("contraste") in estilo.CONTRASTES else "sistema",
                     "lite": _q.get("lite") == "1",
                     "idioma": _q.get("lang") if _q.get("lang") in idioma.IDIOMAS else "es"}.items():
    ss.setdefault(clave, valor)
# Descarga en marcha o recien terminada de esta pestaña: si la pagina se recargo (sesion nueva), se retoma por el
# id que viaja en la direccion (?descarga=). Ver modules/trabajo.py
if ss.trabajo is None and _q.get("descarga"):
    _retomado = trabajo.buscar(_q.get("descarga"))
    if _retomado is not None:
        ss.trabajo, ss.descarga, ss.paso = _retomado, _retomado.datos, "descarga"
        ss.update(_retomado.sesion)
if (ss.paso not in ("parametros", "mapa", "descarga") or (ss.paso == "mapa" and not ss.consulta)
        or (ss.paso == "descarga" and not ss.descarga)):
    ss.paso = "parametros"
PANTALLA = {"parametros": "parametros", "mapa": "mapa", "descarga": "exportar"}[ss.paso]

# Para saber si el mapa 2D sigue montado en el navegador. Lo monta la corrida que lo dibuja (aunque luego se
# interrumpa o pida otra con st.rerun: lo enviado ya llego). Solo una corrida que TERMINA sin dibujarlo lo quita (ver
# el final del guion); una corrida interrumpida antes de llegar al mapa no lo toca, el navegador lo sigue mostrando.
# Antes se miraba solo la corrida anterior: si esa se interrumpia, el mapa se rehacia sin necesidad (y perdia el zoom)
ss._mapa_en_run_anterior = ss.get("_mapa_montado", False)
ss._mapa_en_esta_run = False



def _en_streamlit_cloud():
    """True en Streamlit Community Cloud, que pone su boton ("Manage app" o su logo) abajo a la derecha, fuera de la
    app: esa esquina se deja libre. Y2K_SELLO=1 simula ese boton para revisar la disposicion en otro servidor."""
    if os.environ.get("Y2K_SELLO") == "1" or os.getcwd().startswith("/mount/src"):
        return True
    try:
        h = st.context.headers
        return any(".streamlit.app" in (h.get(k) or "") for k in ("Host", "Origin", "X-Forwarded-Host"))
    except Exception:
        return False


estilo.aplicar(ss.tema, ss.contraste, ss.lite, sello=_en_streamlit_cloud())
# Puerta de acceso (clave de cliente o de desarrollador): con los estilos ya puestos (su tarjeta es de la misma
# familia que el resto) y antes de cualquier otra cosa; sin acceso, detiene la corrida
acceso.puerta(al_cambiar_idioma=estilo._cambiar_idioma)
estilo.guiones_globales(PANTALLA)
# Guion que colorea el relieve en la textura "Altura": se instala desde el arranque de la pagina (no cuesta nada
# si no se usa) para que ya este puesto antes de que el visor 3D pida sus imagenes
with st.container(key="y2k_hipso"):
    guion.inyectar(terreno.HIPSOMETRICO)
# Aqui (arriba, sin alto) se pone despues el CSS que tapa el visor 3D mientras arranca la secuencia de entrada
velo_3d = st.container(key="y2k_velo")
PALETA = estilo.paleta(ss.tema)
# Ajustes (arriba a la derecha, en todas las pantallas). Durante una descarga se bloquean, para no rehacer la
# pantalla (y el mapa de fondo) mientras se dibuja el avance
estilo.ajustes(bloqueado=ss.paso == "descarga" and ss.trabajo is not None and ss.trabajo.estado == "en_curso")

if acceso.es_desarrollador() and ss.vista_dev == "herramientas":
    herramientas.pantalla()
    st.stop()

if not all(ideam_downloader.credenciales_ideam()):
    st.error(tr("Faltan el usuario y la clave del portal DHIME del IDEAM. En tu computador van en "
                "`.streamlit/secrets.toml`; en Streamlit Cloud, en Settings → Secrets de la app, así:")
             + "\n\n```toml\n[ideam]\nusuario = \"...\"\nclave = \"...\"\n```")
    st.stop()

catalogo = ideam_catalog.load_ideam_catalog_enriquecido()
# El mapa vive aqui, en la misma posicion en las tres pantallas (no mover esta linea por debajo de nada condicional)
escenario = st.container(key="y2k_escenario")
# Los huecos de las tres pantallas van siempre, en este orden (vacios los de las otras pantallas). Asi cada uno
# conserva su lugar en la pagina: al cambiar de pantalla, lo de la anterior no aparece dentro de la nueva mientras
# Streamlit termina la corrida (y el CSS lo oculta enseguida por su clave). Lo condicional va despues de todos.
hueco_inicio = st.container(key="y2k_inicio")
hueco_panel = st.container(key="y2k_panel")
hueco_abrir = st.container(key="y2k_abrir")
hueco_herr = st.container(key="y2k_herr")
hueco_filtro = st.container(key="y2k_filtro")
hueco_dock = st.container(key="y2k_dock", horizontal=True, gap=None)
hueco_ficha = st.container(key="y2k_ficha")
hueco_exportar = st.container(key="y2k_exportar")
hueco_ocultos = st.container(key="y2k_ocultos")


# ===========================================================================
# Cargas por detras: lista de parametros (al arrancar el servidor) y series de cada parametro (al elegirlo)
# ===========================================================================
@st.cache_resource(show_spinner=False)
def _iniciar_precarga_servidor():
    """La lista de parametros del IDEAM tarda unos segundos (decenas de consultas). Se pide por detras apenas arranca
    el servidor; mientras tanto la pantalla de Parametros muestra su desplegable en gris.
    Devuelve el estado compartido: {"listo": bool, "error": str | None}."""
    estado = {"listo": False, "error": None}

    def trabajo():
        try:
            ideam_parameters.obtener_catalogo_parametros()
        except Exception as e:  # sin red o IDEAM caido: se ofrece reintentar
            estado["error"] = str(e)
        finally:
            estado["listo"] = True

    threading.Thread(target=trabajo, daemon=True, name="precarga-ideam").start()
    return estado


@st.cache_resource(show_spinner=False)
def _registro_series():
    return {"candado": threading.Lock(), "estado": {}}


def _precargar_series(etiqueta):
    """Pide por detras que estaciones tienen la serie `etiqueta` (lo que necesita el mapa para evaluar). Compartido
    entre sesiones; si fallo, se reintenta a los 30 s. Devuelve {"listo": bool, "error": str | None}."""
    reg = _registro_series()
    with reg["candado"]:
        e = reg["estado"].get(etiqueta)
        vigente = e and (not e["listo"] or (e["error"] is None and time.time() - e["t"] < 6 * 3600 - 120)
                         or (e["error"] and time.time() - e["t"] < 30))
        if vigente:
            return e
        e = {"listo": False, "error": None, "t": time.time()}
        reg["estado"][etiqueta] = e

    def trabajo():
        try:
            ideam_downloader.obtener_series_disponibles(etiqueta)
        except Exception as ex:
            e["error"] = str(ex)
        finally:
            e["listo"] = True

    threading.Thread(target=trabajo, daemon=True, name=f"series-{etiqueta}").start()
    return e


def _reintentar_catalogo():
    _iniciar_precarga_servidor.clear()
    ideam_parameters.limpiar_catalogo()


_precarga = _iniciar_precarga_servidor()

# Condiciones de uso de los datos (terminos del portal DHIME)
# Maximo de estaciones que se evaluan a la vez en el mapa (el departamento con mas estaciones tiene unas 900)
MAX_ESTACIONES_ZONA = 1500

TEXTO_LEGAL = tr("Los datos provienen del IDEAM y su descarga está autorizada para uso personal, privado y no "
               "comercial. No pueden comercializarse ni venderse. Todo trabajo que los utilice debe citar la "
               "fuente (el ZIP incluye la cita en CITACION.txt). El IDEAM no se hace responsable del uso de los "
               "datos ni de las interpretaciones o inferencias derivadas de ellos. Esta es una herramienta "
               "independiente, no oficial del IDEAM.")


# ===========================================================================
# Utilidades
# ===========================================================================
def _num(n):
    return idioma.num(n)


def _frecuencia_txt(frecuencia):
    """Frecuencia para una frase ("frecuencia diaria", "frecuencia cada 10 minutos")."""
    f = re.sub(r"^0(\d)", r"\1", frecuencia.lower())
    return tr({"diario": "diaria", "horario": "horaria"}.get(f, f))


def _desplegable(titulo, opciones, clave, espera, defecto=0, punto=None, buscar=None):
    """Desplegable con su etiqueta visible; devuelve el valor elegido. opciones: {valor: texto}. Sin opciones
    (mientras carga la lista del IDEAM o si fallo) va en gris y no se puede abrir, con otra clave: asi el de verdad
    nace con su valor por defecto. defecto=None: empieza sin nada elegido (con `buscar` como texto)."""
    buscar = buscar or tr("Escribe para buscar")
    estilo.etiqueta(titulo, punto=punto)
    if not opciones:
        st.selectbox(titulo, [], index=None, key=f"espera_{logica.clave_widget(titulo)}", label_visibility="collapsed",
                     disabled=True, placeholder=espera)
        return None
    return st.selectbox(titulo, list(opciones), index=defecto, key=clave, label_visibility="collapsed",
                        format_func=lambda v: opciones.get(v, v), placeholder=buscar,
                        persist_state="session")


def _vigente(clave, opciones, multiple=False):
    """Olvida lo elegido en un campo si ya no esta entre sus opciones (otra serie u otro departamento)."""
    valor = ss.get(clave)
    if multiple and valor:
        ss[clave] = [v for v in valor if v in opciones]
    elif not multiple and valor is not None and valor not in opciones:
        del ss[clave]


def _filtro_ubicacion(etiqueta, cargada):
    """Desplegable «Filtrar por ubicación» de Parametros (como «Datos Estación» de la pagina del IDEAM):
    departamento, municipio y estaciones de la serie elegida. Es otra forma de elegir las estaciones y reemplaza al
    area del mapa. Va cerrado para no llenar la tarjeta (abierto si ya hay un filtro). Devuelve el filtro
    ({"codigos", "texto"}) o None si no se eligio departamento. `cargada`: las estaciones de la serie ya llegaron."""
    series = ideam_downloader.obtener_series_disponibles(etiqueta) if cargada else {}
    deps = ideam_parameters.departamentos_de(series)
    _vigente("ubic_dep", deps)
    with st.container(key="y2k_ubicacion"), st.expander(tr("Filtrar por ubicación · opcional"), icon=":material/location_on:",
                                                        expanded=ss.get("ubic_dep") is not None):
        # sin departamento no hay filtro (la × del campo lo quita): se olvidan tambien municipio y estaciones
        dep = _desplegable(tr("Departamento"), deps, "ubic_dep", tr("Departamento"), defecto=None,
                           buscar=tr("Elige un departamento"))
        if dep is None:
            ss.pop("ubic_mun", None)
            ss.pop("ubic_est", None)
            return None
        municipios = ideam_parameters.municipios_de(series, dep)
        _vigente("ubic_mun", municipios)
        mun = _desplegable(tr("Municipio"), municipios, "ubic_mun", tr("Municipio"))
        estaciones = ideam_parameters.estaciones_de(series, dep, mun)
        _vigente("ubic_est", estaciones, multiple=True)
        estilo.etiqueta(tr("Estaciones"))
        elegidas = st.multiselect(tr("Estaciones"), list(estaciones), key="ubic_est", label_visibility="collapsed",
                                  format_func=lambda c: estaciones.get(c, c), persist_state="session",
                                  placeholder=tr("Todas · nombre o código"))
    return ideam_parameters.filtro_ubicacion(series, dep, mun, elegidas)


@st.cache_resource(show_spinner=False)
def _codigos_catalogo():
    """Codigo IDEAM de cada estacion del catalogo (mismo indice), para elegirlas por codigo sin recorrerlo cada vez."""
    return pd.Series(ideam_downloader.codigos_de(catalogo), index=catalogo.index)


def _estaciones_del_filtro(filtro):
    """Estaciones del catalogo elegidas por ubicacion, con zona = "filtro"."""
    zona = catalogo[_codigos_catalogo().reindex(catalogo.index).isin(set(filtro["codigos"])).values].copy()
    zona["zona"] = "filtro"
    return zona


def _encuadre(zona):
    """Centro y zoom del mapa 2D para que quepan todas las estaciones. El desfase minusculo hace que el mapa se mueva
    aunque se repita el mismo encuadre."""
    (lat, lon), zoom = logica.encuadre(zona, _es_celular())
    ss.saltos += 1
    return (lat + ss.saltos * 1e-9, lon), zoom + (ss.saltos % 2) * 1e-4


def _param_de(clave):
    """Parametro del catalogo por su clave (None si la lista no esta o ya no lo trae)."""
    try:
        catalogo_param = ideam_parameters.obtener_catalogo_parametros()
    except Exception:
        return None
    return next((p for p in catalogo_param if p["clave"] == clave), None)


def _sincronizar(fuente, valor, a_codigo):
    """Marca como seleccionada la estacion que se eligio en `fuente` (si esa fuente cambio)."""
    firma = json.dumps(valor, sort_keys=True, default=str)
    if ss._prev_sel.get(fuente) == firma:
        return False
    ss._prev_sel[fuente] = firma
    codigo = a_codigo(valor)
    if codigo:
        ss.estacion_sel = str(codigo)
        return True
    return False


def _es_celular():
    """True si la pagina se abrio desde un celular o tablet (segun el navegador)."""
    try:
        agente = st.context.headers.get("User-Agent", "")
    except Exception:
        return False
    return any(marca in agente for marca in ("Mobi", "Android", "iPhone", "iPad"))


def _revisar_altitudes(zona):
    """Compara la altitud del catalogo con el terreno real (columnas 'terreno' y 'altitud_dudosa')."""
    puntos = list(zip(zona.geometry.x, zona.geometry.y))
    # con muchas estaciones repartidas (un departamento entero) se baja el detalle del relieve en vez de pedir
    # cientos de imagenes
    z = terreno.zoom_para(puntos, 150, z_min=10)
    terreno.precargar(puntos, z)
    revision = [terreno.revisar_altitud(r.get("altitud"), lon, lat, z) for r, (lon, lat) in
                zip(zona.to_dict("records"), puntos)]
    zona["terreno"] = [t for t, _ in revision]
    zona["altitud_dudosa"] = [d for _, d in revision]


def _estaciones_3d(zona, excluidas):
    salida = []
    for idx, r in zona.iterrows():
        codigo = ideam_downloader.codigo_de_estacion(r, idx)
        # En 3D solo las que tienen serie en DHIME (salvo la seleccionada): las demas no se
        # pueden descargar y llenan el relieve de pines
        if r.get("Serie DHIME") == "No" and codigo != ss.estacion_sel:
            continue
        pct = r.get("Porcentaje (%)")
        evaluada = pct is not None and pd.notna(pct)
        tiene = bool(evaluada and r.get("Serie DHIME") == "Sí" and r.get("Cantidad Probable", 0) > 0)
        ok = tiene and codigo not in excluidas
        try:
            altitud = float(r.get("altitud"))
        except (TypeError, ValueError):
            altitud = None
        dudosa = bool(r.get("altitud_dudosa")) and r.get("terreno") is not None
        salida.append({
            "codigo": codigo,
            "nombre": str(r.get("nombre", "")),
            "lon": float(r.geometry.x), "lat": float(r.geometry.y),
            "altitud": altitud,
            "altitud_txt": f"{_num(altitud)} m" if altitud else tr("altitud sin dato"),
            "pct_txt": (f"{pct:.0f} %" + (tr(" · excluida") if tiene and not ok else "")) if evaluada else tr("sin evaluar"),
            "color": logica.hex_a_rgb(clasificar_calidad(pct)["color"]) if ok else [150, 160, 180],
            "ok": ok,
            "zona": tr({"cuenca": "En el área", "buffer": "En el buffer"}.get(r.get("zona"), "")),
            "alerta": tr("⚠ Altitud dudosa: el relieve marca {m} m", m=_num(r['terreno'])) if dudosa else "",
            "terreno": r.get("terreno"),
            "dudosa": dudosa,
        })
    return salida


# ===========================================================================
# Acciones (callbacks: corren antes del guion, asi la pantalla nueva aparece en la misma recarga)
# ===========================================================================
def _ir_mapa(clave_param, listo, filtro=None):
    if not listo:   # el navegador ya lo impide (el boton parpadea en rojo); esto es por si el guion no cargo
        return
    nueva = {"clave": ss.get(clave_param), "ini": ss.get("f_ini"), "fin": ss.get("f_fin"), "filtro": filtro}
    if nueva != ss.consulta:
        ss.excluidas = set()   # otro parametro, otro periodo u otras estaciones: las quitadas antes no aplican
    if filtro:
        # Las estaciones elegidas por ubicacion reemplazan al area: si habia una, se quita (el mapa se arma de nuevo,
        # sin el rectangulo) y el mapa se encuadra en las estaciones
        if ss.cuenca is not None:
            ss.cuenca = None
            ss.version_mapa += 1
        ss._encuadrar = True
    ss.consulta = nueva
    ss.paso = "mapa"


# Campos del filtro por ubicacion (Parametros)
UBICACION = ("ubic_dep", "ubic_mun", "ubic_est")


def _quitar_ubicacion():
    """Los tres campos del filtro por ubicacion vuelven a vacio."""
    for clave in UBICACION:
        ss.pop(clave, None)


def _quitar_filtro_mapa():
    """«Quitar filtro» del panel: vuelve al modo area (dibujar o subir un area). Tambien se vacia en Parametros."""
    if ss.consulta:
        ss.consulta = {**ss.consulta, "filtro": None}
    _quitar_ubicacion()
    ss.estacion_sel = None
    ss.excluidas = set()


def _buscar_lugar():
    """Enter en «Buscar un lugar»: busca el texto y lleva el mapa al primer resultado (si hay mas, se elige en la lista)."""
    ss.lugares, ss.lugar_error = [], False
    try:
        ss.lugares = buscador_lugares.buscar(ss.get("lugar_texto", ""))
    except buscador_lugares.ErrorBusqueda:
        ss.lugar_error = True
    ss.lugar_buscado = ss.get("lugar_texto", "").strip()
    ss.pop("lugar_sel", None)
    _ir_a_lugar(0)


def _ir_a_lugar(i):
    if i is not None and i < len(ss.get("lugares", [])):
        ss._ir_lugar = ss.lugares[i]


def _volver_parametros():
    ss.paso = "parametros"


def _borrar_cuenca():
    ss.cuenca = None
    ss.version_mapa += 1
    ss.estacion_sel = None
    ss.excluidas = set()


def _abrir_subida():
    ss.subida_abierta = True


def _cerrar_subida():
    ss.subida_abierta = False


def _abrir_rio():
    ss.rio_abierto = True


def _cerrar_rio():
    ss.rio_abierto = False


def _recargar_3d():
    """«Seguir intentando» tras un fallo del 3D: visor nuevo en el mismo modo (la camara la repone el navegador)."""
    ss.version_3d = ss.get("version_3d", 0) + 1


def _lite_reintentar():
    """«Activar Lite y reintentar»: solo cuando el usuario lo elige en un aviso de fallo."""
    estilo.poner_lite(True)
    ss.version_3d = ss.get("version_3d", 0) + 1


def _pasar_a_2d():
    ss.vista = "2D"


def _repetir_intro():
    ss._repetir_intro = True


def _poner(clave, valor):
    """Opciones del menu de capas del 3D (textura y escala): las pulsan sus botones ocultos."""
    ss[clave] = valor


def _quitar_filtro():
    ss.filtro_cob = (0, 100)


TEXTURAS = ["Satélite", "Topográfico", "Altura"]
ESCALAS = ["Rango de la zona", "Rango de Colombia"]


def _atajo_periodo(anios):
    """Atajos de periodo de Parametros: los ultimos `anios` años hasta hoy, o todo el registro (None)."""
    ss.f_ini, ss.f_fin = logica.atajo_periodo(anios)


def _lanzar_descarga(datos):
    """Arranca la descarga en su hilo y deja su id en la direccion, para retomarla si la pagina se recarga."""
    trabajo.olvidar(ss.trabajo)
    ss.trabajo = trabajo.Trabajo(datos, {k: ss.get(k) for k in ("consulta", "cuenca", "excluidas")}).iniciar()
    st.query_params["descarga"] = ss.trabajo.id


def _preparar(datos):
    ss.descarga = datos
    ss.pop("nombre_zip", None)  # cada descarga nueva arranca con su nombre sugerido
    _lanzar_descarga(datos)
    ss.paso = "descarga"


def _detener():
    ss.trabajo.detener.set()


def _reintentar_descarga():
    _lanzar_descarga(ss.descarga)


def _volver_mapa():
    ss.paso = "mapa"


def _nueva_consulta():
    _borrar_cuenca()
    trabajo.olvidar(ss.trabajo)
    st.query_params.pop("descarga", None)
    ss.descarga = None
    ss.trabajo = None
    ss.paso = "parametros"


def _vigia(pendiente):
    """Mientras algo carga por detras, este fragmento revisa cada segundo y, al terminar, recarga la pagina una vez."""
    @st.fragment(run_every=1.0)
    def _vigilar():
        if not pendiente():
            st.rerun()
    _vigilar()


# ===========================================================================
# Mapa 2D (escenario): el mismo en las tres pantallas
# ===========================================================================
def _capa_catalogo():
    """Capa del catalogo nacional agrupado (sin area marcada). Se arma de nuevo en cada corrida: folium no deja
    volver a dibujar el mismo objeto (el agrupador quedaria sin definir)."""
    return map_view.capa_dinamica(catalogo=catalogo)


def mapa_2d(capa, centro=None, zoom=None):
    """Mapa base de Leaflet a pantalla completa. El mapa base solo lleva la cuenca cuando se monta de cero (archivo,
    vuelta del 3D, "Borrar"). Un rectangulo recien dibujado ya vive en el navegador: meterlo al mapa base cambiaria
    el componente y Streamlit lo reconstruiria (pantalla en blanco y salto de zoom). Estaciones y buffer van aparte."""
    viva = ss._mapa_en_run_anterior and ss.get("_mapa_version") == ss.version_mapa
    if not viva:
        ss._base_cuenca = ss.cuenca
        ss._mapa_version = ss.version_mapa
    base = map_view.mapa_base(ss.get("_base_cuenca"), ss.tema)
    # El alto real lo pone el CSS (llena la ventana); 650 es solo el valor inicial del componente
    with st.container(key="y2k_mapa2d"):
        retorno = st_folium(base, key=f"mapa2d_{ss.version_mapa}", height=650, use_container_width=True,
                            feature_group_to_add=capa, center=centro, zoom=zoom,
                            returned_objects=["all_drawings", "last_object_clicked"])
    ss._mapa_en_esta_run = ss._mapa_montado = True
    return retorno


def mapa_de_fondo(nuevo_permitido=True):
    """Mapa detras de Parametros y Exportacion: el de la pantalla del mapa, quieto y velado. Si no estaba montado y
    `nuevo_permitido` es False (durante una descarga), no se monta: al cargar podria recargar la pagina."""
    if not nuevo_permitido and not (ss._mapa_en_run_anterior and ss.get("_mapa_version") == ss.version_mapa):
        return
    args = ss.get("_capa_args")
    hay_zona = ss.cuenca is not None or bool((ss.consulta or {}).get("filtro"))
    capa = map_view.capa_dinamica(*args) if hay_zona and args is not None else _capa_catalogo()
    with escenario:
        mapa_2d(capa)


# ===========================================================================
# PANTALLA 1: PARAMETROS
# ===========================================================================
def pantalla_parametros():
    mapa_de_fondo()
    pendientes = []
    with hueco_inicio:
        # la tarjeta de vidrio no se desplaza: lo hace este cuerpo (asi el brillo y el canto de luz quedan fijos)
        cuerpo = st.container(key="y2k_inicio_cuerpo")
    with cuerpo:
        estilo.cabecera_inicio()
        # Serie de tiempo y frecuencia, como en la pagina del IDEAM
        serie = st.segmented_control(
            tr("Serie de tiempo y frecuencia"), ["Estándar", "Especial"], default="Estándar", key="serie", required=True,
            width="stretch", persist_state="session", format_func=tr,
            help=tr("**Estándar:** se elige la variable y luego el parámetro (series diarias, mensuales, anuales, horarias "
                 "y de alta frecuencia).\n\n**Especial:** se elige la frecuencia (decadal o multianual), la variable y "
                 "el parámetro con su cálculo: suma, máximo, mínimo o promedio de cada década, o el mínimo, la media y "
                 "el máximo de cada mes en todo el periodo."))
        especial = serie == "Especial"

        # Lista de variables del IDEAM: los desplegables quedan en gris hasta que carga (el punto se enciende)
        estado_cat = "cargando" if not _precarga["listo"] else ("error" if _precarga["error"] else "listo")
        catalogo_param = []
        if estado_cat == "listo":
            try:
                catalogo_param = ideam_parameters.obtener_catalogo_parametros()
            except Exception as e:
                estado_cat, _precarga["error"] = "error", str(e)
        if estado_cat == "cargando":
            pendientes.append(lambda: not _precarga["listo"])
        vacio = tr("No disponible") if estado_cat == "error" else None
        cargada = estado_cat == "listo"

        # Como en la pagina: [Frecuencia (solo Especial)] -> Variable -> Parametro, cada uno con su lista
        frecuencia = None
        if especial:
            frecuencias = ideam_parameters.frecuencias_especiales(catalogo_param)
            frecuencia = _desplegable(tr("Frecuencia"), {f: tr(f) for f in frecuencias}, "frec_especial",
                                      vacio or (tr("No disponible por ahora") if cargada else tr("Frecuencia")))
        sufijo = f"esp_{frecuencia}" if especial else "est"
        variables = ideam_parameters.variables_de(catalogo_param, especial, frecuencia)
        variable = _desplegable(tr("Variable"), variables, f"var_{sufijo}",
                                vacio or (tr("Sin variables") if cargada else tr("Variable")),
                                defecto=logica.por_defecto(variables, "PRECIPITACION"), punto=estado_cat)
        # «Listado abreviado» de la pagina del IDEAM (los parametros mas consultados): solo en la serie estandar y si
        # la variable tiene una lista mas corta que la completa
        abreviado = False
        if variable and not especial and ideam_parameters.tiene_listado_abreviado(catalogo_param, variable):
            abreviado = st.segmented_control(
                tr("Lista de parámetros"), ["Completa", "Abreviada"], default="Completa", key="lista_param",
                required=True, width="stretch", persist_state="session", format_func=tr,
                help=tr("**Abreviada:** solo los parámetros más consultados, como el «Listado abreviado» de la página "
                        "del IDEAM.")) == "Abreviada"
        params = ideam_parameters.parametros_de(catalogo_param, variable, especial, frecuencia, abreviado) if variable else {}
        clave_param = f"par_{sufijo}_{logica.clave_widget(variable)}"
        _vigente(clave_param, params)
        clave = _desplegable(tr("Parámetro"), {c: p["nombre"] for c, p in params.items()}, clave_param,
                             vacio or (tr("Sin parámetros") if cargada else tr("Parámetro")), defecto=logica.por_defecto(params, "PRECIPITACION|PTPM_CON"))
        param = params.get(clave) if clave else None
        if estado_cat == "error":
            st.error(f"{tr('No se pudo cargar la lista de variables del IDEAM.')} {tr(_precarga['error'] or '')}".strip(),
                     icon=":material/cloud_off:")
            st.button(tr("Reintentar"), key="reintentar_catalogo", icon=":material/replay:", on_click=_reintentar_catalogo)
        if param and param.get("avanzado"):
            estilo.aviso(tr("Serie de alta frecuencia: un mes por consulta."),
                         tr("El IDEAM entrega estas series de a un mes por consulta: diez años son 120 consultas por "
                            "estación. Conviene usar periodos cortos y pocas estaciones."), tono="info")

        c1, c2 = st.container(key="y2k_fechas").columns(2, gap="small")   # en una fila tambien en el celular
        with c1:
            estilo.etiqueta(tr("Desde"))
            fecha_ini = st.date_input(tr("Desde"), date(2000, 1, 1), min_value=date(1920, 1, 1), max_value=date.today(),
                                      key="f_ini", format="DD/MM/YYYY", label_visibility="collapsed", persist_state="session")
        with c2:
            estilo.etiqueta(tr("Hasta"))
            fecha_fin = st.date_input(tr("Hasta"), date(2020, 12, 31), min_value=date(1920, 1, 1), max_value=date.today(),
                                      key="f_fin", format="DD/MM/YYYY", label_visibility="collapsed", persist_state="session")
        # Atajos de periodo: antes siempre habia que escribir las dos fechas
        with st.container(key="y2k_atajos", horizontal=True):
            st.button(tr("Últimos 10 años"), key="atajo_10", on_click=_atajo_periodo, args=(10,))
            st.button(tr("Últimos 30 años"), key="atajo_30", on_click=_atajo_periodo, args=(30,))
            st.button(tr("Todo"), key="atajo_todo", on_click=_atajo_periodo, args=(None,),
                      help=tr("Desde 1920 hasta hoy"))
        fechas_ok = fecha_ini < fecha_fin
        if not fechas_ok:
            estilo.aviso(tr("La fecha inicial debe ser anterior a la final."), tono="error")
        filas = ideam_parameters.filas_estimadas(param, fecha_ini, fecha_fin) if param and fechas_ok else 0
        excede = filas > ideam_parameters.MAX_FILAS_EXCEL
        if excede:
            estilo.aviso(tr("El periodo es demasiado largo para un Excel."),
                         tr("Con frecuencia {f}, daría hasta {n} filas por estación y Excel admite alrededor de un "
                            "millón por hoja. Acorta el periodo.", f=_frecuencia_txt(param['frecuencia']), n=_num(filas)))
        # La serie multianual no se puede partir en bloques (cada bloque daria otros minimos, medias y maximos)
        anios_max = ideam_parameters.periodo_excedido(param, fecha_ini, fecha_fin) if param and fechas_ok else None
        if anios_max:
            estilo.aviso(tr("El periodo es demasiado largo para una serie multianual."),
                         tr("El IDEAM calcula los valores multianuales de una sola vez y para esta serie acepta hasta "
                            "{n} años por consulta. Acorta el periodo.", n=_num(anios_max)))

        # Estaciones con la serie elegida: se piden por detras mientras la persona termina de elegir. El boton es
        # siempre azul: si se pulsa antes de que todo este listo no avanza y parpadea en rojo (lo hace el navegador,
        # que sabe ademas si el mapa ya cargo); la unica senal de la carga es el punto de "Variable"
        series = _precargar_series(param["etiqueta"]) if param else None
        if series and not series["listo"]:
            pendientes.append(lambda s=series: not s["listo"])
        # Otra forma de elegir las estaciones (departamento, municipio, estaciones), en un desplegable al final
        filtro = _filtro_ubicacion(param["etiqueta"], bool(series and series["listo"] and not series["error"])) \
            if param else None
        listo = bool(param and fechas_ok and not excede and not anios_max and series and series["listo"])
        estilo.marca_listo(listo)
        n_filtro = len(filtro["codigos"]) if filtro else 0
        st.button(tr("Ver {n} {estaciones} en el mapa", n=n_filtro,
                     estaciones=tr("estaciones") if n_filtro != 1 else tr("estación")) if filtro
                  else tr("Seleccionar área en el mapa"), type="primary", key="ir_mapa", icon=":material/arrow_forward:",
                  icon_position="right", width="stretch", on_click=_ir_mapa, args=(clave_param, listo, filtro))
        estilo.pie_inicio(TEXTO_LEGAL)
    with hueco_ocultos:
        if pendientes:
            _vigia(lambda: any(p() for p in pendientes))


# ===========================================================================
# PANTALLA 2: MAPA
# ===========================================================================
@st.dialog(tr("Subir el contorno del área"), width="medium", on_dismiss=_cerrar_subida)
def dialogo_subida():
    st.html('<p class="y2k-hint">' + tr("SHP (en ZIP o suelto), GeoJSON, KML, KMZ o GPKG. Si el archivo no trae "
                                         "sistema de coordenadas, te avisaremos.") + '</p>')
    # la clave cambia al usar el archivo: asi el cargador queda vacio para la siguiente vez
    archivos = st.file_uploader(tr("Archivo del área"), type=geo_input.EXTENSIONES_ACEPTADAS, accept_multiple_files=True,
                                label_visibility="collapsed", key=f"subida_{ss.version_subida}")
    if not archivos:
        return
    gdf_raw = geo_input.load_vector_file(archivos)
    if gdf_raw is None:
        return
    valido, mensaje = geo_utils.validate_geometry(gdf_raw)
    if not valido:
        st.error(tr(mensaje))
        return
    try:
        gdf = geo_utils.reproject_to_epsg4326(gdf_raw)
    except ValueError as e:
        st.error(tr(str(e)))
        return
    poligonos = gdf[gdf.geom_type.isin(["Polygon", "MultiPolygon"])]
    if poligonos.empty:
        st.error(tr("El archivo solo tiene puntos o líneas. Sube el contorno (polígono) del área."))
        return
    if mensaje != "Geometría válida.":
        st.warning(tr(mensaje))
    st.success(tr("Archivo válido: {n} {poligonos}.", n=len(poligonos),
                  poligonos=tr("polígonos") if len(poligonos) != 1 else tr("polígono")))
    if st.button(tr("Usar esta área"), type="primary", width="stretch", key="usar_subida", icon=":material/check:"):
        ss.cuenca = poligonos[["geometry"]].reset_index(drop=True)
        _quitar_filtro_mapa()   # un area reemplaza a las estaciones elegidas por ubicacion
        ss.version_mapa += 1
        ss.version_subida += 1
        ss.estacion_sel = None
        ss.excluidas = set()
        ss.subida_abierta = False
        st.rerun()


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


def _rio_por_zona():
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
        ss.cuenca = gpd.GeoDataFrame(geometry=[area], crs="EPSG:4326")
        _quitar_filtro_mapa()
        ss.version_mapa += 1
        ss.estacion_sel = None
        ss.excluidas = set()
        ss.rio_abierto = False
        st.rerun()


@st.cache_resource
def _registro_cuencas():
    """Trabajos de cuenca en segundo plano (y el avance de cada uno). Viven en el servidor: si se cierra el dialogo y se
    vuelve a abrir, el calculo sigue ahi o ya esta listo."""
    from estudio import trabajos
    return {"trabajos": trabajos.Trabajos(maximo=6), "avances": {}}


def _lanzar_cuenca(clave, wkt):
    """Arranca (o recupera) el calculo de la cuenca de un rio. Devuelve (trabajo, avance)."""
    from shapely import wkt as _wkt
    from estudio import cuenca_rio
    from estudio.terreno import ErrorTerreno
    reg = _registro_cuencas()
    t = reg["trabajos"].obtener(clave)
    if t is None or t.estado == "error":
        avance = cuenca_rio.Avance()
        reg["avances"][clave] = avance
        t = reg["trabajos"].iniciar(
            clave, lambda: cuenca_rio.cuenca_completa(_wkt.loads(wkt), avance),
            lambda e: str(e) if isinstance(e, ErrorTerreno) else "No se pudo calcular la cuenca ahora. Inténtalo de nuevo "
                                                                  "en un momento.")
    return t, reg["avances"].setdefault(clave, cuenca_rio.Avance())


def _avance_de_la_cuenca(t, avance, elegido):
    """Mientras el calculo corre: los pasos con su detalle (que se descarga y de donde), el tiempo y un mapa que va
    mostrando la ventana de relieve, la desembocadura y la cuenca apenas existen. Vuelve a dibujar cada segundo."""
    from shapely import wkt as _wkt
    pasos, datos, segundos = avance.instantanea()
    marca = {"pendiente": "○", "activo": "✱", "hecho": "✓"}
    filas = []
    for p in pasos:
        detalle = (f'<br><span class="y2k-hint">{escape(tr(p["detalle"]))}</span>' if p["estado"] == "activo" and p["detalle"] else "")
        tiempo = f' · {p["segundos"]:.0f} s' if p["estado"] != "pendiente" and p["segundos"] >= 1 else ""
        filas.append(f'<div style="opacity:{1 if p["estado"] != "pendiente" else .55}">{marca[p["estado"]]} '
                     f'<b>{escape(tr(p["titulo"]))}</b>{tiempo}{detalle}</div>')
    st.html('<div>' + "".join(filas) + f'<p class="y2k-hint">{tr("Lleva {s} s. Puedes cerrar esta ventana: el cálculo sigue.", s=f"{segundos:.0f}")}</p></div>')
    cuenca, ventana = datos.get("poligono"), datos.get("ventana")
    st_folium(map_view.mapa_previa(elegido["geom"], cuenca, datos.get("desembocadura"), ventana),
              key=f"rio_avance_mapa_{len(datos)}_{bool(cuenca)}_{round(sum(ventana), 4) if ventana else 0}", height=260,
              use_container_width=True, returned_objects=[])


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


def _cuenca_del_rio_panel(elegido):
    """Bajo el mapa de un rio: boton para calcular su cuenca y, ya calculada, el area, a que zona hidrografica oficial
    pertenece y el boton para usarla como area. Devuelve el GeoDataFrame de la cuenca si se pidio usarla, o None."""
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
    t, avance = _lanzar_cuenca(clave, elegido["geom"].wkt)
    if t.estado == "cargando":
        _avance_de_la_cuenca(t, avance, elegido)
        time.sleep(1)
        st.rerun(scope="fragment")
    if t.estado == "error":
        st.error(tr(t.error))
        if st.button(tr("Reintentar"), key="reintentar_cuenca_rio", icon=":material/refresh:"):
            st.rerun(scope="fragment")
        return None
    r = t.resultado
    cuenca = _wkt.loads(r["poligono"])
    st_folium(map_view.mapa_previa(elegido["geom"], cuenca, r["desembocadura"]), key=f"rio_cuenca_mapa_{clave}",
              height=300, use_container_width=True, returned_objects=[])
    st.html(f'<p class="y2k-hint"><b>{tr("Cuenca propia del río")}:</b> {_decimal(r["area_km2"], 1)} km² · '
            f'{tr("elevación")} {_num(r["elev_min"])} – {_num(r["elev_max"])} m</p>')
    for aviso in r["avisos"]:
        st.warning(tr(aviso))
    _revisiones_cuenca(r["revisiones"], r["nivel"])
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
        return gpd.GeoDataFrame(geometry=[cuenca], crs="EPSG:4326")
    return None


@st.dialog(tr("Buscar un río, laguna o embalse"), width="medium", on_dismiss=_cerrar_rio)
def dialogo_rio():
    por_nombre, por_zona = st.tabs([tr("Por nombre"), tr("Por departamento o municipio")])
    with por_nombre:
        _rio_por_nombre()
    with por_zona:
        _rio_por_zona()


def _rio_por_nombre():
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
    if de_la_cuenca is not None or st.button(
            tr("Usar este río como área") if elegido["es_linea"] else tr("Usar esta zona como área"), type="primary",
            width="stretch", key="usar_rio", icon=":material/check:"):
        ss.cuenca = de_la_cuenca if de_la_cuenca is not None else buscador_rios.como_area(elegido)
        _quitar_filtro_mapa()   # un area reemplaza a las estaciones elegidas por ubicacion
        ss.version_mapa += 1
        ss.version_rio += 1
        ss.estacion_sel = None
        ss.excluidas = set()
        ss.rio_abierto = False
        st.rerun()
    if cargando:
        with st.spinner(tr("Cargando más resultados…")):
            _otras_capas(texto, OTRAS)
            completos.add(clave)
        st.rerun(scope="fragment")


def _buscador_de_lugares():
    """«Buscar un lugar» del panel: un pueblo, un rio o un sitio de Colombia; el mapa se mueve hasta alli. Sirve para
    llegar rapido a la zona antes de dibujar el area."""
    estilo.etiqueta(tr("Buscar un lugar"))
    st.text_input(tr("Buscar un lugar"), key="lugar_texto", label_visibility="collapsed", on_change=_buscar_lugar,
                  placeholder=tr("Un municipio, un río… y Enter"), icon=":material/search:")
    lugares = ss.get("lugares")
    if ss.get("lugar_error"):
        st.caption(tr("No se pudo buscar ahora. Prueba de nuevo en un momento."))
    elif lugares == [] and ss.get("lugar_buscado"):
        st.caption(tr("No encontré «{texto}» en Colombia.", texto=ss.lugar_buscado)
                   if len(ss.lugar_buscado) >= 3 else tr("Escribe al menos 3 letras."))
    elif lugares and len(lugares) > 1:
        st.selectbox(tr("Resultados"), range(len(lugares)), key="lugar_sel", label_visibility="collapsed",
                     format_func=lambda i: lugares[i]["nombre"], on_change=lambda: _ir_a_lugar(ss.lugar_sel))
    if lugares:
        st.caption(tr("Búsqueda con datos de OpenStreetMap."))


def _km_txt(valor):
    """Cifra corta en km o km²: "2", "2,5", "0,8", "1.234"."""
    if valor < 10:
        corta = f"{valor:.1f}".rstrip("0").rstrip(".")
        return corta if idioma.actual() == "en" else corta.replace(".", ",")
    return _num(valor)


def _control_buffer():
    """Buffer en una pildora pequena: al pulsarla se activa o desactiva y se cambia el ancho (de 0,5 en 0,5 km)."""
    activo = bool(ss.get("buf_on", True))
    km = float(ss.get("buf_km") or 2.0)
    with st.container(key="y2k_buffer"):
        with st.popover(f"Buffer · {_km_txt(km)} km" if activo else tr("Sin buffer"), icon=":material/radar:",
                        key="pop_buffer", help=tr("Franja alrededor del área para incluir las estaciones cercanas")):
            # sin ayuda propia: la franja ya la explica la pildora que abre este menu
            buffer_on = st.toggle(tr("Incluir estaciones cercanas"), value=True, key="buf_on", persist_state="session")
            buffer_km = st.number_input(tr("Ancho del buffer (km)"), min_value=0.5, max_value=15.0, value=2.0, step=0.5,
                                        format="%.1f", key="buf_km", disabled=not buffer_on, persist_state="session")
    return buffer_on, buffer_km


def pantalla_mapa():
    consulta = ss.consulta
    param = _param_de(consulta.get("clave"))
    if param is None:   # la lista del IDEAM no esta (servidor reiniciado o sin red): de vuelta a Parametros
        ss.paso = "parametros"
        st.rerun()
    fecha_ini, fecha_fin = consulta["ini"], consulta["fin"]
    cuenca = ss.cuenca
    # Estaciones elegidas por ubicacion en Parametros: reemplazan al area (sin rectangulo ni buffer)
    filtro = consulta.get("filtro")
    encuadrar = ss.pop("_encuadrar", False)
    vista = ss.get("vista") or "2D"   # el selector 2D/3D se dibuja abajo, en las pildoras
    excluidas = set(ss.excluidas)

    # Disposicion: el mapa ocupa la ventana (escenario). Encima flotan, en vidrio: el panel (area, buffer y calidad),
    # la capsula de herramientas, las pildoras de abajo y la ficha de la estacion elegida
    with hueco_panel:
        with st.container(key="y2k_panel_cab"):
            estilo.cabecera_panel()
        cuerpo = st.container(key="y2k_cuerpo")
    with cuerpo:
        estilo.pasos(2)
    with hueco_abrir:
        estilo.boton_abrir_panel()

    # ---------------- area y buffer ----------------
    with cuerpo:
        if filtro:
            estilo.seccion(tr("Estaciones elegidas"))
            estilo.ubicacion_elegida(filtro["texto"])
            buffer_on, buffer_km = False, 0
        else:
            area_km2 = logica.area_km2(cuenca) if cuenca is not None else None
            estilo.seccion(tr("Área de estudio"), capsula=f"≈ {_km_txt(area_km2)} km²" if area_km2 else None,
                           valor="" if cuenca is not None else tr("Sin definir"))
            estilo.acciones_area(cuenca is not None, vista)
            if vista != "3D":
                _buscador_de_lugares()
            buffer_on, buffer_km = _control_buffer()
        # la variable consultada, en corto (sin fechas): al pulsarla se vuelve a Parametros
        estilo.seccion(tr("Cobertura estimada"), chip=(
            param["variable_nombre"], f"{param['nombre']} · {logica.periodo(fecha_ini, fecha_fin)}. "
                                      + tr("Pulsa para cambiar la variable o el periodo")))
        caja_calidad = st.container()
        estilo.pie()

    # ---------------- estaciones del area + evaluacion ----------------
    ss.setdefault("filtro_cob", (0, 100))   # el deslizador del filtro toma su valor de aqui (sin valor por defecto propio)
    rango_cob = tuple(ss.filtro_cob)
    filtro_activo = rango_cob != (0, 100)
    n_zona_total = 0
    zona = area = None
    descargables = seleccion = None
    evaluada = False
    error_ideam = None
    if catalogo is not None and filtro:
        zona = _estaciones_del_filtro(filtro)
        area = logica.marco(zona) if not zona.empty else None
    elif cuenca is not None and catalogo is not None:
        area = geo_utils.create_buffer(cuenca, buffer_km if buffer_on else 0)
        zona = geo_utils.filter_stations(catalogo, area)
        union = cuenca.union_all()
        zona["zona"] = ["cuenca" if union.covers(g) else "buffer" for g in zona.geometry]
    # Tope de estaciones: un rectangulo sobre medio pais trae miles (cada una pide relieve, disponibilidad y un
    # marcador con su ficha) y deja la pagina sin responder. Por encima del tope no se evalua: se pide reducir.
    demasiadas = len(zona) if zona is not None and len(zona) > MAX_ESTACIONES_ZONA else 0
    if demasiadas:
        zona = zona.iloc[0:0].copy()
        area = None
    if zona is not None:
        if not zona.empty:
            # sin textos de carga: mientras se calcula, el escaner recorre el area en el mapa
            _revisar_altitudes(zona)
            try:
                calidad = ideam_parameters.get_metadata_availability(zona, param, fecha_ini, fecha_fin)
                for columna in ["Cantidad Probable", "Esperados", "Porcentaje (%)", "Clase calidad",
                                "Serie DHIME", "Inicio serie", "Fin serie"]:
                    zona[columna] = calidad[columna].values
                evaluada = True
            except ideam_downloader.ErrorAccesoIDEAM as e:
                error_ideam = tr(str(e))
            except Exception as e:
                error_ideam = f"{tr('No se pudo consultar el IDEAM')}: {e}"
        # Filtro de cobertura (boton de arriba a la izquierda): lo que queda fuera del rango no se ve ni se descarga
        n_zona_total = len(zona)
        if evaluada and filtro_activo:
            pct = pd.to_numeric(zona["Porcentaje (%)"], errors="coerce").fillna(0)
            zona = zona[(pct >= rango_cob[0]) & (pct <= rango_cob[1])]
        if evaluada:
            descargables = filtrar_descargables(zona, 0)
            codigos = ideam_downloader.codigos_de(descargables)
            seleccion = descargables[[c not in excluidas for c in codigos]]
    codigos_desc = (set(ideam_downloader.codigos_de(descargables))
                    if descargables is not None else set())

    # ---------------- estacion seleccionada (mapa 2D, 3D o lista) ----------------
    v = ss.get(f"mapa3d_{ss.get('version_3d', 0)}") or {}
    objetos = ((v.get("selection") or {}).get("objects") or {}).get("estaciones", [])
    cambio_sel = _sincronizar("3d", objetos, lambda o: o[0].get("codigo") if o else None)
    cambio_sel |= bool(ss.pop("_centrar", False))   # elegida en la lista del panel: el mapa va a ella
    dudosas = panel_estadisticas.tabla_dudosas(zona)
    v = ss.get("tabla_dudosas") or {}
    filas = (v.get("selection") or {}).get("rows", [])
    cambio_sel |= _sincronizar("dudosas", filas, lambda f: dudosas.iloc[f[0]]["Código"] if f and f[0] < len(dudosas) else None)
    rango = terreno.rango_terreno(area) if zona is not None and not zona.empty else None
    # Intro satelital: con el area ya confirmada (no se va a mover) se precalienta por detras, asi al pasar a 3D no hay
    # espera. No en celulares; en modo Lite tampoco se precalienta ni se reproduce (es lo mas costoso para la tarjeta
    # grafica), pero `usar_intro` no depende de Lite para que activarlo no cambie el guion de la camara
    bbox_intro, est_intro, usar_intro = None, [], False
    if zona is not None and not zona.empty and terreno.SATELITE_ACTIVO and not _es_celular():
        usar_intro = True
        bbox_intro = list((cuenca if cuenca is not None else area).total_bounds)
        est_intro = _estaciones_3d(zona, excluidas)

    # ---------------- mapa (escenario a pantalla completa) ----------------
    textura = ss.get("textura") if ss.get("textura") in TEXTURAS else "Satélite"
    escala_alt = ss.get("escala_altura") if ss.get("escala_altura") in ESCALAS else "Rango de la zona"
    repetir = False
    with escenario:
        if vista == "3D":
            if zona is None or zona.empty:
                estilo.sobre_mapa(tr("Delimita el área en la vista 2D para verla en relieve.") if cuenca is None else
                                  tr("No hay estaciones en esta zona. Activa o amplía el buffer."), "y2k-vacio")
            else:
                altura = None
                if textura == "Altura":
                    altura = (rango if (escala_alt == "Rango de la zona" and rango and rango[1] > rango[0])
                              else terreno.ALTURA_COLOMBIA)
                ligero = _es_celular() or ss.lite
                with st.container(key="y2k_visor3d"):
                    deck, orbita = terreno.construir_deck(cuenca, area if buffer_on else None,
                                                          est_intro if usar_intro else _estaciones_3d(zona, excluidas),
                                                          ss.estacion_sel, textura,
                                                          PALETA, ligero=ligero, altura=altura, celular=_es_celular(),
                                                          marco_gdf=area)
                    # Vuelta de camara: alrededor de la estacion recien elegida o, sin seleccion, alrededor
                    # del centro de las estaciones (al abrir el 3D, al cambiar las estaciones o al quitar la seleccion)
                    pedida = ss.pop("_orbitar", False)
                    repetir = ss.pop("_repetir_intro", False)   # boton temporal "Repetir animacion"
                    entro_3d = ss.get("_vista_prev") != "3D"
                    if ss.estacion_sel:
                        disparar = cambio_sel or pedida or entro_3d
                    else:
                        firma = json.dumps([orbita["lon"], orbita["lat"], orbita["zoom"], orbita["pivote"]])
                        disparar = entro_3d or firma != ss.get("_orbita_firma") or ss.get("_sel_prev") is not None
                        ss._orbita_firma = firma
                    ss._sel_prev = ss.estacion_sel
                    disparar = disparar or repetir
                    if disparar:
                        ss.saltos += 1
                        ss.orbita = ss.saltos
                    # Secuencia de entrada (lasers, caida de pines, alertas): una sola vez por area/buffer (o al
                    # pulsar "Repetir animacion"). Se ata al turno de la vuelta para que el guion no cambie entre una
                    # recarga y otra. En modo Lite el guion no la corre (se muestra el resultado final de una vez)
                    firma_intro = json.dumps([[round(float(c), 5) for c in area.total_bounds], bool(buffer_on)])
                    if disparar and (ss.get("_intro_firma") != firma_intro or repetir):
                        ss._intro_firma = firma_intro
                        ss._intro_turno = ss.orbita
                        ss._intro_forzada = repetir
                    intro = ss.get("_intro_turno") == ss.get("orbita")
                    forzar = bool(intro and ss.get("_intro_forzada"))
                    # Mientras corre la secuencia el visor se tapa (CSS) hasta que el guion de terreno.py esconde las capas
                    # y lo marca con este turno. Se manda en todas las corridas del turno (no solo la primera): si Streamlit
                    # repite el script al entrar al 3D, el velo no puede desaparecer. Si algo falla, se destapa solo a los 12 s
                    if intro and not ss.lite:
                        with velo_3d:
                            st.html('<style>.st-key-y2k_visor3d:not([data-mostrar="' + str(ss.orbita) + '"]) '
                                    '[data-testid="stDeckGlJsonChart"]{visibility:hidden;animation:y2k-mostrar 0s linear 12s forwards}'
                                    '@keyframes y2k-mostrar{to{visibility:visible}}</style>')
                    # La clave cambia con "Seguir intentando" / "Activar Lite y reintentar": visor nuevo desde cero
                    st.pydeck_chart(deck, height=terreno.ALTO_VISOR, on_select="rerun", selection_mode="single-object",
                                    key=f"mapa3d_{ss.get('version_3d', 0)}")
                # Intro satelital (del mapa 2D al 3D): no en celulares ni en modo Lite
                satelite = bool(intro and usar_intro)
                with st.container(key="y2k_orbita"):
                    guion.inyectar(terreno.orbitar(orbita, ss.get("orbita", 0), intro, satelite, 1.7, forzar))
                    if satelite and not ss.lite:
                        guion.inyectar(terreno.intro_satelital(ss.get("orbita", 0), bbox_intro, est_intro, buffer_on,
                                                                forzar))
                    guion.inyectar(terreno.AVISO_NAVEGADOR)
                    guion.inyectar(terreno.EXTRAS_3D)
                if altura:
                    estilo.leyenda_altura(terreno.leyenda_altura(
                        altura[0], altura[1],
                        tr("escala de Colombia") if altura == terreno.ALTURA_COLOMBIA else tr("escala de la zona")))
                else:
                    estilo.leyenda_estaciones([(f"{tr(c[1])} {c[2]}", c[4]) for c in CLASES_CALIDAD], en3d=True,
                                              hay_excluidas=bool(excluidas & codigos_desc))
                estilo.sobre_mapa(tr(estilo.ATRIB_RELIEVE_3D_CORTO), "y2k-atrib3d", "lg-claro")
                if intro and not forzar and not ss.lite and usar_intro:
                    estilo.sobre_mapa(tr("Tu equipo pide reducir el movimiento, así que la animación de entrada no "
                                         "se reproduce sola. Puedes verla con el botón ↻ de abajo."), "y2k-nota-mov")
        else:
            if cuenca is None and not filtro:
                capa = _capa_catalogo()
            else:
                # Las estaciones sin la serie no se pueden descargar y solian ser mayoria: se ocultan salvo que la
                # persona las pida en el filtro (la seleccionada se ve siempre)
                zona_mapa = zona
                if evaluada and not ss.get("ver_sin_serie") and zona is not None and not zona.empty:
                    cods = ideam_downloader.codigos_de(zona)
                    zona_mapa = zona[[(c in codigos_desc) or c == ss.estacion_sel for c in cods]]
                ss._capa_args = (area if buffer_on else None, zona_mapa, ss.estacion_sel, None, excluidas & codigos_desc)
                capa = map_view.capa_dinamica(*ss._capa_args)
            centro = zoom = None
            if encuadrar and zona is not None and not zona.empty:
                centro, zoom = _encuadre(zona)   # recien llegadas las estaciones elegidas por ubicacion
            if cambio_sel and zona is not None and ss.estacion_sel:
                elegida = zona[[c == ss.estacion_sel for c in ideam_downloader.codigos_de(zona)]]
                if not elegida.empty:
                    # El mapa solo se mueve si centro/zoom cambian respecto a la vez anterior: un
                    # desfase minusculo (invisible) garantiza que vuelva aunque se elija la misma estacion
                    ss.saltos += 1
                    centro = (elegida.geometry.iloc[0].y + ss.saltos * 1e-9, elegida.geometry.iloc[0].x)
                    zoom = 14 + (ss.saltos % 2) * 1e-4
            lugar = ss.pop("_ir_lugar", None)
            if lugar:   # «Buscar un lugar»: el mismo desfase minusculo que arriba, para que el mapa se mueva siempre
                ss.saltos += 1
                centro, zoom = (lugar["lat"] + ss.saltos * 1e-9, lugar["lon"]), lugar["zoom"] + (ss.saltos % 2) * 1e-4
            retorno = mapa_2d(capa, centro, zoom)
            if retorno and retorno.get("all_drawings") is not None:
                nueva = map_view.cuenca_desde_dibujos(retorno["all_drawings"])
                if logica.firma(nueva) != logica.firma(cuenca):
                    ss.cuenca = nueva
                    if filtro:
                        _quitar_filtro_mapa()   # un area reemplaza a las estaciones elegidas por ubicacion
                    ss.estacion_sel = None
                    ss.excluidas = set()
                    st.rerun()
            # Escaner del mapa: el controlador se instala una vez y, al terminar el calculo, se le avisa
            with st.container(key="y2k_escaner"):
                escaner.instalar()
                if cuenca is not None and zona is not None:
                    hay = len(descargables) if evaluada and descargables is not None else len(zona)
                    if hay:
                        texto = f"{hay} {tr('estaciones con datos') if hay != 1 else tr('estación con datos')}"
                    elif zona.empty:
                        texto = tr("No hay estaciones aquí · amplía el buffer")
                    else:
                        texto = tr("Ninguna estación tiene datos en el periodo")
                    escaner.listo(hay, texto)
            clic = (retorno or {}).get("last_object_clicked")
            if _sincronizar("mapa2d", clic, lambda c: logica.estacion_cercana(zona, c)):
                st.rerun()
            if cuenca is not None or filtro:
                estilo.leyenda_estaciones([(f"{tr(c[1])} {c[2]}", c[4]) for c in CLASES_CALIDAD],
                                          hay_excluidas=bool(excluidas & codigos_desc))
        ss._vista_prev = vista

    # ---------------- tablero de calidad ----------------
    n_sel = len(seleccion) if seleccion is not None else 0
    cifras = panel_estadisticas.cifras_seleccion(seleccion, param, fecha_ini, fecha_fin) if evaluada else None
    filas_estacion = ideam_parameters.filas_estimadas(param, fecha_ini, fecha_fin)
    excede = filas_estacion > ideam_parameters.MAX_FILAS_EXCEL
    with caja_calidad:
        if demasiadas:
            estilo.aviso(tr("El área es demasiado grande."),
                         tr("Tiene {n} estaciones y el máximo es {m}. Dibuja un área más pequeña o elige las "
                            "estaciones por departamento y municipio en Parámetros.", n=_num(demasiadas),
                            m=_num(MAX_ESTACIONES_ZONA)), tono="error")
        elif error_ideam:
            estilo.aviso(tr("No se pudo consultar el IDEAM."), error_ideam, tono="error")
        elif cuenca is None and not filtro:
            st.html('<p class="y2k-hint">' + tr("Delimita el área de estudio para evaluar la disponibilidad de datos "
                                                 "de cada estación.") + '</p>')
        elif zona is not None and zona.empty and n_zona_total:
            estilo.aviso(tr("Ninguna estación tiene una cobertura entre {a} y {b} %.", a=rango_cob[0], b=rango_cob[1]),
                         tr("Amplía el rango en el filtro de estaciones (arriba a la izquierda del mapa)."))
        elif zona is not None and zona.empty:
            estilo.aviso(tr("No hay estaciones del IDEAM en esta zona. Activa o amplía el buffer."))
        elif excede:
            estilo.aviso(tr("El periodo es demasiado largo para un Excel."),
                         tr("Con frecuencia {f}, daría hasta {n} filas por estación y Excel admite alrededor de un "
                            "millón por hoja. Acorta el periodo en Parámetros.",
                            f=_frecuencia_txt(param['frecuencia']), n=_num(filas_estacion)))
        elif evaluada and descargables.empty:
            estilo.aviso(tr("Ninguna estación de la zona tiene datos de esta variable en el periodo."),
                         tr("Cambia la variable o el periodo, o amplía el buffer."))
        elif evaluada:
            panel_estadisticas.tablero(zona, descargables, seleccion, param, cifras, dudosas, rango,
                                       ubicacion=filtro["texto"] if filtro else None)

    # ---------------- capsula de herramientas (derecha) ----------------
    with hueco_herr:
        if vista == "3D":
            if zona is not None and not zona.empty:
                estilo.herramientas_3d(textura, escala_alt)
        else:
            estilo.herramientas_2d(cuenca is not None)

    # ---------------- filtro de estaciones por cobertura (arriba a la izquierda) ----------------
    with hueco_filtro:
        if evaluada and n_zona_total:
            with st.popover(f"{rango_cob[0]}–{rango_cob[1]} %" if filtro_activo else tr("Filtrar estaciones"),
                            icon=":material/filter_alt:", key="pop_filtro"):
                st.html('<p class="y2k-menu-tit">' + tr("Cobertura del periodo") + '</p>')
                st.slider(tr("Cobertura del periodo"), 0, 100, step=5, key="filtro_cob", format="%d %%",
                          label_visibility="collapsed", persist_state="session")
                st.caption(tr("{a} de {b} {estaciones} en el rango. Las demás no se ven en el mapa ni se descargan.",
                              a=len(zona), b=n_zona_total,
                              estaciones=tr("estaciones") if n_zona_total != 1 else tr("estación")))
                if filtro_activo:
                    st.button(tr("Quitar el filtro"), key="quitar_filtro", icon=":material/filter_alt_off:",
                              on_click=_quitar_filtro, width="stretch")
                sin_serie = n_zona_total - len(descargables) if descargables is not None and not filtro_activo else 0
                if sin_serie or ss.get("ver_sin_serie"):
                    st.toggle(tr("Mostrar las {n} sin serie", n=sin_serie) if sin_serie else tr("Mostrar las sin serie"),
                              key="ver_sin_serie", persist_state="session",
                              help=tr("Estaciones de la zona que no tienen la serie de esta variable en el periodo. "
                                      "No se pueden descargar."))
            if filtro_activo:
                estilo.marca_filtro()   # despues del boton: asi no lo mueve de lugar (y no se cierra al filtrar)

    # ---------------- pildoras de abajo: 2D/3D y "Preparar descarga" ----------------
    listo = evaluada and n_sel > 0 and not excede
    if listo:
        razon = (f"{n_sel} {tr('estaciones') if n_sel != 1 else tr('estación')} · "
                 f"{panel_estadisticas.duracion_aprox(cifras['segundos'])}")
        rotulo = tr("Preparar descarga")
    # Sin poder avanzar, el boton dice que falta (corto) en vez de "Preparar descarga": antes el motivo solo salia
    # al pasar el puntero, y en el celular no hay puntero
    elif cuenca is None and not filtro:
        razon, rotulo = tr("Delimita el área de estudio"), tr("Delimita el área")
    elif demasiadas:
        razon, rotulo = tr("El área es demasiado grande"), tr("Área demasiado grande")
    elif error_ideam:
        razon, rotulo = tr("No se pudo consultar el IDEAM"), tr("El IDEAM no responde")
    elif excede:
        razon, rotulo = tr("El periodo es demasiado largo para Excel"), tr("Periodo demasiado largo")
    elif evaluada and descargables is not None and not descargables.empty:
        razon, rotulo = tr("Selecciona al menos una estación"), tr("Elige una estación")
    else:
        razon, rotulo = tr("No hay estaciones con datos en esta zona"), tr("Sin estaciones con datos")
    with hueco_dock:
        with st.container(key="y2k_dock_izq", horizontal=True, gap=None, vertical_alignment="center"):
            estilo.boton_consulta()   # celular: abre y cierra la tarjeta de la consulta
            st.segmented_control(tr("Vista del mapa"), ["2D", "3D"], key="vista", required=True,
                                 label_visibility="collapsed", persist_state="session")
            if vista == "3D" and zona is not None and not zona.empty:
                # TEMPORAL: para ver la animacion de entrada otra vez mientras se ajusta
                if usar_intro:
                    st.button(tr("Repetir animación"), key="y2k_repetir_intro", icon=":material/replay:",
                              on_click=_repetir_intro, disabled=ss.lite,
                              help=tr("En modo Lite no hay animación de entrada. Desactívalo en Ajustes para verla.")
                              if ss.lite else tr("Repetir la animación de entrada al 3D"))
        with st.container(key="y2k_dock_der"):
            datos = {"estaciones": seleccion.copy(), "param": param, "ini": fecha_ini, "fin": fecha_fin,
                     "ubicacion": filtro["texto"] if filtro else None} if listo else None
            st.button(rotulo, type="primary", key="preparar", icon=":material/arrow_forward:" if listo else None,
                      icon_position="right", disabled=not listo, help=razon, on_click=_preparar, args=(datos,))

    # ---------------- ficha de la estacion elegida (flotante) ----------------
    with hueco_ficha:
        if ss.estacion_sel and zona is not None and not zona.empty:
            fila = zona[[c == ss.estacion_sel for c in ideam_downloader.codigos_de(zona)]]
            if not fila.empty:
                panel_estadisticas.tarjeta_seleccionada(fila.iloc[0], rango, vista,
                                                        descargable=ss.estacion_sel in codigos_desc)

    # Botones ocultos: los pulsan los menus y los avisos de fallo del navegador (siempre por eleccion del usuario)
    with hueco_ocultos:
        st.button("Activar Lite y reintentar", key="y2k_lite_reintentar", on_click=_lite_reintentar)
        st.button("Seguir intentando", key="y2k_reintentar3d", on_click=_recargar_3d)
        st.button("Ver en 2D", key="y2k_pasar2d", on_click=_pasar_a_2d)
        st.button("Borrar el área", key="y2k_borrar", on_click=_borrar_cuenca)
        st.button("Quitar selección", key="quitar_sel", on_click=panel_estadisticas.quitar_seleccion)   # la ✕ de la ficha
        st.button("Quitar filtro", key="y2k_quitar_ubicacion", on_click=_quitar_filtro_mapa)
        st.button("Subir un archivo", key="y2k_subir", on_click=_abrir_subida)
        st.button("Buscar un río", key="y2k_buscar_rio", on_click=_abrir_rio)
        st.button("Cambiar la variable", key="chip_param", on_click=_volver_parametros)
        for i, t in enumerate(TEXTURAS):   # menu de capas del 3D
            st.button(tr(t), key=f"y2k_tex_{i}", on_click=_poner, args=("textura", t))
        for i, e in enumerate(ESCALAS):
            st.button(tr(e), key=f"y2k_esc_{i}", on_click=_poner, args=("escala_altura", e))

    # Lo condicional va al final, para no mover de lugar (y rehacer) lo de arriba
    if usar_intro and not ss.lite:
        with st.container(key="y2k_precal"):
            guion.inyectar(terreno.precalentar_satelite(bbox_intro, est_intro, buffer_on))
            st.html(terreno.css_boton_3d_espera(bbox_intro, est_intro))   # el boton 3D espera a que todo este listo
    if ss.subida_abierta:
        if vista == "2D":
            dialogo_subida()
        else:
            ss.subida_abierta = False
    if ss.rio_abierto:
        if vista == "2D":
            dialogo_rio()
        else:
            ss.rio_abierto = False


# ===========================================================================
# PANTALLA 3: EXPORTACION
# ===========================================================================
def _recibo(d):
    n = len(d["estaciones"])
    en_area = int((d["estaciones"]["zona"] == "cuenca").sum()) if "zona" in d["estaciones"].columns else n
    lugar = d.get("ubicacion") or (tr("{n} en el área", n=en_area)
                                   + (tr(" · {n} en el buffer", n=n - en_area) if n - en_area else ""))
    p = d["param"]
    unidad = f" ({p['unidad']})" if p.get("unidad") else ""
    estilo.recibo([
        (tr("Variable"), p["descripcion"] + unidad, tr("Frecuencia {f}", f=_frecuencia_txt(p['frecuencia']))
         + (tr(" · cálculo {c}", c=p['calculo']) if p["especial"] and p["calculo"] not in ("", "NA") else "")),
        (tr("Periodo"), f"{d['ini']:%d/%m/%Y} – {d['fin']:%d/%m/%Y}", ""),
        (tr("Estaciones"), f"{n}", lugar),
        (tr("Archivo"), [(tr("Un Excel por estación"), "excel", "")]
         + ([(tr("Carpetas por completitud"), "carpeta", tr("Alta, media, baja y crítica"))]
            if ss.get("carpetas", True) else [])
         + ([("mapa_de_huecos.png / .csv", "tabla", tr("Datos de cada estación por año"))]
            if ss.get("incluir_huecos") and ((ss.trabajo.resultado if ss.trabajo else None) or {}).get("huecos") else [])
         + ([("tabla_consolidada", "tabla", tr("Fechas en filas, estaciones en columnas"))]
            if ss.get("incluir_consolidada") and ((ss.trabajo.resultado if ss.trabajo else None) or {}).get("huecos") else [])
         + [("resumen_descarga.csv", "tabla", tr("Cobertura y resultado por estación")),
            ("CITACION.txt", "cita", tr("Cita de la fuente"))], ""),
        (tr("Fuente"), "IDEAM · DHIME", ""),
    ])


@st.fragment
def _entrega(resultado, carpetas, huecos=False, consolidada=None):
    """Nombre del ZIP y boton de descarga (en un fragmento: escribir el nombre no recarga la tarjeta entera)."""
    ini, fin = resultado["rango"]
    predeterminado = f"IDEAM_{resultado['rotulo']}_{ini:%Y%m%d}-{fin:%Y%m%d}"
    nombre = st.text_input(tr("Nombre del archivo ZIP"), value=predeterminado, key="nombre_zip", max_chars=120,
                           live=True, help=tr("Por ejemplo: descarga 1. La extensión .zip se añade sola."))
    st.download_button(tr("Descargar el ZIP"), data=logica.zip_final(resultado, carpetas, huecos, consolidada), type="primary", width="stretch",
                       file_name=f"{logica.nombre_archivo(nombre, predeterminado)}.zip", icon=":material/download:",
                       mime="application/zip", key="bajar_zip")


def pantalla_descarga():
    d = ss.descarga
    t = ss.trabajo
    if t is None:   # sin trabajo (no deberia pasar): se muestra como detenida, con "Reintentar"
        t = ss.trabajo = trabajo.Trabajo(d)
        t.estado = "detenida"
    t.latido()
    estado = t.estado
    if estado == "lista" and not t.resultado:
        estado = t.estado = "detenida"
    # el mapa queda detras (velado); no se monta de cero mientras se descarga: al cargar podria recargar la pagina
    mapa_de_fondo(nuevo_permitido=estado != "en_curso")
    n = len(d["estaciones"])
    resultado = t.resultado
    # Tarjeta de vidrio: a la izquierda el avance y lo que se hace con la descarga; a la derecha el recibo y las
    # condiciones de uso (en el celular, una debajo de la otra)
    # la tarjeta de vidrio no se desplaza: lo hace su cuerpo (el brillo y el borde quedan fijos)
    with hueco_exportar, st.container(key="y2k_exportar_cuerpo"):
        if estado == "en_curso":
            titulo, tono = tr("Descargando datos del IDEAM"), "vivo"
        elif estado == "lista":
            titulo, tono = tr("Descarga lista"), "hecho"
        else:
            titulo, tono = tr("No se pudo descargar" if (resultado or {}).get("error") else "Descarga detenida"), "alto"
        estilo.cabecera_exportar(titulo, tono)
        izq, der = st.columns([1.12, 1], gap="large")
        with der:
            tabla = logica.tabla_completitud(resultado) if estado == "lista" else None
            if tabla is not None:
                # Con la descarga lista, este espacio es para la completitud real por estacion; el recibo (lo que la
                # persona ya eligio) queda plegado debajo
                estilo.etiqueta(tr("Completitud real por estación"))
                st.dataframe(tabla, hide_index=True, width="stretch", height=min(38 + 35 * len(tabla), 283),
                             key="tabla_completitud",
                             column_config={
                                 "Estación": st.column_config.TextColumn(tr("Estación")),
                                 "Estimada": st.column_config.NumberColumn(tr("Estimada"), format="%d %%", width=74),
                                 "Real": st.column_config.NumberColumn(tr("Real"), format="%d %%", width=58),
                                 "Diferencia": st.column_config.NumberColumn(
                                     tr("Dif."), format="%+d", width=52,
                                     help=tr("Puntos porcentuales entre la completitud real y la cobertura "
                                             "estimada. Negativo: la serie tiene huecos que la estimación no ve.")),
                             })
                with st.expander(tr("Lo que pediste"), icon=":material/receipt_long:"):
                    _recibo(d)
            else:
                _recibo(d)
            estilo.legal_exportar(TEXTO_LEGAL)

        if estado == "en_curso":
            with izq:
                _avance_vivo(t, n)
                st.html('<p class="y2k-hint">' + tr("La descarga sigue aunque recargues la página. Si cierras la "
                                                     "pestaña, se detiene sola a los dos minutos.") + '</p>')
                st.button(tr("Detener la descarga"), key="detener", icon=":material/stop_circle:", width="stretch",
                          on_click=_detener)
            return

        if estado in ("detenida", "error"):
            error = (resultado or {}).get("error")
            with izq:
                parcial = t.parcial if t.parcial.get("parcial") and not error else None
                if parcial:
                    hechas = parcial["guardadas"] + parcial["omitidas"]
                    st.markdown(estilo.progreso(hechas / max(n, 1), tr("Sin terminar"),
                                                tr("<span>Guardadas <b>{g} de {n}</b></span>", g=parcial["guardadas"],
                                                   n=n), "alto"), unsafe_allow_html=True)
                    ini, fin = parcial["rango"]
                    st.html('<p class="y2k-hint">' + tr("Lo que alcanzó a bajar no se pierde: puedes llevarte esas "
                                                         "estaciones o reintentar la descarga completa.") + '</p>')
                    st.download_button(tr("Descargar lo guardado ({g} estaciones)", g=parcial["guardadas"]),
                                       data=logica.zip_final(parcial, True), width="stretch", icon=":material/download:",
                                       file_name=f"IDEAM_{parcial['rotulo']}_{ini:%Y%m%d}-{fin:%Y%m%d}_parcial.zip",
                                       mime="application/zip", key="bajar_parcial")
                else:
                    st.markdown(estilo.progreso(0, tr("Sin terminar"), "<span>" + tr("No se guardó nada") + "</span>",
                                                "alto"), unsafe_allow_html=True)
                if error:
                    st.error(tr(error), icon=":material/cloud_off:")
                elif not parcial:
                    st.html('<p class="y2k-hint">' + tr("Puedes reintentarla o volver al mapa para cambiar la "
                                                         "selección.") + '</p>')
                with st.container(horizontal=True, gap="small"):
                    st.button(tr("Reintentar"), type="primary", width="stretch", icon=":material/replay:", key="reintentar",
                              on_click=_reintentar_descarga)
                    st.button(tr("Volver al mapa"), width="stretch", icon=":material/arrow_back:", key="volver_mapa",
                              on_click=_volver_mapa)
            return

        # Descarga lista. Orden: las cifras, el boton (lo que la persona vino a hacer) y debajo las opciones del ZIP.
        # Antes el boton era lo ultimo, tras la barra, la frase, el reparto, dos casillas y el nombre
        guardadas, omitidas = resultado["guardadas"], resultado["omitidas"]
        with izq:
            real, estimada = resultado.get("completitud") or (None, None)
            estilo.kpis([
                (guardadas, tr("Estaciones guardadas"), tr("de {n}", n=guardadas + omitidas),
                 tr("Estaciones con su Excel dentro del ZIP.")),
                (omitidas, tr("Omitidas"), tr("ver el resumen") if omitidas else "",
                 tr("No tenían datos en el periodo o el IDEAM no respondió; el detalle está en resumen_descarga.csv, "
                    "dentro del ZIP.")),
                (f"{real:.0f} %" if real is not None else "–", tr("Completitud real media"),
                 tr("estimada {e} %", e=f"{estimada:.0f}") if estimada is not None else "",
                 tr("Datos que llegaron de verdad frente a los que caben en el periodo. La cobertura estimada no "
                    "descuenta los huecos internos.")),
            ])
            estilo.resumen_final(tr("Completada en {t}", t=ideam_downloader.duracion_texto(resultado["segundos"])) + ".",
                                 panel_estadisticas.reparto_cobertura(resultado["colores"]))
            hay_huecos = bool(resultado.get("huecos") and mapa_huecos.disponible(resultado.get("frecuencia")))
            # las casillas van debajo del boton: su valor se lee de la sesion (al cambiarlas la tarjeta se rehace)
            carpetas = bool(ss.get("carpetas", True))
            # mapa de huecos: False, "anio" o "mes"
            huecos = False
            if hay_huecos and ss.get("incluir_huecos", False):
                huecos = "mes" if (ss.get("resolucion_huecos") == "mes"
                                   and mapa_huecos.disponible_mes(resultado.get("frecuencia"))) else "anio"
            # tabla consolidada: None, "xlsx" o "csv" (solo en un formato que el tamaño permita)
            estimacion = tabla_consolidada.estimar(resultado.get("huecos"), resultado["rango"],
                                                   resultado.get("frecuencia"))
            consolidada = None
            if estimacion["formatos"] and ss.get("incluir_consolidada", False):
                elegido = ss.get("formato_consolidada")
                consolidada = elegido if elegido in estimacion["formatos"] else estimacion["formatos"][0]
            _entrega(resultado, carpetas, huecos, consolidada)
            st.checkbox(tr("Separar en carpetas por completitud"), value=True, key="carpetas",
                        persist_state="session",
                        help=tr("Según los datos que llegaron de verdad: alta (70–100 %), media (50–70 %), "
                                "baja (25–50 %) y crítica (0–25 %) del periodo consultado. Sin marcar, "
                                "todos los Excel van juntos."))
            # Opcional: mapa de huecos (heatmap de calidad por estacion, por año o por mes), con lo ya descargado
            if hay_huecos:
                st.checkbox(tr("Incluir el mapa de huecos"), value=False, key="incluir_huecos",
                            persist_state="session",
                            help=tr("Una imagen y una tabla con el % de datos de cada estación en cada año o mes, "
                                    "para ver de un vistazo dónde faltan datos."))
                if huecos:
                    if mapa_huecos.disponible_mes(resultado.get("frecuencia")):
                        st.radio(tr("Resolución del mapa"), ["anio", "mes"], horizontal=True, key="resolucion_huecos",
                                 format_func=lambda r: tr("Por año") if r == "anio" else tr("Por mes"))
                    with st.expander(tr("Vista previa del mapa de huecos"), expanded=False):
                        st.image(logica.png_huecos(resultado, huecos == "mes"))
            # Opcional: tabla consolidada (fechas en filas, estaciones en columnas). Antes se estima su tamaño: si no
            # cabe en Excel se ofrece solo CSV, y si es enorme no se ofrece
            if estimacion["formatos"]:
                st.checkbox(tr("Incluir la tabla consolidada"), value=False, key="incluir_consolidada",
                            persist_state="session",
                            help=tr("Un solo archivo con las fechas en filas y cada estación en una columna."))
                if consolidada:
                    if len(estimacion["formatos"]) > 1:
                        st.radio(tr("Formato de la tabla"), estimacion["formatos"], horizontal=True,
                                 key="formato_consolidada",
                                 format_func=lambda f: "Excel (.xlsx)" if f == "xlsx" else "CSV (.csv)")
                    st.caption(tr("≈ {f} filas × {c} estaciones.", f=_num(estimacion["filas"]), c=estimacion["columnas"])
                               + (" " + tr(estimacion["motivo"]) if estimacion["motivo"] else ""))
            elif estimacion["motivo"] and resultado.get("huecos"):
                st.caption(tr("Tabla consolidada no disponible: {m}", m=tr(estimacion["motivo"])))
            with st.container(horizontal=True, gap="small"):
                st.button(tr("Volver al mapa"), width="stretch", icon=":material/arrow_back:", key="volver_mapa",
                          on_click=_volver_mapa)
                st.button(tr("Nueva consulta"), width="stretch", icon=":material/add_location_alt:", key="nueva_consulta",
                          on_click=_nueva_consulta)


@st.fragment(run_every=1)
def _avance_vivo(t, n):
    """Avance de la descarga, que corre en su hilo (modules/trabajo): cada segundo se vuelve a dibujar solo este
    trozo. Al terminar, se rehace la pantalla entera para mostrar el resultado."""
    t.latido()
    if t.estado != "en_curso":
        st.rerun()
    st.markdown(ideam_downloader.html_avance(t.avance, n), unsafe_allow_html=True)
    espera = t.espera
    if espera:
        cuando = (tr("en ≈ {t}", t=ideam_downloader.duracion_texto(espera["falta"])) if espera["falta"] >= 5
                  else tr("en cualquier momento"))
        st.info(tr("El servidor está ocupado: hay {n} descargas en curso. Eres el número {p} en la fila y "
                   "la tuya empezará sola {cuando} (llevas {t}).",
                   n=ideam_downloader.MAX_DESCARGAS_SIMULTANEAS, p=espera["puesto"], cuando=cuando,
                   t=ideam_downloader.duracion_texto(time.time() - espera["desde"])),
                icon=":material/hourglass_top:")


# ===========================================================================
if ss.paso == "descarga":
    pantalla_descarga()
elif ss.paso == "mapa":
    pantalla_mapa()
else:
    pantalla_parametros()
# Corrida completa sin el mapa 2D: Streamlit lo quita del navegador
if not ss._mapa_en_esta_run:
    ss._mapa_montado = False
