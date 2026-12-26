"""Cuenca propia de un río (`estudio/cuenca_rio.py`) sobre un valle sintético. No usa la red."""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import LineString, Polygon
from shapely.ops import transform as _transform
from pyproj import Transformer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from estudio import cuenca_rio, terreno  # noqa: E402
from tests.test_estudio import N, X0, Y0, a_lonlat, valle_con_afluente  # noqa: E402


def _linea_wgs84(celdas):
    """Línea en WGS84 por el centro de las celdas [(fila, columna)] del valle de prueba."""
    return LineString([a_lonlat(X0 + (c + .5) * 30, Y0 - (f + .5) * 30) for f, c in celdas])


class Desembocadura(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dem = valle_con_afluente(Path(self.tmp.name) / "valle.tif")
        self.flujo = terreno.acondicionar(self.dem, robusto=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_la_desembocadura_es_el_extremo_de_aguas_abajo_sin_importar_el_orden_de_la_linea(self):
        for celdas in ([(f, 30) for f in range(5, N - 2)], [(f, 30) for f in range(N - 3, 4, -1)]):
            punto, _ = cuenca_rio.ubicar_desembocadura(self.flujo, _linea_wgs84(celdas))
            self.assertGreaterEqual(punto.fila, N - 8)     # aguas abajo, no en la cabecera
            self.assertEqual(punto.columna, 30)

    def test_el_agua_que_pasa_al_rio_receptor_termina_el_recorrido(self):
        # Cuatro celdas en fila (0 a 3): 0, 1 y 2 son del río (plano True) y la 3 es del receptor (acumulación 10 veces
        # mayor). El recorrido debe terminar en la 2, sin pasar a la 3, aunque la 3 esté dentro de las celdas del río.
        destino = np.array([1, 2, 3, -1])
        plano = np.array([True, True, True, True])
        acc = np.array([5.0, 6.0, 7.0, 70.0])
        self.assertEqual(cuenca_rio._siguiente_del_rio(0, destino, plano, acc, 3.0), 1)
        self.assertEqual(cuenca_rio._siguiente_del_rio(2, destino, plano, acc, 3.0), -1)
        # un afluente que solo duplica la acumulación no corta el recorrido
        acc2 = np.array([5.0, 6.0, 7.0, 14.0])
        self.assertEqual(cuenca_rio._siguiente_del_rio(2, destino, plano, acc2, 3.0), 3)

    def test_el_tope_de_acumulacion_corta_un_receptor_que_solo_parece_2_veces_mayor(self):
        # el receptor (celda 3) solo multiplica por 2,5, menos que el salto de 3, pero pasa del tope de la línea del río
        destino = np.array([1, 2, 3, -1])
        plano = np.array([True, True, True, True])
        acc = np.array([5.0, 6.0, 7.0, 17.5])
        self.assertEqual(cuenca_rio._siguiente_del_rio(2, destino, plano, acc, 3.0), 3)
        self.assertEqual(cuenca_rio._siguiente_del_rio(2, destino, plano, acc, 3.0, tope=1.5 * 7.0), -1)

    def test_un_hueco_de_la_linea_no_es_el_final_del_rio(self):
        # celdas 0 y 3 son del río y las intermedias no: el agua vuelve al río, así que el hueco se salta
        destino = np.array([1, 2, 3, -1])
        plano = np.array([True, False, False, True])
        acc = np.array([5.0, 6.0, 7.0, 8.0])
        self.assertEqual(cuenca_rio._siguiente_del_rio(0, destino, plano, acc, 3.0), 3)

    def test_la_cuenca_cubre_el_rio(self):
        cuenca = terreno.delinear(self.flujo, cuenca_rio.ubicar_desembocadura(
            self.flujo, _linea_wgs84([(f, 30) for f in range(5, N - 2)]))[0])
        self.assertGreater(cuenca.area_km2, 1.0)


class Calculo(unittest.TestCase):
    def test_calcular_con_un_modelo_propio_y_sin_red(self):
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            linea = _linea_wgs84([(f, 30) for f in range(5, N - 2)])
            r = cuenca_rio.calcular(linea, leer_dem=lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None),
                                    carpeta=Path(t))
            self.assertGreater(r.cobertura_cauce, 0.8)
            self.assertGreater(r.cuenca.area_km2, 1.0)
            self.assertTrue(r.poligono_wgs84().contains(linea.interpolate(.5, normalized=True)))

    def test_la_cuenca_completa_trae_las_revisiones_de_las_reglas(self):
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            linea = _linea_wgs84([(f, 30) for f in range(5, N - 2)])
            from unittest import mock
            with mock.patch.object(cuenca_rio, "zonificacion", side_effect=terreno.ErrorTerreno("sin red")), \
                    mock.patch.object(cuenca_rio, "lineas_igac", return_value=[]):
                d = cuenca_rio.cuenca_completa(linea, leer_dem=lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None),
                                               carpeta=Path(t))
            self.assertIn(d["nivel"], ("alta", "revisar", "baja"))
            self.assertIn("Río completo", [x["regla"] for x in d["revisiones"]])
            self.assertEqual(d["afluentes"], [])
            self.assertEqual(d["area_km2"], d["area_base_km2"])

    def test_un_trazo_incompleto_baja_la_confianza_y_dice_por_que(self):
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            linea = _linea_wgs84([(f, 30) for f in range(5, N - 2)])
            from unittest import mock
            with mock.patch.object(cuenca_rio, "zonificacion", side_effect=terreno.ErrorTerreno("sin red")), \
                    mock.patch.object(cuenca_rio, "lineas_igac", return_value=[]):
                d = cuenca_rio.cuenca_completa(linea, trazo_incompleto=True, carpeta=Path(t),
                                               leer_dem=lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None))
            rev = {x["regla"]: x for x in d["revisiones"]}
            self.assertEqual(rev["Trazo del río"]["estado"], "avisa")
            self.assertIn(d["nivel"], ("revisar", "baja"))

    def test_opciones_a_b_c(self):
        from shapely.geometry import box
        from estudio import reglas_cuenca as rc
        base, bloque, dudoso = box(0, 0, 1, 1), box(1, 0, 2, 1), box(2, 0, 3, 1)

        def af(nombre, poly, clara):
            c = terreno.Cuenca(poly, None, None, 1.0, 1, 0, 0, False, [])
            return rc.Afluente(nombre, 5.0, .8, 1.0, c, clara, "x")
        sin = cuenca_rio._opciones(base, 100.0, base, 100.0, [])
        self.assertEqual([o["clave"] for o in sin], ["A"])
        todo = cuenca_rio._opciones(base, 100.0, base.union(bloque), 110.0, [af("Totuí", bloque, True), af("Q", dudoso, False)])
        self.assertEqual([o["clave"] for o in todo], ["A", "B", "C"])
        self.assertEqual([o["area_km2"] for o in todo], [110.0, 100.0, 111.0])
        self.assertIn("Totuí", todo[0]["detalle"])

    def test_opcion_de_tramo_plano_va_al_final_con_letras_seguidas(self):
        from shapely.geometry import box
        base, llanura = box(0, 0, 1, 1), box(1, 0, 2, 1)
        plano = {"poligono": llanura, "area_km2": 14.5, "tramo_km": 3.0}
        o = cuenca_rio._opciones(base, 372.0, base, 372.0, [], plano)
        self.assertEqual([x["clave"] for x in o], ["A", "B"])
        self.assertEqual(o[1]["area_km2"], 386.5)
        self.assertIn("estimado", o[1]["detalle"])
        self.assertIn("3,0 km", o[1]["detalle"])

    def test_lineas_igac_reintenta_y_devuelve_none_si_el_servicio_no_responde(self):
        import requests
        from unittest import mock
        from shapely.geometry import box
        llamadas = []

        def cae(*a, **k):
            llamadas.append(1)
            raise requests.ConnectionError()
        with mock.patch("time.sleep"):
            self.assertIsNone(cuenca_rio.lineas_igac(box(-74, 4, -73.9, 4.1), post=cae, reintentos=3))
        self.assertEqual(len(llamadas), 6)      # 3 intentos en cada una de las 2 capas


    def test_lineas_igac_pide_los_identificadores_y_luego_las_geometrias_por_lotes(self):
        from unittest import mock
        from shapely.geometry import box
        consultas = []

        class Resp:
            def __init__(self, datos):
                self.datos = datos

            def raise_for_status(self):
                pass

            def json(self):
                return self.datos

        def servicio(url, data=None, timeout=None):
            consultas.append(data)
            if data.get("returnIdsOnly"):
                return Resp({"objectIds": list(range(1, 451)) if url.endswith("/0/query") else []})
            ids = [int(i) for i in data["objectIds"].split(",")]
            return Resp({"features": [{"properties": {"nombre_geografico": f"Q{i}"}, "geometry": {
                "type": "LineString", "coordinates": [[-74, 4], [-73.99, 4.01]]}} for i in ids]})
        lineas = cuenca_rio.lineas_igac(box(-74, 4, -73.9, 4.1), post=servicio)
        self.assertEqual(len(lineas), 450)
        por_lotes = [c for c in consultas if "objectIds" in c]
        self.assertEqual(len(por_lotes), 3)                 # 450 cauces en lotes de 200
        self.assertTrue(all("resultOffset" not in c for c in consultas))

    def _servicio(self, recorta=None, corta_ids=False):
        class Resp:
            def __init__(self, datos):
                self.datos = datos

            def raise_for_status(self):
                pass

            def json(self):
                return self.datos

        def servicio(url, data=None, timeout=None):
            if data.get("returnIdsOnly"):
                d = {"objectIds": list(range(1, 11)) if url.endswith("/0/query") else []}
                if corta_ids:
                    d["exceededTransferLimit"] = True
                return Resp(d)
            ids = [int(i) for i in data["objectIds"].split(",")]
            if recorta:
                ids = [i for i in ids if i != 7]    # el servicio responde bien, pero nunca devuelve el cauce 7
            return Resp({"features": [{"properties": {"nombre_geografico": f"Q{i}"}, "geometry": {
                "type": "LineString", "coordinates": [[-74, 4], [-73.99, 4.01]]}} for i in ids]})
        return servicio

    def test_lineas_igac_no_da_por_completa_una_respuesta_recortada(self):
        from shapely.geometry import box
        informe = {}
        self.assertIsNone(cuenca_rio.lineas_igac(box(-74, 4, -73.9, 4.1), post=self._servicio(recorta=True), informe=informe))
        self.assertIn("sin algunos cauces", informe["motivo"])

    def test_lineas_igac_no_da_por_completa_una_lista_cortada_por_el_servicio(self):
        from shapely.geometry import box
        informe = {}
        self.assertIsNone(cuenca_rio.lineas_igac(box(-74, 4, -73.9, 4.1), post=self._servicio(corta_ids=True), informe=informe))
        self.assertIn("cortó", informe["motivo"])

    def test_lineas_igac_completa_deja_el_informe_sin_motivo(self):
        from shapely.geometry import box
        informe = {}
        self.assertEqual(len(cuenca_rio.lineas_igac(box(-74, 4, -73.9, 4.1), post=self._servicio(), informe=informe)), 10)
        self.assertEqual((informe["esperados"], informe["recibidos"], informe["motivo"]), (10, 10, None))

    def test_lineas_igac_se_rinde_al_pasar_el_plazo_total(self):
        from shapely.geometry import box
        self.assertIsNone(cuenca_rio.lineas_igac(box(-74, 4, -73.9, 4.1), post=lambda *a, **k: 1 / 0, plazo_total_s=-1))


