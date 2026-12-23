"""Buscador de rios por nombre (`modules/buscador_rios.py`). El servicio del IDEAM se simula: nada sale a internet."""
import pytest
from shapely.geometry import LineString, Polygon

from modules import buscador_rios as b


def _linea(x0, y0, x1, y1):
    return LineString([(x0, y0), (x1, y1)])


def test_normalizar_quita_tildes_mayusculas_y_signos():
    assert b.normalizar("  Río   TEUSACÁ ") == "rio teusaca"
    assert b.normalizar("Caño La Bogotana (Agujón)") == "cano la bogotana agujon"
    assert b.normalizar(None) == ""


def test_la_consulta_ignora_tildes_y_palabras_de_tipo():
    # las vocales pasan a «_» (cualquier letra), asi «Bogotá» y «Bogota» dan la misma condicion
    assert b.clausula_where("Bogotá") == b.clausula_where("bogota") == "UPPER(nombre_geografico) LIKE '%B_G_T_%'"
    assert b.clausula_where("Río Teusacá") == "UPPER(nombre_geografico) LIKE '%T__S_C_%'"
    assert " AND " in b.clausula_where("La Honda azul")


def test_muy_corto_no_se_busca():
    assert b.clausula_where("río") is None
    assert b.clausula_where("a") is None
    with pytest.raises(b.ErrorBusqueda):
        b.buscar("rio")


def test_homonimos_lejanos_son_candidatos_distintos_y_los_tramos_que_se_tocan_se_unen():
    entidades = [("drenaje", "Río Negro", _linea(-74, 4, -74, 4.1)),
                 ("drenaje", "Río Negro", _linea(-74, 4.1, -74, 4.2)),        # toca al anterior: el mismo rio
                 ("drenaje", "Río Negro", _linea(-70, 6, -70, 6.05)),         # otro rio con el mismo nombre
                 ("drenaje", "Quebrada Negra", _linea(-74, 4, -74, 4.1))]
    cands = b.candidatos("rio negro", entidades)
    assert [round(c["tamano"]) for c in cands] == [22, 6]                       # grande primero
    assert all(c["nombre"] == "Río Negro" for c in cands)


def test_el_nombre_exacto_va_primero_aunque_otro_sea_mas_grande():
    entidades = [("drenaje", "Quebrada Bogotá Grande", _linea(-74, 4, -74, 6)),
                 ("drenaje", "Río Bogotá", _linea(-73, 4, -73, 4.1))]
    assert [c["nombre"] for c in b.candidatos("bogota", entidades)][0] == "Río Bogotá"


def test_una_laguna_se_mide_en_km2_y_un_rio_en_km():
    laguna = Polygon([(-72.9, 5.5), (-72.9, 5.6), (-72.8, 5.6), (-72.8, 5.5)])
    cands = b.candidatos("tota", [("laguna", "Laguna de Tota", laguna), ("drenaje", "Río Tota", _linea(-73, 5, -73, 5.1))])
    por_nombre = {c["nombre"]: c for c in cands}
    assert not por_nombre["Laguna de Tota"]["es_linea"] and "km²" in b.etiqueta(por_nombre["Laguna de Tota"])
    assert por_nombre["Río Tota"]["es_linea"] and b.etiqueta(por_nombre["Río Tota"]).endswith("O")
    assert " km · " in b.etiqueta(por_nombre["Río Tota"])


def test_un_rio_como_area_es_un_poligono_con_franja():
    (c,) = b.candidatos("teusaca", [("drenaje", "Río Teusacá", _linea(-74, 4, -74, 4.1))])
    area = b.como_area(c)
    geom = area.geometry.iloc[0]
    assert geom.geom_type == "Polygon" and area.crs.to_epsg() == 4326
    ancho = geom.bounds[2] - geom.bounds[0]
    assert 0.0015 < ancho < 0.0025          # ~200 m en grados


def test_una_laguna_como_area_es_su_poligono():
    laguna = Polygon([(-72.9, 5.5), (-72.9, 5.6), (-72.8, 5.6), (-72.8, 5.5)])
    (c,) = b.candidatos("tota", [("laguna", "Laguna de Tota", laguna)])
    assert b.como_area(c).geometry.iloc[0].equals(laguna)


def test_buscar_junta_las_capas_y_avisa_si_el_servicio_cae(monkeypatch):
    llamadas = []

    def falso(capa, where):
        llamadas.append(capa)
        nombre = {0: "Río Teusacá", 4: "Laguna Teusacá"}.get(capa)
        geo = {"type": "LineString", "coordinates": [[-74, 4], [-74, 4.1]]} if capa == 0 else \
            {"type": "Polygon", "coordinates": [[[-74, 4], [-74, 4.1], [-73.9, 4.1], [-74, 4]]]}
        return ([{"properties": {"nombre_geografico": nombre}, "geometry": geo}] if nombre else []), False

    monkeypatch.setattr(b, "_consultar", falso)
    cands, truncado, incompleta = b.buscar("Teusacá")
    assert sorted(llamadas) == sorted(b.CAPAS) and not truncado and not incompleta
    assert {c["tipo"] for c in cands} == {"drenaje", "laguna"}

    def caido(capa, where):
        raise b.requests.ConnectionError("sin red")

    monkeypatch.setattr(b, "_consultar", caido)
    with pytest.raises(b.ErrorBusqueda):
        b.buscar("Teusacá")


