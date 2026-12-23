"""Recorrido completo de la app, como lo haria un usuario, contra el IDEAM simulado: acceso, Parametros, mapa,
descarga, ZIP y detener a medias."""
import io
import zipfile

from .conftest import CLAVE, abrir, ir_al_mapa_con_area, marco_mapa


def _zip_descargado(pagina, boton):
    with pagina.expect_download() as descarga:
        pagina.locator(f".st-key-{boton} button").click()
    with open(descarga.value.path(), "rb") as f:
        return descarga.value.suggested_filename, zipfile.ZipFile(io.BytesIO(f.read()))


def test_acceso_rechaza_la_clave_mala(navegador, servidor):
    pagina = navegador.new_page()
    pagina.goto(servidor)
    pagina.fill("input[type=password]", "no-es-la-clave")
    pagina.keyboard.press("Enter")
    pagina.wait_for_timeout(1500)
    assert pagina.locator(".st-key-ir_mapa").count() == 0
    pagina.fill("input[type=password]", CLAVE)
    pagina.keyboard.press("Enter")
    pagina.wait_for_selector(".st-key-ir_mapa button")
    pagina.context.close()


def test_parametros_muestra_pasos_y_atajos(pagina):
    tarjeta = pagina.locator(".st-key-y2k_inicio")
    texto = tarjeta.inner_text()
    for esperado in ("Parámetros", "Área y estaciones", "Descarga", "Variable", "Últimos 10 años", "Todo"):
        assert esperado in texto
    assert tarjeta.locator(".y2k-pasos [aria-current]").inner_text().strip().endswith("Parámetros")
    campo = '.st-key-y2k_inicio [data-testid="stDateInput"] input'
    antes = pagina.locator(campo).first.input_value()
    pagina.locator(".st-key-atajo_10 button").click()
    pagina.wait_for_function("([c, v]) => document.querySelector(c).value !== v", arg=[campo, antes])


def test_descarga_completa_y_zip(pagina):
    ir_al_mapa_con_area(pagina)
    panel = pagina.locator(".st-key-y2k_cuerpo").inner_text()
    assert "Cobertura estimada" in panel and "Estaciones con datos" in panel

    pagina.locator(".st-key-preparar button:visible").first.click()
    pagina.wait_for_selector(".st-key-bajar_zip", timeout=180000)
    exportar = pagina.locator(".st-key-y2k_exportar").inner_text()
    assert "Estaciones guardadas" in exportar and "Completitud real media" in exportar

    nombre, archivo = _zip_descargado(pagina, "bajar_zip")
    assert nombre.startswith("IDEAM_PTPM_CON_") and nombre.endswith(".zip")
    nombres = archivo.namelist()
    excel = [n for n in nombres if n.endswith(".xlsx")]
    assert excel and all("/" in n for n in excel)          # en carpetas por completitud
    assert any(n.endswith("resumen_descarga.csv") for n in nombres)
    assert any(n.endswith("CITACION.txt") for n in nombres)


def test_detener_entrega_lo_que_ya_bajo(pagina):
    ir_al_mapa_con_area(pagina)
    pagina.locator(".st-key-preparar button:visible").first.click()
    pagina.wait_for_selector(".y2k-prog-meta .ahora", timeout=30000)
    pagina.wait_for_timeout(1500)
    pagina.get_by_text("Detener la descarga").click()
    pagina.wait_for_selector(".st-key-bajar_parcial", timeout=30000)
    _, archivo = _zip_descargado(pagina, "bajar_parcial")
    resumen = next(n for n in archivo.namelist() if n.endswith("resumen_descarga.csv"))
    assert "Sin descargar" in archivo.read(resumen).decode("utf-8-sig")


def test_celular_llega_hasta_el_zip(navegador, servidor, celular):
    errores = []
    pagina = abrir(navegador, servidor, errores, **celular)
    ir_al_mapa_con_area(pagina)
    pagina.locator(".st-key-preparar button:visible").first.click()
    pagina.wait_for_selector(".st-key-bajar_zip", timeout=180000)
    pagina.context.close()
    assert not errores


def test_recargar_la_pagina_no_corta_la_descarga(pagina):
    ir_al_mapa_con_area(pagina)
    pagina.locator(".st-key-preparar button:visible").first.click()
    pagina.wait_for_selector(".y2k-prog-meta .ahora", timeout=30000)
    assert "descarga=" in pagina.url
    pagina.reload()
    pagina.wait_for_selector(".st-key-y2k_exportar .y2k-prog, .st-key-bajar_zip", timeout=60000)
    pagina.wait_for_selector(".st-key-bajar_zip", timeout=180000)
    _, archivo = _zip_descargado(pagina, "bajar_zip")
    assert any(n.endswith(".xlsx") for n in archivo.namelist())
    # la consulta sigue ahi: se puede volver al mapa y preparar otra descarga
    pagina.locator(".st-key-volver_mapa button").click()
    pagina.wait_for_selector(".st-key-preparar button:visible:not([disabled])", timeout=60000)