class AvanceVisible(unittest.TestCase):
    def test_los_pasos_se_marcan_en_orden_y_al_repetir_uno_los_siguientes_vuelven_a_pendiente(self):
        a = cuenca_rio.Avance()
        a.paso("relieve", "descargando")
        a.paso("preparar")
        pasos, _, _ = a.instantanea()
        self.assertEqual([p["estado"] for p in pasos], ["hecho", "activo", "pendiente", "pendiente", "pendiente", "pendiente"])
        a.paso("relieve", "ampliada")           # la cuenca tocó el borde: se vuelve a leer
        pasos, _, _ = a.instantanea()
        self.assertEqual([p["estado"] for p in pasos], ["activo", "pendiente", "pendiente", "pendiente", "pendiente", "pendiente"])
        a.terminar()
        self.assertTrue(all(p["estado"] == "hecho" for p in a.instantanea()[0]))

    def test_calcular_informa_la_ventana_la_desembocadura_y_la_cuenca(self):
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            a = cuenca_rio.Avance()
            cuenca_rio.calcular(_linea_wgs84([(f, 30) for f in range(5, N - 2)]), avance=a, carpeta=Path(t),
                                leer_dem=lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None))
            _, datos, _ = a.instantanea()
            self.assertEqual({"ventana", "desembocadura", "poligono"}, set(datos))


