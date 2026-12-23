"""Mapa del proceso: muestra sobre el mapa, a medida que ocurre, lo que hace el cálculo de una cuenca.

No es una animación inventada: cada cosa que aparece sale de datos reales del cálculo (`estudio/cuenca_rio.Avance`): las
teselas de Copernicus que se abren, el relieve que se leyó con su color por altura, los hundimientos que el relleno
corrigió, los cauces por donde el cálculo manda el agua (con el agua corriendo), la desembocadura, la cuenca creciendo
desde ella hacia las crestas, los afluentes revisados y las subzonas oficiales. Junto al mapa, una explicación corta de
qué pasa en ese momento y un registro con lo que se descarga y de dónde.

Es un componente de Streamlit v2 (HTML y JavaScript en la propia página, sin compilar nada). Python solo manda los
eventos que el navegador aún no tiene: el navegador cuenta cuántos lleva (`vistos`) y las imágenes pesadas viajan una
sola vez. El mapa no se vuelve a crear en cada actualización, así que no parpadea y el zoom se conserva.
"""
from __future__ import annotations

import streamlit as st

from modules.idioma import tr

LEAFLET_JS = "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"
LEAFLET_CSS = "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css"
SATELITE = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"

HTML = """
<div class="pm">
  <div class="pm-caja"><div class="pm-mapa"></div><div class="pm-leyenda"></div></div>
  <div class="pm-fase"><div class="pm-fase-t"></div><p class="pm-fase-p"></p></div>
  <div class="pm-reg-t"></div>
  <div class="pm-log"></div>
</div>
"""

CSS = """
.pm { font-family: var(--st-font, system-ui, sans-serif); color: var(--st-text-color, inherit); }
.pm-caja { position: relative; }
.pm-mapa { height: 340px; border-radius: 14px; overflow: hidden; background: #1c2a24; }
.pm-leyenda { position: absolute; left: 10px; bottom: 10px; z-index: 900; display: flex; flex-direction: column; gap: 6px;
  max-width: 62%; pointer-events: none; }
.pm-leyenda > div { background: rgba(15, 23, 20, .72); color: #fff; border-radius: 10px; padding: 6px 10px; font-size: 11.5px;
  backdrop-filter: blur(6px); line-height: 1.35; }
.pm-barra { height: 8px; border-radius: 4px; margin: 3px 0; }
.pm-barra-e { display: flex; justify-content: space-between; }
.pm-sw { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
.pm-fase { margin-top: 10px; padding: 10px 14px; border-radius: 12px; background: rgba(47, 155, 255, .10);
  border: 1px solid rgba(47, 155, 255, .35); }
.pm-fase-t { font-weight: 700; font-size: 14px; }
.pm-fase-p { margin: 4px 0 0; font-size: 13px; line-height: 1.45; opacity: .92; }
.pm-reg-t { margin: 10px 0 4px; font-size: 11px; letter-spacing: .06em; text-transform: uppercase; opacity: .6; }
.pm-log { height: 118px; overflow-y: auto; font: 11.5px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; padding: 8px 10px;
  border-radius: 10px; background: rgba(0, 0, 0, .06); }
.pm-log div { padding: 1px 0; }
.pm-log .t { opacity: .5; margin-right: 6px; }
.pm-pulso { width: 18px; height: 18px; border-radius: 50%; background: #ff4d4d; border: 2px solid #fff; box-sizing: border-box;
  box-shadow: 0 0 0 0 rgba(255, 77, 77, .7); animation: pm-pulso 1.6s infinite; }
@keyframes pm-pulso { 70% { box-shadow: 0 0 0 16px rgba(255, 77, 77, 0); } 100% { box-shadow: 0 0 0 0 rgba(255, 77, 77, 0); } }
.pm-agua { stroke-dasharray: 5 8; animation: pm-corre 1.1s linear infinite; }
@keyframes pm-corre { to { stroke-dashoffset: -26; } }
.pm .leaflet-tooltip.pm-et { background: rgba(15, 23, 20, .78); color: #fff; border: 0; font-size: 11px; box-shadow: none; }
.pm .leaflet-tooltip.pm-et::before { display: none; }
"""