def test_si_una_capa_cae_se_avisa_que_la_busqueda_quedo_incompleta(monkeypatch):
    def falso(capa, where):
        if capa == 4:
            raise b.requests.Timeout("colgada")
        geo = {"type": "LineString", "coordinates": [[-74, 4], [-74, 4.1]]}
        return ([{"properties": {"nombre_geografico": "Río Teusacá"}, "geometry": geo}] if capa == 0 else []), False

    monkeypatch.setattr(b, "_consultar", falso)
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    cands, _, incompleta = b.buscar("Teusacá")
    assert incompleta and [c["nombre"] for c in cands] == ["Río Teusacá"]
    assert all(c["incompleta"] for c in cands)      # el rio sabe que vino de una busqueda incompleta


def test_una_capa_que_falla_una_vez_se_vuelve_a_pedir_y_la_busqueda_queda_completa(monkeypatch):
    intentos = {"n": 0}

    def falso(capa, where):
        if capa == 0:
            intentos["n"] += 1
            if intentos["n"] == 1:
                raise b.requests.Timeout("colgada")
        geo = {"type": "LineString", "coordinates": [[-74, 4], [-74, 4.1]]}
        return ([{"properties": {"nombre_geografico": "Río Teusacá"}, "geometry": geo}] if capa == 0 else []), False

    monkeypatch.setattr(b, "_consultar", falso)
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    cands, _, incompleta = b.buscar("Teusacá")
    assert not incompleta and intentos["n"] == 2 and not cands[0]["incompleta"]


def test_las_capas_se_consultan_a_la_vez(monkeypatch):
    import threading
    import time
    en_vuelo, pico, cerrojo = [0], [0], threading.Lock()

    def lento(capa, where):
        with cerrojo:
            en_vuelo[0] += 1
            pico[0] = max(pico[0], en_vuelo[0])
        time.sleep(.15)
        with cerrojo:
            en_vuelo[0] -= 1
        return [], False

    monkeypatch.setattr(b, "_consultar", lento)
    inicio = time.time()
    assert b.buscar("Teusacá")[0] == []
    assert pico[0] == len(b.CAPAS) and time.time() - inicio < .15 * len(b.CAPAS) * .7


def test_el_indice_trae_los_nombres_de_las_cuatro_clases():
    tipos = {t for _, _, t in b.indice()}
    assert tipos == set(b.TIPOS) and len(b.indice()) > 30000


def test_sugerir_ignora_tildes_y_pone_primero_el_nombre_igual():
    assert b.sugerir("teusaca")[0] == ("Río Teusacá", "drenaje")
    assert b.sugerir("rio bog")[0] == ("Río Bogotá", "drenaje")        # empieza a escribir: ya sale
    assert ("Laguna de Tota", "laguna") in b.sugerir("tota")
    assert b.sugerir("t") == [] and b.sugerir("") == [] and len(b.sugerir("negro")) <= b.MAX_SUGERENCIAS


def test_sugerir_sin_el_archivo_no_falla(monkeypatch):
    monkeypatch.setattr(b, "RUTA_INDICE", "/no/existe.csv")
    b.indice.cache_clear()
    try:
        assert b.sugerir("teusaca") == []
    finally:
        b.indice.cache_clear()


def test_buscar_con_tipo_solo_consulta_esas_capas_y_con_exacto_descarta_parecidos(monkeypatch):
    llamadas = []

    def falso(capa, where):
        llamadas.append(capa)
        geo = {"type": "LineString", "coordinates": [[-74, 4], [-74, 4.1]]}
        return [{"properties": {"nombre_geografico": n}, "geometry": geo}
                for n in ("Río Negro", "Quebrada Negro Grande")], False

    monkeypatch.setattr(b, "_consultar", falso)
    cands, _, _ = b.buscar("Río Negro", ("drenaje",), exacto=True)
    assert sorted(llamadas) == [0, 1]
    assert {c["nombre"] for c in cands} == {"Río Negro"}


def test_unir_pone_primero_los_rios_con_el_nombre_pedido_y_junta_los_avisos():
    rio = b.candidatos("tota", [("drenaje", "Río Tota", _linea(-73, 5, -73, 5.1))])
    laguna = b.candidatos("tota", [("laguna", "Laguna de Tota", Polygon([(-72.9, 5.5), (-72.9, 5.6), (-72.8, 5.6),
                                                                         (-72.8, 5.5)]))])
    cands, truncado, incompleta = b.unir("tota", (rio, False, False), (laguna, True, True))
    assert [c["nombre"] for c in cands] == ["Río Tota", "Laguna de Tota"]      # el nombre igual a «tota» (rio) primero
    assert truncado and incompleta


def test_si_el_servidor_falla_a_ratos_se_reintenta_y_se_logra(monkeypatch):
    llamadas = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"features": []}

    def get(url, params=None, timeout=None):
        llamadas.append(url)
        if len(llamadas) < b.INTENTOS:
            raise b.requests.Timeout("lento")
        return Resp()

    monkeypatch.setattr(b.requests, "get", get)
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    assert b._consultar(0, "1=1") == ([], False) and len(llamadas) == b.INTENTOS


def test_si_ninguna_capa_responde_el_mensaje_dice_por_que(monkeypatch):
    monkeypatch.setattr(b.requests, "get", lambda *a, **k: (_ for _ in ()).throw(b.requests.Timeout("lento")))
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    with pytest.raises(b.ErrorBusqueda, match="tiempo agotado"):
        b.buscar("Caucayá")
