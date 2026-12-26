"""Reglas lógicas de cuencas (`estudio/reglas_cuenca.py`) sobre el valle sintético. No usa la red."""
import sys
import tempfile
import unittest
from pathlib import Path

from shapely.geometry import LineString

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from estudio import cuenca_rio, reglas_cuenca as rc, terreno  # noqa: E402
from tests.test_cuenca_rio import _linea_wgs84  # noqa: E402
from tests.test_estudio import N, X0, Y0, a_lonlat, valle_con_afluente  # noqa: E402


class Reglas(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dem = valle_con_afluente(Path(cls.tmp.name) / "valle.tif")
        dem = cls.dem
        cls.leer = staticmethod(lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None))
        cls.linea = _linea_wgs84([(f, 30) for f in range(5, N - 2)])
        cls.r = cuenca_rio.calcular(cls.linea, leer_dem=Reglas.leer, carpeta=Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def estados(self, revs):
        return {x.regla: x.estado for x in revs}

    def test_un_rio_bien_delimitado_pasa_las_reglas_1_a_3(self):
        e = self.estados(rc.revisar(self.r, self.linea))
        self.assertEqual(e["Río completo"], rc.PASA)
        self.assertEqual(e["Sin bordes cortados"], rc.PASA if not self.r.cuenca.cortada else rc.FALLA)
        self.assertEqual(e["Desembocadura"], rc.PASA)

    def test_el_aviso_de_llanura_sale_solo_con_el_tramo_bajo_llano(self):
        from unittest import mock
        with mock.patch.object(rc, "pendiente_tramo_bajo", return_value=0.00056):
            rev = rc.revisar_llanura(self.r, self.linea)
        self.assertEqual((rev.regla, rev.estado), ("Tramo bajo llano", rc.AVISA))
        self.assertIn("0,6 m por km", rev.mensaje)
        self.assertIn("drena a otro río", rev.mensaje)
        for pendiente in (0.0012, 0.01, None):         # Teusacá, un río de montaña, un río corto
            with mock.patch.object(rc, "pendiente_tramo_bajo", return_value=pendiente):
                self.assertIsNone(rc.revisar_llanura(self.r, self.linea))
                self.assertNotIn("Tramo bajo llano", self.estados(rc.revisar(self.r, self.linea)))
        with mock.patch.object(rc, "pendiente_tramo_bajo", return_value=0.0004):
            self.assertEqual(self.estados(rc.revisar(self.r, self.linea))["Tramo bajo llano"], rc.AVISA)

    def test_la_pendiente_del_tramo_bajo_se_mide_sobre_el_relieve(self):
        pendiente = rc.pendiente_tramo_bajo(self.r, self.linea)
        self.assertTrue(pendiente is None or pendiente > 0)      # el valle sintético mide menos de 20 km: puede no haber

    def test_cobertura_baja_falla_y_media_avisa(self):
        import copy
        r = copy.copy(self.r)
        r.cobertura_cauce = 0.5
        self.assertEqual(rc.revisar_cobertura(r).estado, rc.FALLA)
        r.cobertura_cauce = 0.9
        self.assertEqual(rc.revisar_cobertura(r).estado, rc.AVISA)

    def test_borde_cortado_falla(self):
        import copy
        r = copy.copy(self.r)
        r.cuenca = copy.copy(self.r.cuenca)
        r.cuenca.cortada, r.cuenca.lados_borde = True, ["este"]
        self.assertEqual(rc.revisar_borde(r).estado, rc.FALLA)

    def test_area_oficial_con_tolerancias(self):
        a = self.r.cuenca.area_km2
        self.assertEqual(rc.revisar_oficial(self.r, area_oficial_km2=a * 1.01)[0].estado, rc.PASA)
        self.assertEqual(rc.revisar_oficial(self.r, area_oficial_km2=a * 1.04)[0].estado, rc.AVISA)
        self.assertEqual(rc.revisar_oficial(self.r, area_oficial_km2=a * 1.30)[0].estado, rc.FALLA)
        self.assertEqual(rc.revisar_oficial(self.r), [])      # sin dato oficial no se inventa una comprobación

    def test_subzona_que_no_contiene_la_cuenca_falla(self):
        u = cuenca_rio.UnidadOficial("A", "Z", "S", 1, 1, 1, area_km2=self.r.cuenca.area_km2 * 0.5,
                                     en_cuenca_km2=self.r.cuenca.area_km2, fraccion_cuenca=1.0, fraccion_subzona=1.0)
        self.assertEqual(rc.revisar_oficial(self.r, unidades=[u])[0].estado, rc.FALLA)

    def test_desembocadura_lejos_del_extremo_avisa_y_mas_lejos_falla(self):
        import copy
        r = copy.copy(self.r)
        r.cuenca = copy.copy(self.r.cuenca)
        p = copy.copy(self.r.cuenca.punto)
        p.y = p.y + 30 * 25          # 25 celdas aguas arriba del extremo bajo
        r.cuenca.punto = p
        self.assertEqual(rc.revisar_desembocadura(r, self.linea).estado, rc.AVISA)
        antes, rc.DIST_DESEMBOCADURA_M = rc.DIST_DESEMBOCADURA_M, (100.0, 300.0)
        try:
            self.assertEqual(rc.revisar_desembocadura(r, self.linea).estado, rc.FALLA)
        finally:
            rc.DIST_DESEMBOCADURA_M = antes

    def test_desnivel_de_extremos_dice_si_el_cauce_nace_junto_al_rio(self):
        from unittest import mock
        import geopandas as gpd
        rio = gpd.GeoSeries([self.linea], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
        x, y = rio.coords[len(rio.coords) // 2]
        cauce = LineString([(x, y + 100), (x, y + 5000)])               # un extremo junto al río, el otro lejos
        with mock.patch.object(rc, "_elevacion", side_effect=[3000.0, 2900.0]):
            self.assertEqual(rc.desnivel_extremos(self.r, cauce, rio), 100.0)     # nace junto al río: positivo
        with mock.patch.object(rc, "_elevacion", side_effect=[2000.0, 2900.0]):
            self.assertEqual(rc.desnivel_extremos(self.r, cauce, rio), -900.0)    # desemboca en el río: negativo
        with mock.patch.object(rc, "_elevacion", return_value=None):
            self.assertIsNone(rc.desnivel_extremos(self.r, cauce, rio))
        cruza = LineString([(x, y + 100), (x + 200, y - 100)])           # los dos extremos tocan el río: no se sabe
        self.assertIsNone(rc.desnivel_extremos(self.r, cruza, rio))

    def test_un_cauce_que_nace_junto_al_rio_se_descarta_sin_bajar_la_confianza(self):
        nace = rc.Afluente("Río Dulce", 30.0, 1.0, 138.9, None, False, "x", 2841.0)
        rv = rc.revision_afluentes([nace])
        self.assertEqual(rv.estado, rc.PASA)
        self.assertIn("nace junto al río", rv.mensaje)
        dudoso = rc.Afluente("Quebrada Y", 4.0, .8, 3.0, None, False, "queda a 2,0 km de la cuenca", -50.0)
        self.assertEqual(rc.revision_afluentes([nace, dudoso]).estado, rc.AVISA)
        self.assertFalse(rc.Afluente("Río Totuí", 20.0, .7, 55.0, None, True, "x", -718.0).nace_junto_al_rio)
        self.assertFalse(rc.Afluente("Llanura", 9.0, .7, 5.0, None, True, "x", 4.0).nace_junto_al_rio)   # dentro de ±10 m: se deja

    def test_la_elevacion_se_lee_del_relieve_y_fuera_de_el_no_hay_dato(self):
        from shapely.geometry import Point
        import geopandas as gpd
        rio = gpd.GeoSeries([self.linea], crs=terreno.CRS_GEOGRAFICO).to_crs(terreno.CRS_TRABAJO).iloc[0]
        x, y = rio.coords[len(rio.coords) // 2]
        self.assertIsInstance(rc._elevacion(self.r, Point(x, y)), float)
        self.assertIsNone(rc._elevacion(self.r, Point(x + 1e6, y)))

    def test_afluente_dentro_de_la_cuenca_no_es_perdido_y_la_revision_lo_dice(self):
        # el afluente del valle sintético (fila 35, desde el oeste) cae dentro de la cuenca: no se marca
        afl = LineString([a_lonlat(X0 + (c + .5) * 30, Y0 - 35.5 * 30) for c in range(0, 30)])
        self.assertEqual(rc.afluentes_perdidos(self.r, self.linea, [("Quebrada X", afl)]), [])
        self.assertEqual(rc.revision_afluentes([]).estado, rc.PASA)
        self.assertEqual(rc.revision_afluentes(None).estado, rc.AVISA)

    def test_revision_de_afluentes_separa_lo_sumado_de_lo_dudoso(self):
        a = rc.Afluente("Río Totuí", 20.0, .7, 55.0, None, True, "x")
        b = rc.Afluente("Quebrada Y", 4.0, .8, 3.0, None, False, "queda a 2,0 km de la cuenca")
        rv = rc.revision_afluentes([a, b])
        self.assertEqual(rv.estado, rc.AVISA)
        self.assertIn("Se sumó la cuenca de Río Totuí", rv.mensaje)
        self.assertIn("Sin sumar por falta de evidencia: Quebrada Y", rv.mensaje)

    def test_cabecera_dentro_de_la_cuenca_no_se_suma(self):
        self.assertIsNone(rc.cabecera_perdida(self.r, self.linea))

    def test_cabecera_no_aplica_si_el_rio_no_es_una_linea(self):
        self.assertIsNone(rc.cabecera_perdida(self.r, self.r.poligono_wgs84()))

    def test_revision_de_la_cabecera_sumada(self):
        a = rc.Afluente(rc.NOMBRE_CABECERA, 2.0, 1.0, 5.0, None, True, "x")
        rv = rc.revision_afluentes([a])
        self.assertEqual(rv.estado, rc.PASA)
        self.assertIn("Se sumó la cabecera del río (5,0 km²)", rv.mensaje)

    def test_tramo_plano_se_explica_en_el_mensaje(self):
        import copy
        r = copy.copy(self.r)
        r.cuenca = copy.copy(self.r.cuenca)
        p = copy.copy(self.r.cuenca.punto)
        p.y = p.y + 30 * 25
        p.fila = p.fila - 25
        r.cuenca.punto = p
        d0, s0 = rc.PLANO_MAX_DESNIVEL_M, rc.PLANO_MAX_PENDIENTE
        try:
            self.assertNotIn("casi plano", rc.revisar_desembocadura(r, self.linea).mensaje)    # 3 % de pendiente: no es plano
            rc.PLANO_MAX_DESNIVEL_M, rc.PLANO_MAX_PENDIENTE = 100.0, 0.5
            self.assertIn("casi plano", rc.revisar_desembocadura(r, self.linea).mensaje)
        finally:
            rc.PLANO_MAX_DESNIVEL_M, rc.PLANO_MAX_PENDIENTE = d0, s0

    def test_nivel_global(self):
        P, A, F = (rc.Revision("x", e, "") for e in (rc.PASA, rc.AVISA, rc.FALLA))
        self.assertEqual(rc.nivel([P]), "alta")
        self.assertEqual(rc.nivel([P, A]), "revisar")
        self.assertEqual(rc.nivel([P, A, F]), "baja")

    def test_proponer_ofrece_cuenca_y_subcuencas_que_suman_igual(self):
        ops = {o.clave: o for o in rc.proponer(self.r, self.linea)}
        self.assertIn("hasta_desembocadura", ops)
        if "subcuencas" in ops:
            s = ops["subcuencas"].subcuencas
            self.assertAlmostEqual(s.tabla["area_km2"].sum(), self.r.cuenca.area_km2, places=6)

    def test_desde_un_lugar_cualquiera_se_busca_el_cauce_mas_cercano(self):
        lon, lat = a_lonlat(X0 + 33 * 30, Y0 - 40 * 30)          # 3 celdas al este del cauce, fila 40
        c = rc.proponer_desde_punto(self.r.flujo, lon, lat, radio_m=300)
        self.assertGreater(c.area_km2, 0.1)
        self.assertLessEqual(c.punto.distancia_m, 300)


if __name__ == "__main__":
    unittest.main()


class CauceQuemado(unittest.TestCase):
    """`estudio/cauce_quemado.py`: el fondo del cauce hundido y cuándo se ofrece la opción."""

    def test_hundir_el_cauce_en_un_valle_sano_casi_no_cambia_la_cuenca(self):
        from estudio import cauce_quemado as cq
        with tempfile.TemporaryDirectory() as tmp:
            dem = valle_con_afluente(Path(tmp) / "valle.tif")
            linea = _linea_wgs84([(f, 30) for f in range(5, N - 2)])
            r = cuenca_rio.calcular(linea, leer_dem=lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None),
                                    carpeta=Path(tmp))
            q = cq.delinear_quemado(r, linea, [])
        self.assertIsNotNone(q)
        self.assertIsNone(q["receptor"])
        self.assertAlmostEqual(q["cuenca"].area_km2 / r.cuenca.area_km2, 1.0, delta=0.15)
        self.assertGreaterEqual(q["cobertura"], 0.9)

    def test_los_extremos_propuestos_son_el_punto_mas_bajo_y_el_mas_lejano(self):
        from estudio import cauce_quemado as cq
        with tempfile.TemporaryDirectory() as tmp:
            dem = valle_con_afluente(Path(tmp) / "valle.tif")
            linea = _linea_wgs84([(f, 30) for f in range(5, N - 2)])
            r = cuenca_rio.calcular(linea, leer_dem=lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None),
                                    carpeta=Path(tmp))
            ext = cq.extremos_del_trazo(r, linea)
            self.assertIsNotNone(ext)
            fin_calc = r.desembocadura_wgs84
            # el final propuesto queda junto a la desembocadura calculada (el río baja hacia ahí)
            self.assertLess(abs(ext["fin"][1] - fin_calc[1]) + abs(ext["fin"][0] - fin_calc[0]), 0.02)
            self.assertGreater(abs(ext["inicio"][1] - ext["fin"][1]) + abs(ext["inicio"][0] - ext["fin"][0]), 0.01)
            q = cq.delinear_quemado(r, linea, [], fin_wgs84=ext["fin"])      # el final marcado se respeta
            self.assertIsNotNone(q)
            self.assertAlmostEqual(q["cuenca"].area_km2 / r.cuenca.area_km2, 1.0, delta=0.15)

    def test_distancia_por_el_cauce_sigue_la_mascara(self):
        import numpy as np
        from estudio import cauce_quemado as cq
        m = np.zeros((5, 8), bool)
        m[2, :] = True
        m[1, 3] = True
        d = cq.distancia_por_el_cauce(m, (2, 0))
        self.assertEqual(list(d[2]), [0, 1, 2, 3, 4, 5, 6, 7])
        self.assertAlmostEqual(d[1, 3], 2 + 2 ** 0.5)
        self.assertTrue(np.isinf(d[0, 0]))                    # fuera del cauce no se llega

    def test_el_fondo_no_sube_hacia_aguas_abajo_y_respeta_el_tope(self):
        import numpy as np
        from estudio import cauce_quemado as cq
        m = np.zeros((3, 8), bool)
        m[1, :] = True
        z = np.full(m.shape, 100.0, dtype="float32")
        z[1, :] = [100, 101, 102, 103, 102, 105, 106, 107]    # un hoyo (102) aguas arriba del montículo (103)
        d = cq.distancia_por_el_cauce(m, (1, 0))
        piso = cq.fondo_sin_subir(m, d, z)[1]
        self.assertTrue(all(piso[i] <= piso[i + 1] for i in range(7)))   # nunca más bajo aguas aguas arriba
        self.assertTrue(all(piso[i] <= z[1, i] - cq.BAJA_M for i in range(8)))
        z[1, 7] = 1000.0                                      # un terreno altísimo: el fondo no baja más del tope
        piso = cq.fondo_sin_subir(m, d, z)[1]
        self.assertTrue(all(piso[i] >= z[1, i] - cq.TOPE_M for i in range(8)))

    def test_el_receptor_es_el_cauce_con_nombre_mucho_mas_largo_que_toca_al_rio(self):
        from estudio import cauce_quemado as cq
        rio = _linea_wgs84([(f, 30) for f in range(5, 40)])
        largo = _linea_wgs84([(40, c) for c in range(0, 80)])
        corto = _linea_wgs84([(40, 20), (41, 22)])
        self.assertIsNone(cq.receptor_del_rio(rio, [("Quebrada", corto), (None, largo)]))
        self.assertIsNone(cq.receptor_del_rio(rio, [("Lejos", _linea_wgs84([(300, c) for c in range(0, 80)]))]))
        rec = cq.receptor_del_rio(rio, [("Río Grande", largo)])
        self.assertEqual(rec[0] if rec else None, "Río Grande")

    def test_solo_se_ofrece_si_la_desembocadura_falla_y_mejora(self):
        from unittest import mock
        from estudio import cuenca_rio as cr
        rio = _linea_wgs84([(f, 30) for f in range(5, 40)])
        r = mock.Mock()
        with mock.patch.object(rc, "revisar_desembocadura", return_value=rc.Revision("Desembocadura", rc.PASA, "")), \
                mock.patch.object(cr, "lineas_igac", side_effect=AssertionError("no debe pedir cauces si pasa")):
            self.assertIsNone(cr._cuenca_quemada(r, rio))
        with mock.patch.object(rc, "revisar_desembocadura", return_value=rc.Revision("Desembocadura", rc.FALLA, "")), \
                mock.patch.object(cr, "lineas_igac", return_value=None):
            self.assertIsNone(cr._cuenca_quemada(r, rio))     # sin cauces del IGAC no hay qué hundir

    def test_tambien_se_prueba_si_solo_avisa_y_el_rio_no_queda_completo(self):
        from unittest import mock
        from estudio import cuenca_rio as cr
        rio = _linea_wgs84([(f, 30) for f in range(5, 40)])
        avisa = rc.Revision("Desembocadura", rc.AVISA, "")
        with mock.patch.object(rc, "revisar_desembocadura", return_value=avisa), \
                mock.patch.object(rc, "revisar_cobertura", return_value=rc.Revision("Río completo", rc.PASA, "")), \
                mock.patch.object(cr, "lineas_igac", side_effect=AssertionError("avisa con río completo: no se prueba")):
            self.assertIsNone(cr._cuenca_quemada(mock.Mock(), rio))
        with mock.patch.object(rc, "revisar_desembocadura", return_value=avisa), \
                mock.patch.object(rc, "revisar_cobertura", return_value=rc.Revision("Río completo", rc.AVISA, "")), \
                mock.patch.object(cr, "lineas_igac", return_value=None) as pedir:
            self.assertIsNone(cr._cuenca_quemada(mock.Mock(), rio))
            pedir.assert_called_once()                         # sí intentó: avisa y el río no queda completo

    def test_un_fallo_adentro_no_tumba_la_cuenca_normal(self):
        from unittest import mock
        from estudio import cauce_quemado, cuenca_rio as cr
        rio = _linea_wgs84([(f, 30) for f in range(5, 40)])
        with mock.patch.object(rc, "revisar_desembocadura", return_value=rc.Revision("Desembocadura", rc.FALLA, "")), \
                mock.patch.object(cr, "lineas_igac", return_value=[]), \
                mock.patch.object(cauce_quemado, "delinear_quemado", side_effect=ValueError("x")):
            self.assertIsNone(cr._cuenca_quemada(mock.Mock(), rio))

    def test_la_opcion_q_sale_con_su_letra(self):
        from shapely.geometry import box
        base = box(0, 0, 1, 1)
        q = {"poligono": box(0, 0, 1, 2), "area_km2": 20.0, "receptor": "Río Bogotá"}
        ops = cuenca_rio._opciones(base, 10.0, base, 10.0, None, None, q)
        self.assertEqual([o["clave"] for o in ops], ["A", "B"])
        self.assertIn("Río Bogotá", ops[1]["detalle"])
        self.assertEqual(ops[1]["area_km2"], 20.0)
        self.assertEqual([o["clave"] for o in cuenca_rio._opciones(base, 10.0, base, 10.0, None, None)], ["A"])


class RioPartido(unittest.TestCase):
    def test_otro_tramo_con_el_mismo_nombre_cerca_avisa(self):
        from shapely.geometry import LineString
        from estudio import reglas_cuenca as rc
        rio = LineString([(-75.0, 6.0), (-75.0, 6.2)])
        cerca = LineString([(-75.0, 6.25), (-75.0, 6.45)])        # a ~5 km, ~22 km de largo
        lejos = LineString([(-75.0, 7.5), (-75.0, 7.9)])          # a más de 15 km
        corto = LineString([(-75.0, 6.21), (-75.0, 6.22)])        # ~1 km: no cuenta
        r = rc.revisar_rio_partido(rio, [cerca, lejos, corto])
        self.assertEqual(r.estado, rc.AVISA)
        self.assertEqual(r.regla, "Río partido")
        self.assertIn("1 tramo más", r.mensaje)
        self.assertIsNone(rc.revisar_rio_partido(rio, [lejos, corto]))
        self.assertIsNone(rc.revisar_rio_partido(rio, None))