JS = r"""
const L_JS = "__LEAFLET_JS__", L_CSS = "__LEAFLET_CSS__", SATELITE = "__SATELITE__";

function cargarLeaflet() {
  if (window.__pmLeaflet) return window.__pmLeaflet;
  window.__pmLeaflet = new Promise((ok, mal) => {
    if (window.L) return ok();
    const css = document.createElement("link"); css.rel = "stylesheet"; css.href = L_CSS; document.head.appendChild(css);
    const js = document.createElement("script"); js.src = L_JS; js.onload = () => ok(); js.onerror = mal;
    document.head.appendChild(js);
  });
  return window.__pmLeaflet;
}

const COL_TESELA = { abriendo: "#ffd24d", lista: "#6ee7a0", mar: "#9aa5a0" };

function crear(raiz, datos) {
  const est = { procesados: new Set(), cola: [], capas: {}, leyendas: {}, teselas: {}, listo: false, vistos: 0,
                corrida: datos.corrida, raiz };
  est.log = raiz.querySelector(".pm-log");
  est.fase = raiz.querySelector(".pm-fase");
  est.ley = raiz.querySelector(".pm-leyenda");
  raiz.querySelector(".pm-reg-t").textContent = datos.textos.registro;
  cargarLeaflet().then(() => {
    const L = window.L;
    const mapa = L.map(raiz.querySelector(".pm-mapa"), { zoomControl: true, attributionControl: false, scrollWheelZoom: false, zoomSnap: 0.25 });
    L.tileLayer(SATELITE, { maxZoom: 18 }).addTo(mapa);
    [["pm-relieve", 300], ["pm-relleno", 310], ["pm-cuenca", 320], ["pm-agua", 410]].forEach(([n, z]) => {
      const p = mapa.createPane(n); p.style.zIndex = z; p.style.pointerEvents = "none";
    });
    est.mapa = mapa;
    const rio = (datos.rio || []).map(c => L.polyline(c, { color: "#2f9bff", weight: 4, opacity: .95, interactive: false }));
    est.rio = L.layerGroup(rio).addTo(mapa);
    if (datos.limites) mapa.fitBounds(datos.limites, { padding: [20, 20] });
    est.listo = true;
    drenar(est);
  }).catch(() => { est.log.textContent = datos.textos.sin_mapa; });
  return est;
}

function leyenda(est) {
  est.ley.innerHTML = Object.values(est.leyendas).join("");
}

function borrar(est, ids) {
  ids.forEach(id => { const c = est.capas[id]; if (c) { est.mapa.removeLayer(c); delete est.capas[id]; delete est.leyendas[id]; } });
  leyenda(est);
}

function poner(est, id, capa) {
  if (est.capas[id]) est.mapa.removeLayer(est.capas[id]);
  est.capas[id] = capa.addTo(est.mapa);
  return capa;
}

const PREPARAR = ["relleno", "direccion", "acumulacion"];   // cada imagen reemplaza a la anterior del mismo grupo

function imagen(est, e) {
  const L = window.L;
  if (PREPARAR.includes(e.id)) {
    PREPARAR.filter(o => o !== e.id && est.capas[o]).forEach(o => {
      const c = est.capas[o]; c.setOpacity(0); delete est.leyendas[o];
      setTimeout(() => { if (est.capas[o] === c) { est.mapa.removeLayer(c); delete est.capas[o]; } }, 1800);
    });
  }
  const opac = { relieve: 0.85, relleno: 0.9, direccion: 0.75, acumulacion: 0.9 }[e.id] ?? 0.8;
  const capa = L.imageOverlay("data:image/png;base64," + e.png, e.bounds, { opacity: 0,
    pane: PREPARAR.includes(e.id) ? "pm-relleno" : "pm-" + e.id, interactive: false });
  poner(est, e.id, capa);
  const el = capa.getElement(); el.style.transition = "opacity 1.6s";
  setTimeout(() => capa.setOpacity(opac), 40);
  if (e.id === "relieve" && e.leyenda) {
    const c = e.leyenda.colores.map((k, i) => `rgb(${k.join(",")}) ${i * 25}%`).join(",");
    est.leyendas.relieve = `<div>${est.textos.altura}<div class="pm-barra" style="background:linear-gradient(90deg,${c})"></div>` +
      `<div class="pm-barra-e"><span>${Math.round(e.leyenda.min).toLocaleString("es")} m</span><span>${Math.round(e.leyenda.max).toLocaleString("es")} m</span></div></div>`;
  }
  if (e.id === "direccion") {
    est.leyendas.direccion = `<div>${est.textos.direccion}</div>`;
  }
  if (e.id === "acumulacion") {
    est.leyendas.acumulacion = `<div><span class="pm-sw" style="background:#2896ff"></span>${est.textos.acumulacion}</div>`;
  }
  if (e.id === "relleno") {
    est.leyendas.relleno = `<div><span class="pm-sw" style="background:#ff00be"></span>${est.textos.hundimientos}<br>` +
      `<span class="pm-sw" style="background:#50beff"></span>${est.textos.planicies}</div>`;
  }
  leyenda(est);
}

function agua(est, e) {
  const L = window.L;
  const lineas = e.tramos.map(t => L.polyline(t.c, { pane: "pm-agua", className: "pm-agua", color: "#5ad1ff",
    weight: Math.min(0.9 + t.o * 0.55, 4.5), opacity: .85, interactive: false }));
  const grupo = L.layerGroup(lineas);
  poner(est, "agua", grupo);
  const p = est.mapa.getPane("pm-agua"); p.style.transition = "opacity 1.6s"; p.style.opacity = 0;
  setTimeout(() => { p.style.opacity = 1; }, 40);
  est.leyendas.agua = `<div><span class="pm-sw" style="background:#5ad1ff"></span>${est.textos.agua}</div>`;
  leyenda(est);
}

function cuenca(est, e) {
  const L = window.L, mapa = est.mapa;
  const img = new Image();
  img.onload = () => {
    const w = img.width, h = img.height;
    const fuente = document.createElement("canvas"); fuente.width = w; fuente.height = h;
    const cf = fuente.getContext("2d", { willReadFrequently: true }); cf.drawImage(img, 0, 0);
    const origen = cf.getImageData(0, 0, w, h).data;
    const salida = document.createElement("canvas"); salida.width = w; salida.height = h;
    const cs = salida.getContext("2d");
    const dato = cs.createImageData(w, h);
    const capa = L.imageOverlay("data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==", e.bounds,
                                { pane: "pm-cuenca", interactive: false, opacity: 1 });
    poner(est, "cuenca", capa);
    const dur = 6500, t0 = performance.now();
    let ultimo = 0;
    function cuadro(ahora) {
      if (est.capas.cuenca !== capa) return;
      const x = Math.min(1, (ahora - t0) / dur), f = 1 - Math.pow(1 - x, 2);
      const umbral = f * 255, frente = umbral - 9;
      const d = dato.data;
      for (let i = 0, j = 0; i < origen.length; i += 4) {
        if (origen[i + 3] && origen[i] <= umbral) {
          const borde = origen[i] > frente && x < 1;
          d[i] = 255; d[i + 1] = borde ? 245 : 170; d[i + 2] = borde ? 190 : 30; d[i + 3] = borde ? 235 : 150;
        } else { d[i + 3] = 0; }
      }
      cs.putImageData(dato, 0, 0);
      if (ahora - ultimo > 90 || x === 1) { capa.setUrl(salida.toDataURL("image/png")); ultimo = ahora; }
      if (x < 1) requestAnimationFrame(cuadro);
      else if (e.poligono) {
        const borde = L.geoJSON(e.poligono, { style: { color: "#ffb020", weight: 3, fill: false }, interactive: false });
        poner(est, "cuenca_borde", borde);
        mapa.fitBounds(borde.getBounds(), { padding: [24, 24] });
      }
    }
    requestAnimationFrame(cuadro);
  };
  img.src = "data:image/png;base64," + e.png;
  est.leyendas.cuenca = `<div><span class="pm-sw" style="background:#ffaa1e"></span>${est.textos.cuenca}</div>`;
  leyenda(est);
}

function procesar(est, e) {
  const L = window.L, mapa = est.mapa;
  switch (e.tipo) {
    case "log": {
      const d = document.createElement("div");
      d.innerHTML = `<span class="t">${e.t.toFixed(0)} s</span>`;
      d.appendChild(document.createTextNode(e.texto));
      est.log.appendChild(d); est.log.scrollTop = est.log.scrollHeight;
      break;
    }
    case "fase":
      est.fase.querySelector(".pm-fase-t").textContent = e.titulo;
      est.fase.querySelector(".pm-fase-p").textContent = e.texto;
      break;
    case "ventana": {
      borrar(est, ["relieve", "relleno", "agua", "cuenca", "cuenca_borde", "desembocadura"]);
      Object.keys(est.teselas).forEach(k => { mapa.removeLayer(est.teselas[k]); delete est.teselas[k]; });
      const [o, s, ee, n] = e.bbox;
      const r = L.rectangle([[s, o], [n, ee]], { color: "#fff", weight: 2, dashArray: "7 7", fill: false, interactive: false });
      poner(est, "ventana", r);
      mapa.fitBounds([[s, o], [n, ee]], { padding: [24, 24], animate: false });
      break;
    }
    case "tesela": {
      const c = COL_TESELA[e.estado] || "#fff";
      if (est.teselas[e.nombre]) mapa.removeLayer(est.teselas[e.nombre]);
      const r = L.rectangle(e.caja, { color: c, weight: 2, dashArray: e.estado === "lista" ? null : "4 4", fill: true,
        fillColor: c, fillOpacity: .1, interactive: false }).addTo(mapa);
      r.bindTooltip(e.nombre, { permanent: true, direction: "center", className: "pm-et" });
      est.teselas[e.nombre] = r;
      break;
    }
    case "imagen": imagen(est, e); break;
    case "agua": agua(est, e); break;
    case "desembocadura": {
      const m = L.marker([e.lat, e.lon], { icon: L.divIcon({ className: "", html: '<div class="pm-pulso"></div>', iconSize: [18, 18],
        iconAnchor: [9, 9] }), interactive: false });
      poner(est, "desembocadura", m);
      break;
    }
    case "cuenca": cuenca(est, e); break;
    case "lineas": {
      const g = L.layerGroup(e.trazos.map(t => L.polyline(t, { color: "#fff", weight: 1.4, opacity: .8, interactive: false })));
      poner(est, "lineas", g);
      break;
    }
    case "afluente": {
      if (!e.poligono) break;
      const col = e.clara ? "#46e08a" : "#ffd24d";
      const g = L.geoJSON(e.poligono, { style: { color: col, weight: 2, fillColor: col, fillOpacity: .25 }, interactive: false });
      g.bindTooltip(`${e.nombre} · ${e.area_km2.toLocaleString("es")} km² · ${e.clara ? est.textos.se_suma : est.textos.no_se_suma}`,
                    { sticky: true, className: "pm-et" });
      poner(est, "afluente_" + e.nombre, g);
      break;
    }
    case "zona": {
      const g = L.geoJSON(e.poligono, { style: { color: "#c9a0ff", weight: 2, dashArray: "8 6", fill: false }, interactive: false });
      poner(est, "zona_" + e.codigo, g);
      g.bindTooltip(`${e.nombre} · ${Math.round(e.fraccion * 100)} %`, { permanent: false, sticky: true, className: "pm-et" });
      break;
    }
  }
}

const PAUSA_MS = 1400;     // los resultados de la preparación se muestran uno a la vez para que se alcancen a ver

function drenar(est) {
  if (!est.listo) return;
  while (est.cola.length) {
    const e = est.cola[0];
    const pausa = e.tipo === "imagen" && PREPARAR.includes(e.id) || e.tipo === "agua";
    if (pausa && performance.now() < (est.hasta || 0)) {
      if (!est.espera) est.espera = setTimeout(() => { est.espera = null; drenar(est); }, est.hasta - performance.now() + 20);
      break;
    }
    est.cola.shift();
    if (pausa) est.hasta = performance.now() + PAUSA_MS;
    if (est.procesados.has(e.n)) continue;
    est.procesados.add(e.n);
    try { procesar(est, e); } catch (x) { console.error("mapa del proceso", e.tipo, x); }
    est.vistos = Math.max(est.vistos, e.n + 1);
  }
  if (est.informar) est.informar(est.vistos);
}

export default function (c) {
  const { data, parentElement, setStateValue } = c;
  let est = parentElement.__pm;
  if (!est || est.corrida !== data.corrida) {
    if (est && est.mapa) est.mapa.remove();
    parentElement.querySelector(".pm-log").textContent = "";
    est = parentElement.__pm = crear(parentElement, data);
  }
  est.textos = data.textos;
  est.informar = (n) => { if (n !== est.ultimo) { est.ultimo = n; setStateValue("vistos", n); } };
  est.encolados = est.encolados || new Set();
  (data.eventos || []).forEach(e => { if (!est.encolados.has(e.n)) { est.encolados.add(e.n); est.cola.push(e); } });
  drenar(est);
}
""".replace("__LEAFLET_JS__", LEAFLET_JS).replace("__LEAFLET_CSS__", LEAFLET_CSS).replace("__SATELITE__", SATELITE)


