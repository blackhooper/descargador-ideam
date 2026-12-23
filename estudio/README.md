# Estudio hidrológico express

Herramienta en la nube para hacer un estudio hidrológico sin ArcGIS, del modelo de elevación al informe en Word y
PDF. El plan completo, con sus ocho etapas y las fuentes acordadas, está en el plan del proyecto. Esta carpeta
contiene la **etapa 1, Terreno**: delimitar la cuenca y su red de drenaje.

Es una herramienta del **modo desarrollador** del descargador: entra con la clave de desarrollador y abre Ajustes →
Vista → Herramientas → «Estudio hidrológico». Usa la misma dirección, la misma clave y los mismos estilos que el
descargador. Las librerías del análisis de terreno (pysheds, rasterio, scipy) están en el `requirements.txt` de la raíz
y solo se cargan al abrir la herramienta.

```bash
streamlit run app.py                         # el descargador; el estudio está en Herramientas
python -m pytest -q tests/test_estudio.py    # pruebas del estudio, sin red
```

## Regla de la herramienta: todo con fuente

Cada cálculo y cada decisión apunta a una fuente del registro, y cada fuente lleva una **marca** que dice qué
tan oficial es su respaldo:

| Marca | Significa |
|---|---|
| Fuente ambiental oficial | IDEAM, CAR u otra corporación, Minambiente o ANLA. |
| Otra entidad oficial | IGAC, SGC, INVÍAS… cuando las ambientales no lo traen. |
| Estudio académico colombiano | Universidad o revista colombiana, con mediciones hechas en Colombia. |
| Referencia técnica | Método publicado sin norma colombiana que lo fije. |
| Decisión del hidrólogo | Valor que la página propone y el hidrólogo puede cambiar. |
| Sin fuente oficial | Control propio de la herramienta, declarado. |

En la página, cada paso tiene un botón «i» con lo que hace, por qué se hace, la calidad del dato si hace falta, lo que decide el hidrólogo y sus
fuentes (con página o tabla). Bajo cada resultado hay una línea con la fuente y su marca. Al final aparece la
bibliografía en APA 7.

## Archivos

| Archivo | Qué tiene |
|---|---|
| `fuentes.py` | Registro de fuentes: cita APA 7, cita corta, marca, enlace y qué se toma de cada una. |
| `pasos.py` | Texto de las ayudas «i» de cada paso. También será la memoria de cálculo del informe (etapa 8). |
| `core.py` | El estudio como receta JSON (`Estudio`): decisiones con sus fuentes, archivos y resultados. |
| `almacen.py` | Dónde se guardan los archivos. Hoy es una carpeta temporal y el estudio se guarda o se retoma en un ZIP. Supabase se agrega después como otra clase con los mismos cinco métodos (`guardar`, `leer`, `existe`, `listar`, `ruta_local`), sin tocar el resto. |
| `terreno.py` | Cálculo de la etapa 1, sin Streamlit. Lee el modelo de elevación, lo acondiciona, ubica el punto de cierre, delimita la cuenca, extrae la red, compara con un segundo modelo y exporta. |
| `trabajos.py` | Trabajos en segundo plano. Leer y acondicionar el modelo corre en un hilo mientras la persona llena lo demás, y un punto junto al título se enciende al terminar. No hay pantallas de carga. |
| `ui.py` | Piezas visuales propias: tarjetas, ayudas «i», marcas, cifras y bibliografía. Lo común (tokens, vidrio, botón azul, Ajustes) viene de `modules/estilo.py`; el CSS propio solo aplica con el estudio abierto. |
| `pagina.py` | La página: `pantalla()`, que abre `modules/herramientas.py`. Lo que guarda en `session_state` lleva el prefijo `est_` para no chocar con el descargador. |

## Etapa 1, paso a paso