def test_ficha_de_la_estacion_y_escala_del_mapa(pagina):
    ir_al_mapa_con_area(pagina)
    marco = marco_mapa(pagina)
    # la escala va con los creditos, no suelta en la otra esquina
    marco.wait_for_selector(".leaflet-bottom.leaflet-right .leaflet-control-scale", state="attached", timeout=20000)
    assert marco.locator(".leaflet-bottom.leaflet-left .leaflet-control-scale").count() == 0
    pin = marco.evaluate("""() => { let r = null; map.eachLayer(l => {
        if (r || !l.options || l.options.y2k !== 'pin' || l.options.interactive === false || !l.getTooltip()) return;
        const p = map.latLngToContainerPoint(l.getLatLng());
        if (p.x > 300 && p.x < 900 && p.y > 250 && p.y < 650) r = [p.x, p.y]; }); return r; }""")
    pagina.mouse.click(*pin)
    pagina.wait_for_selector("[data-y2k-ficha-btn]", state="attached", timeout=20000)
    pagina.locator("[data-y2k-ficha-btn]").click()
    ficha = pagina.locator(".st-key-y2k_ficha")
    ficha.locator(".y2k-ficha .cifras b").first.wait_for(timeout=10000)
    cifras = ficha.locator(".y2k-ficha .cifras b").all_inner_texts()
    assert len(cifras) == 3 and cifras[0].endswith(" m") and cifras[1].endswith(" %"), cifras
    assert ficha.locator(".y2k-ficha .id .cod").inner_text().isdigit()
    # la ✕ de la pildora quita la seleccion (su boton va oculto)
    pagina.locator("[data-y2k-ficha-quitar]").click()
    pagina.wait_for_selector("[data-y2k-ficha-btn]", state="detached", timeout=20000)


def test_buscar_un_rio_por_nombre_lo_deja_como_area(pagina):
    pagina.click(".st-key-ir_mapa button")
    pagina.wait_for_selector('[data-y2k-menu="dibujo"]:visible', timeout=30000)
    pagina.locator('[data-y2k-menu="dibujo"]:visible').click()
    pagina.locator("[data-y2k-buscar-rio]:visible").first.click()
    dialogo = pagina.locator('[data-testid="stDialog"]')
    # el buscador sugiere mientras se escribe (vive en un iframe): «teusa», sin tilde, ya ofrece el Río Teusacá
    marco = dialogo.frame_locator("iframe").first
    caja = marco.get_by_role("combobox")
    caja.click()
    caja.press_sequentially("teusa", delay=60)
    marco.get_by_text("Río Teusacá · Río o quebrada").first.click(timeout=20000)
    dialogo.get_by_text("Río Teusacá").first.wait_for(timeout=30000)
    assert "km" in dialogo.inner_text()
    dialogo.locator(".st-key-usar_rio button").click()
    pagina.wait_for_selector('[data-testid="stDialog"]', state="detached", timeout=20000)
    pagina.wait_for_selector(".st-key-preparar button:visible:not([disabled])", timeout=60000)   # ya hay area


def test_parametros_recursos_y_listado_abreviado(pagina):
    # archivos del catalogo del IDEAM: cuatro enlaces directos al servidor del IDEAM
    pagina.locator(".y2k-pie-inicio summary", has_text="catálogo del IDEAM").click()
    enlaces = pagina.locator("ul.y2k-recursos a")
    assert enlaces.count() == 4
    assert all(h.startswith("https://bart.ideam.gov.co/cneideam/") for h in
               [enlaces.nth(i).get_attribute("href") for i in range(4)])
    # «Lista de parámetros»: en Precipitacion la abreviada deja fuera el de 10 minutos
    pagina.get_by_role("combobox").nth(1).click()   # el de «Parámetro»
    pagina.get_by_role("option").first.wait_for()
    pagina.wait_for_timeout(700)
    completa = pagina.get_by_role("option").all_inner_texts()
    assert any("10 minutos" in t for t in completa), completa
    pagina.keyboard.press("Escape")
    pagina.locator(".st-key-lista_param").get_by_text("Abreviada", exact=True).click()
    pagina.wait_for_timeout(1500)
    pagina.get_by_role("combobox").nth(1).click()   # el de «Parámetro»
    pagina.get_by_role("option").first.wait_for()
    pagina.wait_for_timeout(700)
    corta = pagina.get_by_role("option").all_inner_texts()
    assert corta and not any("10 minutos" in t for t in corta) and len(corta) < len(completa)