@st.cache_resource
def _componente():
    return st.components.v2.component("proceso_cuenca", html=HTML, css=CSS, js=JS, isolate_styles=False)


def _textos():
    return {"registro": tr("Registro: qué se descarga y de dónde"), "altura": tr("Altura del terreno"),
            "hundimientos": tr("Hundimientos corregidos"), "planicies": tr("Planicies con pendiente mínima"),
            "agua": tr("Por donde corre el agua"), "direccion": tr("Hacia dónde baja el agua en cada cuadro (un color por dirección)"),
            "acumulacion": tr("Cuánta agua llega a cada cuadro (más azul, más agua)"), "cuenca": tr("Cuenca (crece desde la desembocadura)"),
            "se_suma": tr("se suma"), "no_se_suma": tr("no se suma"),
            "sin_mapa": tr("No se pudo cargar el mapa (Leaflet). El cálculo sigue.")}


def mostrar(avance, geom_rio, key: str):
    """Dibuja el mapa del proceso con lo que `avance` lleva. Se puede llamar cada segundo: solo viajan los eventos nuevos
    (el navegador dice cuántos lleva) y el mapa no se vuelve a crear."""
    eventos_total = avance.eventos()
    try:
        vistos = int(st.session_state[key]["vistos"])
    except (KeyError, TypeError, ValueError):
        vistos = 0
    if vistos > len(eventos_total):       # un cálculo nuevo con la misma clave: el navegador empieza de cero
        vistos = 0
    lineas = []
    for parte in getattr(geom_rio.simplify(0.0003), "geoms", [geom_rio.simplify(0.0003)]):
        for g in getattr(parte, "geoms", [parte]):
            coords = g.exterior.coords if g.geom_type == "Polygon" else g.coords if g.geom_type == "LineString" else []
            if len(coords) >= 2:
                lineas.append([[round(y, 5), round(x, 5)] for x, y in coords])
    minx, miny, maxx, maxy = geom_rio.bounds
    return _componente()(
        data={"corrida": round(avance.inicio, 3), "rio": lineas, "limites": [[miny, minx], [maxy, maxx]],
              "eventos": eventos_total[vistos:], "textos": _textos()},
        default={"vistos": 0}, key=key, on_vistos_change=lambda: None)