class ProcesoVisible(unittest.TestCase):
    """Lo que se dibuja sobre el mapa mientras se calcula sale de datos reales del cálculo."""

    def test_calcular_emite_los_eventos_del_proceso_en_orden(self):
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            a = cuenca_rio.Avance()
            cuenca_rio.calcular(_linea_wgs84([(f, 30) for f in range(5, N - 2)]), avance=a, carpeta=Path(t),
                                leer_dem=lambda bbox, destino: terreno.preparar_dem_propio(dem, destino, None))
            tipos = [e["tipo"] for e in a.eventos()]
            for esperado in ("fase", "log", "ventana", "imagen", "agua", "desembocadura", "cuenca"):
                self.assertIn(esperado, tipos)
            self.assertLess(tipos.index("ventana"), tipos.index("imagen"))
            self.assertLess(tipos.index("imagen"), tipos.index("desembocadura"))
            self.assertLess(tipos.index("desembocadura"), tipos.index("cuenca"))
            imagenes = {e["id"] for e in a.eventos() if e["tipo"] == "imagen"}
            self.assertEqual({"relieve", "relleno", "direccion", "acumulacion"}, imagenes)
            self.assertEqual([e["n"] for e in a.eventos()], list(range(len(a.eventos()))))   # numerados sin huecos
            self.assertEqual(len(a.eventos(3)), len(a.eventos()) - 3)

    def test_la_cuenca_crece_desde_la_desembocadura_hacia_arriba(self):
        from estudio import proceso_visual as pv
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            flujo = terreno.acondicionar(dem, robusto=True)
            punto, _ = cuenca_rio.ubicar_desembocadura(flujo, _linea_wgs84([(f, 30) for f in range(5, N - 2)]))
            cuenca = terreno.delinear(flujo, punto)
            d = pv.distancia_a_la_salida(flujo, cuenca)
            self.assertEqual(d[punto.fila, punto.columna], 0)
            self.assertTrue((d[~cuenca.mascara] == -1).all())
            self.assertTrue((d[cuenca.mascara] >= 0).all())
            # aguas arriba de un cauce la distancia es mayor que en la desembocadura
            self.assertGreater(d[10, 30], d[punto.fila - 1, 30])
            rej = pv.Rejilla(flujo.transform, flujo.forma, terreno.rasterio.warp.transform_bounds(
                terreno.CRS_TRABAJO, terreno.CRS_GEOGRAFICO, *rasterio.open(dem).bounds))
            img = pv.imagen_cuenca(flujo, cuenca, rej)
            self.assertTrue(img["png"] and img["celdas"] == cuenca.celdas)

    def test_el_agua_corre_cuesta_abajo(self):
        from estudio import proceso_visual as pv
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            flujo = terreno.acondicionar(dem, robusto=True)
            red = pv.red_agua(flujo, 1.0)
            self.assertTrue(red["tramos"])
            z = np.asarray(flujo.dem)
            tr = Transformer.from_crs(terreno.CRS_GEOGRAFICO, terreno.CRS_TRABAJO, always_xy=True)
            for tramo in red["tramos"]:
                (la0, lo0), (la1, lo1) = tramo["c"][0], tramo["c"][-1]
                f0, c0 = rasterio.transform.rowcol(flujo.transform, *tr.transform(lo0, la0))
                f1, c1 = rasterio.transform.rowcol(flujo.transform, *tr.transform(lo1, la1))
                self.assertGreaterEqual(z[f0, c0], z[f1, c1])       # el primer vértice es el de aguas arriba

    def test_las_teselas_de_copernicus_se_anuncian(self):
        eventos = []
        caja = terreno._caja_tesela("Copernicus_DSM_COG_10_N04_00_W075_00_DEM")
        self.assertEqual(caja, ((4, -75), (5, -74)))

        class Falsa:
            def close(self):
                pass
        with self.assertRaises(Exception):          # sin red ni tesela: falla, pero antes avisa que se conecta
            terreno.leer_copernicus((-74.5, 4.2, -74.4, 4.3), Path("/tmp/x.tif"), abrir=lambda url: Falsa(),
                                    avisar=lambda ev, **d: eventos.append(ev))
        self.assertEqual(eventos[:2], ["conectando", "abierta"])