def test_coordenadas_del_cursor_y_clic_en_el_mapa(pagina):
    ir_al_mapa_con_area(pagina)
    marco = marco_mapa(pagina)
    marco.wait_for_selector(".y2k-coords", state="attached", timeout=20000)
    # cursor: la lectura sigue al raton (sin recargar nada)
    pagina.mouse.move(700, 450)
    pagina.wait_for_timeout(300)
    lectura = marco.locator(".y2k-coords").inner_text()
    assert "," in lectura and lectura.split(",")[0].strip().replace(".", "").replace("-", "").isdigit(), lectura
    # clic en un lugar vacio: cuadro con las coordenadas y boton para copiarlas
    pagina.mouse.click(900, 300)
    marco.wait_for_selector(".y2k-coords-popup b", timeout=10000)
    assert marco.locator(".y2k-coords-popup b").inner_text().count(",") == 1
    assert marco.locator(".y2k-coords-popup button").inner_text() == "Copiar"


def test_buscar_un_lugar_lleva_el_mapa_alli(pagina):
    ir_al_mapa_con_area(pagina)
    pagina.mouse.click(66, 33)   # «Consulta»: abre el panel
    caja = pagina.get_by_placeholder("Un municipio, un río… y Enter")
    caja.fill("Zipaquirá")
    caja.press("Enter")
    for _ in range(40):
        try:
            c = marco_mapa(pagina).evaluate("() => { const c = window.map.getCenter(); return [c.lat, c.lng]; }")
            if abs(c[0] - 5.0235) < 0.05 and abs(c[1] + 74.004) < 0.05:
                break
        except Exception:
            pass
        pagina.wait_for_timeout(500)
    else:
        raise AssertionError("El mapa no se movio a Zipaquira")
    # dos resultados: la lista deja elegir el otro
    assert pagina.locator(".st-key-lugar_sel").count() == 1
    caja.fill("zzz no existe")
    caja.press("Enter")
    pagina.get_by_text("No encontré").wait_for(timeout=10000)


def test_historia_de_la_estacion_en_la_ficha(pagina):
    ir_al_mapa_con_area(pagina)
    marco = marco_mapa(pagina)
    marco.wait_for_selector(".leaflet-bottom.leaflet-right .leaflet-control-scale", state="attached", timeout=20000)
    pin = marco.evaluate("""() => { let r = null; map.eachLayer(l => {
        if (r || !l.options || l.options.y2k !== 'pin' || l.options.interactive === false || !l.getTooltip()) return;
        const p = map.latLngToContainerPoint(l.getLatLng());
        if (p.x > 300 && p.x < 900 && p.y > 250 && p.y < 650) r = [p.x, p.y]; }); return r; }""")
    pagina.mouse.click(*pin)
    pagina.wait_for_selector("[data-y2k-ficha-btn]", state="attached", timeout=20000)
    pagina.locator("[data-y2k-ficha-btn]").click()
    pagina.get_by_role("button", name="Ver historia de la estación").click()
    historia = pagina.locator(".y2k-historia-bloque")
    historia.wait_for(timeout=20000)
    texto = historia.inner_text()
    assert "Cambió de categoría" in texto and "Cambió de lugar" in texto and "Instalada" in texto, texto
    assert "La bitácora del IDEAM empieza en 2018" in texto
    pagina.get_by_role("button", name="Ocultar historia").click()
    pagina.get_by_role("button", name="Ver historia de la estación").wait_for()

def test_cuerpos_de_agua_de_un_municipio_se_ven_con_o_sin_nombre(pagina):
    pagina.click(".st-key-ir_mapa button")
    pagina.wait_for_selector('[data-y2k-menu="dibujo"]:visible', timeout=30000)
    pagina.locator('[data-y2k-menu="dibujo"]:visible').click()
    pagina.locator("[data-y2k-buscar-rio]:visible").first.click()
    dialogo = pagina.locator('[data-testid="stDialog"]')
    dialogo.get_by_role("tab", name="Por departamento o municipio").click()
    dialogo.get_by_role("combobox", name="Departamento").click()
    pagina.get_by_role("option", name="Cundinamarca").click()
    dialogo.get_by_role("combobox", name="Municipio").click()
    pagina.get_by_role("option", name="Tabio").click()
    dialogo.locator(".st-key-zona_mostrar button").click()
    dialogo.get_by_text("con nombre").first.wait_for(timeout=30000)
    assert "2 río o quebrada (1 con nombre)" in dialogo.inner_text()
    dialogo.locator(".st-key-usar_zona button").click()
    pagina.wait_for_selector('[data-testid="stDialog"]', state="detached", timeout=20000)
    pagina.wait_for_selector(".st-key-preparar button:visible:not([disabled])", timeout=60000)   # ya hay area


