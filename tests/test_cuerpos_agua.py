"""Cuerpos de agua por departamento o municipio (`modules/cuerpos_agua.py`). El servicio del IDEAM se simula."""
import pytest
from shapely.geometry import LineString, Polygon

from modules import cuerpos_agua as c


def _linea(*puntos):
    return LineString(puntos)


ZONA = Polygon([(0, 0), (0, 1), (1, 1), (1, 0)])


def test_recortar_deja_lo_de_adentro_corta_lo_que_cruza_y_descarta_lo_de_afuera():
    dentro = ("drenaje", "Quebrada A", _linea((.1, .1), (.2, .2)))
    cruza = ("drenaje", None, _linea((.5, .5), (1.5, .5)))
    fuera = ("drenaje", "Quebrada B", _linea((2, 2), (3, 3)))
    salida = c.recortar([dentro, cruza, fuera], ZONA)
    assert [n for _, n, _ in salida] == ["Quebrada A", None]
    assert salida[1][2].bounds == (.5, .5, 1.0, .5)


def test_resumen_cuenta_cuantos_tienen_nombre():
    entidades = [("drenaje", "A", _linea((0, 0), (1, 1))), ("drenaje", None, _linea((0, 0), (1, 1))),
                 ("laguna", None, ZONA)]
    assert c.resumen(entidades) == {"drenaje": (2, 1), "laguna": (1, 0)}


def test_cuerpos_de_agua_une_las_capas_y_avisa_si_una_no_responde(monkeypatch):
    def capa(n, caja):
        if n == 4:
            raise c.requests.ConnectionError("colgada")
        if n == 0:
            return [{"properties": {"nombre_geografico": " Río Sin Tilde "},
                     "geometry": {"type": "LineString", "coordinates": [[.1, .1], [.2, .2]]}},
                    {"properties": {"nombre_geografico": None},
                     "geometry": {"type": "LineString", "coordinates": [[.3, .3], [.4, .4]]}}], True
        return [], False
    monkeypatch.setattr(c, "_consultar_capa", capa)
    entidades, truncado, incompleta = c.cuerpos_de_agua(ZONA)
    assert truncado and incompleta
    assert sorted(n or "" for _, n, _ in entidades) == ["", "Río Sin Tilde"]


def test_si_ninguna_capa_responde_es_un_error_para_el_usuario(monkeypatch):
    def capa(n, caja):
        raise c.requests.ConnectionError("caido")
    monkeypatch.setattr(c, "_consultar_capa", capa)
    with pytest.raises(c.ErrorBusqueda):
        c.cuerpos_de_agua(ZONA)


def test_una_pagina_corta_es_una_sola_consulta_y_una_llena_trae_el_resto_a_la_vez(monkeypatch):
    paginas = []

    def pagina(capa, caja, desplazo):
        paginas.append(desplazo)
        return [{"geometry": None}] * (c.POR_PAGINA if desplazo < 2 * c.POR_PAGINA else 5)

    monkeypatch.setattr(c, "_consultar_pagina", pagina)
    monkeypatch.setattr(c, "_pedir", lambda url, params: {"count": 2 * c.POR_PAGINA + 5})
    hallados, truncada = c._consultar_capa(0, (0, 0, 1, 1))
    assert sorted(paginas) == [0, 1000, 2000] and len(hallados) == 2005 and not truncada
    paginas.clear()
    monkeypatch.setattr(c, "_consultar_pagina", lambda *a: [])
    assert c._consultar_capa(0, (0, 0, 1, 1)) == ([], False)


def test_la_lista_de_departamentos_y_municipios_sale_sin_tildes_en_orden(monkeypatch):
    c._lista_municipios.cache_clear()
    filas = [("25001", "Ágreda", "Cundinamarca"), ("25002", "Zipa", "Cundinamarca"), ("25003", "Abejorral", "Cundinamarca"),
             ("05001", "Medellín", "Antioquia"), ("99999", "Rara", "N/A")]
    monkeypatch.setattr(c, "_pedir", lambda url, params: {"features": [
        {"attributes": {"num_dane": a, "nom_mpio": b, "nom_dpto": d}} for a, b, d in filas]})
    assert c.departamentos() == ["Antioquia", "Cundinamarca"]
    assert [m for _, m in c.municipios("Cundinamarca")] == ["Abejorral", "Ágreda", "Zipa"]
    c._lista_municipios.cache_clear()


def test_el_mapa_se_dibuja_con_cuerpos_con_y_sin_nombre():
    from modules import map_view
    entidades = [("drenaje", "Quebrada A", _linea((.1, .1), (.2, .2))), ("drenaje", None, _linea((.3, .3), (.4, .4))),
                 ("laguna", "Laguna X", Polygon([(.5, .5), (.5, .6), (.6, .6)]))]
    html = map_view.mapa_cuerpos_de_agua(ZONA, entidades).get_root().render()
    assert "Quebrada A" in html and "Laguna X" in html


def test_el_servidor_inestable_se_reintenta_y_el_mensaje_dice_la_causa(monkeypatch):
    import requests
    llamadas = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"features": []}

    def get(url, params=None, timeout=None):
        llamadas.append(url)
        if len(llamadas) < c.INTENTOS:
            raise requests.Timeout("lento")
        return Resp()

    monkeypatch.setattr(c.requests, "get", get)
    monkeypatch.setattr(c.time, "sleep", lambda s: None)
    assert c._pedir("http://x", {}) == {"features": []} and len(llamadas) == c.INTENTOS

    c._lista_municipios.cache_clear()
    monkeypatch.setattr(c.requests, "get", lambda *a, **k: (_ for _ in ()).throw(requests.Timeout("lento")))
    with pytest.raises(c.ErrorBusqueda, match="tiempo agotado"):
        c.departamentos()
