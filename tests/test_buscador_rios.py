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
    cands, truncado = b.buscar("Teusacá")
    assert sorted(llamadas) == sorted(b.CAPAS) and not truncado
    assert {c["tipo"] for c in cands} == {"drenaje", "laguna"}

    def caido(capa, where):
        raise b.requests.ConnectionError("sin red")

    monkeypatch.setattr(b, "_consultar", caido)
    with pytest.raises(b.ErrorBusqueda):
        b.buscar("Teusacá")