def test_buscar_lo_escrito_muestra_primero_los_rios_y_luego_termina_de_cargar(pagina):
    pagina.click(".st-key-ir_mapa button")
    pagina.wait_for_selector('[data-y2k-menu="dibujo"]:visible', timeout=30000)
    pagina.locator('[data-y2k-menu="dibujo"]:visible').click()
    pagina.locator("[data-y2k-buscar-rio]:visible").first.click()
    dialogo = pagina.locator('[data-testid="stDialog"]')
    marco = dialogo.frame_locator("iframe").first
    caja = marco.get_by_role("combobox")
    caja.click()
    caja.press_sequentially("teusaca", delay=60)
    marco.get_by_text("Buscar «teusaca»").first.click(timeout=20000)     # lo escrito tal cual, no una sugerencia
    dialogo.get_by_text("Río Teusacá").first.wait_for(timeout=30000)     # los rios llegan primero
    dialogo.locator(".st-key-usar_rio button").wait_for(timeout=30000)
    # y despues de las demas capas el aviso de carga se va y el boton sigue ahi
    pagina.wait_for_selector("text=Cargando más resultados", state="detached", timeout=60000)
    dialogo.locator(".st-key-usar_rio button").click()
    pagina.wait_for_selector(".st-key-preparar button:visible:not([disabled])", timeout=60000)


def test_calcular_la_cuenca_de_un_rio_muestra_el_avance_y_luego_el_resultado(navegador, servidor):
    errores = []
    pagina = abrir(navegador, servidor, errores, clave="desarrollador-prueba")
    pagina.click(".st-key-ir_mapa button")
    pagina.wait_for_selector('[data-y2k-menu="dibujo"]:visible', timeout=30000)
    pagina.locator('[data-y2k-menu="dibujo"]:visible').click()
    pagina.locator("[data-y2k-buscar-rio]:visible").first.click()
    dialogo = pagina.locator('[data-testid="stDialog"]')
    marco = dialogo.frame_locator("iframe").first
    caja = marco.get_by_role("combobox")
    caja.click()
    caja.press_sequentially("teusa", delay=60)
    marco.get_by_text("Río Teusacá · Río o quebrada").first.click(timeout=20000)
    dialogo.locator(".st-key-calcular_cuenca_rio button").click(timeout=30000)
    # no hay pantalla de carga: se ve cada paso, con lo que hace, mientras corre
    dialogo.get_by_text("Leer el relieve").wait_for(timeout=10000)
    dialogo.get_by_text("Preparar el relieve").wait_for(timeout=10000)
    assert "Lleva" in dialogo.inner_text()
    # el mapa del proceso: se carga, dibuja la tesela, el relieve y el registro de lo que se descarga
    dialogo.locator(".pm-mapa .leaflet-image-layer").first.wait_for(state="attached", timeout=30000)
    dialogo.locator(".pm-mapa .leaflet-interactive, .pm-mapa path").first.wait_for(state="attached", timeout=30000)
    dialogo.locator(".pm-log div").first.wait_for(timeout=30000)
    assert dialogo.locator(".pm-fase-t").inner_text() != ""
    dialogo.locator(".st-key-usar_cuenca_rio button").wait_for(timeout=90000)
    # las tres opciones (A, B y C) se pueden elegir y cambian el área
    dialogo.get_by_text("C. Con afluentes dudosos").first.wait_for(timeout=20000)
    assert "A. Más probable" in dialogo.inner_text() and "C. Con afluentes dudosos" in dialogo.inner_text()
    dialogo.get_by_text("B. Solo el río").click()
    dialogo.get_by_text("300,0 km²").first.wait_for(timeout=20000)
    dialogo.get_by_text("A. Más probable").click()
    dialogo.get_by_text("359,4 km²").first.wait_for(timeout=20000)
    assert "Río Bogotá" in dialogo.inner_text() and "359,4" in dialogo.inner_text()
    # inicio y final propuestos desde el trazo: se pueden ver y mover (el mapa con el punto verde y el rojo)
    dialogo.get_by_text("Marcar dónde acaba el río").click()
    dialogo.get_by_text("El punto verde es dónde propongo").wait_for(timeout=20000)
    dialogo.locator(".st-key-usar_cuenca_rio button").click()
    pagina.wait_for_selector('[data-testid="stDialog"]', state="detached", timeout=20000)
    pagina.context.close()
    assert not errores