class Zonificacion(unittest.TestCase):
    def test_reparte_la_cuenca_entre_subzonas(self):
        cuenca = Polygon([(-74.0, 4.0), (-73.9, 4.0), (-73.9, 4.1), (-74.0, 4.1)])
        izq = Polygon([(-74.1, 3.9), (-73.95, 3.9), (-73.95, 4.2), (-74.1, 4.2)])

        class Resp:
            def raise_for_status(self): pass
            def json(self_):
                def f(cod, geom):
                    return {"properties": {"cod_ah": 2, "cod_zh": 21, "cod_szh": cod, "nom_ah": "Magdalena Cauca",
                                           "nombre_zh": "Alto Magdalena", "nombre_szh": f"Sub {cod}", "area_ha": 1000.0},
                            "geometry": geom.__geo_interface__}
                return {"features": [f(1, izq), f(2, Polygon([(-73.95, 3.9), (-73.8, 3.9), (-73.8, 4.2), (-73.95, 4.2)]))]}

        u = cuenca_rio.zonificacion(cuenca, post=lambda *a, **k: Resp())
        self.assertEqual([x.cod_szh for x in u], [1, 2])
        self.assertAlmostEqual(u[0].fraccion_cuenca, 0.5, places=2)
        self.assertAlmostEqual(sum(x.fraccion_cuenca for x in u), 1.0, places=2)

    def test_servicio_caido_da_error_para_la_persona(self):
        import requests

        def cae(*a, **k):
            raise requests.ConnectionError()
        with self.assertRaises(terreno.ErrorTerreno):
            cuenca_rio.zonificacion(Polygon([(-74, 4), (-73.9, 4), (-73.9, 4.1)]), post=cae)


