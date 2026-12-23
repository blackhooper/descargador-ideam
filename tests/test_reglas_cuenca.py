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