1. **Área de trabajo.** Se busca un río, laguna o zona con el mismo buscador del descargador (`modules/buscar_rio.py`; con «Calcular la cuenca de este río» el punto de cierre es la desembocadura y la cuenca se delimita sola), o se marca con un rectángulo o polígono en el mapa (el mismo del descargador: mapas base, coordenadas del cursor, búsqueda de lugares), un archivo o coordenadas. El modelo de elevación y el radio de ajuste quedan en desplegables. Si la cuenca toca el borde, la página ofrece ampliar el área y vuelve a delimitar.
2. **Modelo de elevación.** Copernicus GLO-30 leído en línea, solo de la ventana necesaria, o un GeoTIFF propio. Se reproyecta a EPSG:9377 con celdas de 30 m. La ayuda explica la calidad: no hay modelo gratuito más fino que 30 m para Colombia (el ALOS PALSAR de 12,5 m es el SRTM remuestreado, según la NASA), con tres estudios colombianos de respaldo (Capachero et al., 2015; Buitrago y Martínez, 2016; Vélez y Suárez, 2025).
3. **Flujo.** Relleno de depresiones (Barnes et al., 2014a), zonas planas (Barnes et al., 2014b), dirección D8 (O'Callaghan y Mark, 1984) y acumulación. Es el procedimiento del IDEAM (2013, p. 104).
4. **Punto de cierre.** Clic, estación hidrológica del catálogo IDEAM o coordenadas. Se ajusta a la celda de mayor acumulación dentro del radio (300 m por defecto).
5. **Cuenca y red.** Polígono, área, elevaciones y red con orden de Strahler. El umbral de la red (1 km² por defecto) queda declarado.
6. **Subcuencas.** Un deslizable fija el área mínima de un afluente (5 km² por defecto, **distinto del umbral de la red**: este solo explora). Cada afluente de una confluencia cierra una subcuenca (`terreno.subdividir`); la tabla da área propia y acumulada, a cuál drena (madre) y de cuáles recibe (hijas), con botones para subir y bajar, y cualquier salida se puede usar como nuevo punto de cierre. Las confluencias candidatas (`terreno.confluencias`) se dibujan en el mapa. Método: HEC-GeoHMS (Fleming y Doan, 2013), sin fusionar tramos pequeños.
7. **Comparación.** La misma cuenca con el SRTM (Mapzen Terrain Tiles). Se informan la diferencia de área y la coincidencia (intersección sobre unión).
8. **Exportar.** GeoPackage en EPSG:9377, con las capas cuenca, punto de cierre, red, subcuencas y confluencias (áreas en ha con dos decimales, Res. 940 de 2026), KML en WGS84 y el estudio completo en ZIP.

**Validación con el río Teusacá** (estación RÍO TEUSACA - APOSENTOS, 2120700404; 22 dic 2026, Copernicus GLO-30 en línea, área de trabajo -74,12 a -73,70 de longitud y 4,55 a 5,15 de latitud):

| | Resultado |
|---|---|
| Área con el punto ajustado a 300 m | 359,60 km², frente a 358,24 km² del POMCA del río Bogotá (CAR, 2019, tabla 5.9): +0,38 % |
| Área con el punto elegido por área parecida a la oficial (radio 1 km) | 358,47 km²: +0,06 % |
| Elevaciones | 2548 a 3668 m, frente a 2565 a 3684 m del POMCA |
| Subcuencas con afluentes de al menos 25 km² | 5, con 2 confluencias; con 10 km², 17 subcuencas; siempre suman 358,47 km² |

El valor de 358,01 km² que figuraba antes no se pudo reproducir con el modelo de hoy; las cifras de arriba sí. Con un
área de trabajo sin margen al sur (de 4,80°) la cuenca sale de 132 km², **cortada**, y la prueba de borde no la
detectaba; ya la detecta (ver la nota técnica).

**Nota técnica.** pysheds no enruta la celda del borde del modelo, así que la prueba de borde revisa las dos
primeras filas y columnas de cada lado. Las zonas sin dato se revisan a menos de dos celdas (no una), porque al
reproyectar quedan franjas sin dato en los bordes y pysheds detiene la cuenca una celda antes. Una prueba con un D8
escrito aparte lo verifica. El área acumulada de las subcuencas sale de sumar subcuencas, no de la acumulación de
pysheds, que cuenta celdas del borde que la cuenca delimitada no incluye.

**Tesela vecina.** «Ampliar el área» agranda el rectángulo hacia el lado cortado y, como Copernicus se lee por
ventana y las teselas se unen en un mosaico (`teselas_copernicus`), la tesela vecina de 1° se baja y se une sola.

## Cuenca de un río elegido en el buscador (`cuenca_rio.py`)

En el buscador de ríos del descargador (modo desarrollador), un río trae el botón «Calcular la cuenca de este río».
Muestra dos cosas distintas: la **cuenca propia** del río, calculada con el relieve hasta su desembocadura, y **a qué
unidad oficial pertenece** (área, zona y subzona hidrográfica de la Zonificación Hidrográfica 2025 del IDEAM, que se
consulta en su servicio de mapas `Cartografia_Tematica/ZonificacionHidrografica`). Con «Usar la cuenca como área» el
polígono pasa a ser el área de estudio del descargador.

- **Desembocadura.** No se adivina cuál extremo de la línea del IGAC es el de aguas abajo: se siguen las celdas del río
  con la dirección D8 y gana la celda donde llegan más celdas del río. Si el agua pasa a una celda con 3 veces más
  acumulación, esa celda es del río receptor y el recorrido termina antes. Los huecos de la línea (hasta ~3 km) se saltan.
  Si la ventana recorta al receptor y solo parece 2 o 3 veces mayor, rige un segundo corte: la acumulación no puede pasar de
  1,5 veces la máxima de la línea del río (`TOPE_ACUMULACION_RIO`). Sin él, el Cravo Sur cerraba dentro del Meta (11.784 km²
  en vez de 4.716; prueba a ciegas, 41,1 % → 89,9 %). En llanura sale un aviso («Tramo bajo llano», `reglas_cuenca.revisar_llanura`): si los últimos 20 km del río bajan menos de
  0,8 m por km, el límite oficial puede incluir terreno que el relieve manda a otro río (Cravo Sur: 249 km² que drenan al Meta).
  Los cauces del IGAC se piden por identificador y con plazo total de 3 minutos.
- **Planicies.** Con el relleno de pysheds quedan pozos aislados en la sabana de Bogotá y la cuenca del Teusacá se cortaba
  en 337 km². Para esto se usa `acondicionar(..., robusto=True)`: relleno con pendiente mínima (Priority-Flood + epsilon,
  Barnes et al., 2014a), que no deja pozos.
- **Ventana.** Se lee el río con un margen y se amplía hacia el lado donde la cuenca toca el borde (hasta 1,2 grados
  cuadrados, ~15.000 km², unos 2 GB de pico, para el tope de 2,7 GB de Streamlit Community Cloud; con más memoria se sube con
  `ESTUDIO_MAX_GRADOS2`: el Cravo Sur, de 295 km, necesita 2,8 y llega a 4,3 GB). Un río más grande pide un punto de cierre más arriba en el estudio.
- **Validación.** Teusacá: 359,4 km² frente a 358,24 km² del POMCA (+0,3 %), subzona Río Bogotá (2120). Siecha 50 km²,
  Neusa 428 km², ambos en la subzona Río Bogotá. Pruebas sin red: `tests/test_cuenca_rio.py`.

### Ver el proceso mientras se calcula (`proceso_visual.py`, `modules/proceso_mapa.py`)

El diálogo de «Calcular la cuenca de este río» no muestra una pantalla de carga: muestra el proceso real sobre el mapa.
`cuenca_rio.Avance` guarda los eventos que el cálculo va emitiendo (numerados con `n`) y `proceso_mapa.mostrar` los
dibuja en un componente de Streamlit v2 con Leaflet:

| Paso | Qué se ve (datos reales, no una animación inventada) |
|---|---|
| Leer el relieve | Las teselas de 1° de Copernicus que se abren (amarillo al pedirlas, verde al abrirlas), la ventana que se lee y el relieve coloreado por altura con sombras. |
| Preparar el relieve | En rosado los hundimientos de más de 0,5 m que el relleno corrigió, en azul claro las planicies con pendiente mínima y los cauces con el agua corriendo (los trazos van de aguas arriba hacia abajo). |
| Ubicar la desembocadura | El punto rojo que late. |
| Delimitar la cuenca | La cuenca crece desde la desembocadura hacia las crestas: cada celda aparece cuando el agua que cae en ella llega hasta ahí (`distancia_a_la_salida`, siguiendo el D8). |
| Afluentes y zonificación | Los cauces del IGAC, la cuenca de cada afluente revisado (verde si se suma, amarillo si es dudoso), los reintentos al servicio del IDEAM y las subzonas oficiales. |

Debajo del mapa van una explicación corta de qué pasa y por qué, y un registro con lo que se descarga y de dónde. Dibujar
cuesta unos 2,5 s en el Teusacá (el cálculo base toma 4 s) y cualquier fallo al dibujar se ignora: el cálculo sigue.
El navegador dice cuántos eventos lleva (`vistos`), así que las imágenes viajan una sola vez y el mapa no se recrea.

### Menos espera en «Preparar el relieve»

El tiempo de ese paso (~37 s con el Tunjuelito) era compilación de numba (pysheds y nuestras funciones), no cálculo:
con el código ya compilado tarda ~1 s. `estudio/calentar.py` compila en un hilo al abrir el buscador (solo
desarrolladores), con un valle sintético de 80×80, así que la primera cuenca ya no espera. El resultado es el mismo
código. Si aun así se pide una cuenca mientras compila, el registro lo dice. El paso muestra ahora segundos reales por
etapa (relleno, dirección D8, acumulación) y tres imágenes: relleno, dirección del agua y acumulación.