if __name__ == "__main__":
    unittest.main()


class Etapas(unittest.TestCase):
    def test_acondicionar_avisa_cada_etapa_con_sus_segundos(self):
        with tempfile.TemporaryDirectory() as t:
            dem = valle_con_afluente(Path(t) / "valle.tif")
            vistos = []
            terreno.acondicionar(dem, robusto=True, avisar=lambda etapa, s: vistos.append((etapa, s)))
            self.assertEqual(["relleno", "direccion", "acumulacion"], [e for e, _ in vistos])
            self.assertTrue(all(s >= 0 for _, s in vistos))

    def test_calentar_empieza_pendiente(self):
        from estudio import calentar
        self.assertIn(calentar.estado()["fase"], ("pendiente", "calentando", "listo", "error"))


class ResolucionSegunTamano(unittest.TestCase):
    """Un río grande se calcula con celdas más gruesas para caber en la misma memoria."""

    def test_la_resolucion_sube_con_el_tamano_de_la_ventana(self):
        lado = lambda grados2: (0.0, 0.0, grados2 ** 0.5, grados2 ** 0.5)
        m = cuenca_rio.MAX_GRADOS_CUADRADOS
        self.assertEqual(cuenca_rio._resolucion_para(lado(m * 0.9)), 30.0)
        self.assertEqual(cuenca_rio._resolucion_para(lado(m * 2.5)), 60.0)       # el Cravo Sur
        self.assertEqual(cuenca_rio._resolucion_para(lado(m * 5)), 90.0)
        cuenca_rio._comprobar_tamano(lado(m * 5.9))                               # cabe
        with self.assertRaises(terreno.ErrorTerreno):
            cuenca_rio._comprobar_tamano(lado(m * 6.1))

    def test_las_celdas_gruesas_tienen_el_tamano_pedido(self):
        import numpy as np
        import rasterio.transform
        with tempfile.TemporaryDirectory() as tmp:
            z = (np.arange(36 * 36, dtype="float32").reshape(36, 36) / 10 + 2500)
            tr = rasterio.transform.from_origin(-74.0, 5.0, 1 / 3600, 1 / 3600)
            fino = terreno._reproyectar(z, tr, "EPSG:4326", (-74.0, 4.99, -73.99, 5.0), None, Path(tmp) / "a.tif")
            grueso = terreno._reproyectar(z, tr, "EPSG:4326", (-74.0, 4.99, -73.99, 5.0), None, Path(tmp) / "b.tif",
                                          resolucion=90.0)
        self.assertEqual(grueso.resolucion_m, 90.0)
        self.assertAlmostEqual(fino.filas / grueso.filas, 3.0, delta=0.4)
