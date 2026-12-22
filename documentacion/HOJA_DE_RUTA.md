# Hoja de ruta: cómo se hace un análisis hidrológico de cuenca en Colombia

Línea de tiempo en orden lógico de ejecución, de la cuenca al informe firmado. Es el orden en que se construyen las herramientas: cada paso necesita las salidas de los anteriores. Estado a 22 dic 2026 (repo en `a91c973`, PR #37 y #38 abiertos). Detalle y fuentes: `plan/plan-estudio-hidrologico-automatico.md` y `guia-hidrologica/` del proyecto.

Leyenda de estado: **Hecho** (existe y está validado), **Parcial** (existe una parte), **Falta** (solo hay diseño o insumos). Entre paréntesis, la etapa del plan.

## Resumen en una tabla

| # | Paso | Estado | Depende de |
|---|---|---|---|
| 0 | Base: receta JSON, almacén, fuentes con marca, ZIP | Hecho (~90 %) | nada |
| 1 | Terreno: DEM, cuenca, red de drenaje (etapa 1) | Casi hecho (~85 %) | 0 |
| 2 | Morfometría y tiempo de concentración (etapa 2) | Falta (~5 %) | 1 |
| 3 | Estaciones y descarga de series (etapa 3a) | Parcial (~50 %) | 1 |
| 4 | Control de calidad de las series (etapa 3b) | Falta | 3 |
| 5 | Homogeneidad y consistencia (etapa 3c) | Falta | 4 |
| 6 | Relleno con validación cruzada (etapa 3d) | Falta | 5 |
| 7 | Clima y régimen (etapa 4) | Falta | 1, 6 |
| 8 | Suelos, coberturas y número de curva (etapa 5) | Falta (~10 %, insumos bajados) | 1 |
| 9 | Frecuencia e IDF, lluvia de diseño (etapa 6) | Falta (~10 %, IDF oficiales extraídas) | 2, 6 |
| 10 | Modelo lluvia-escorrentía y caudales de diseño (etapa 7) | Falta | 2, 8, 9 |
| 11 | Calibración, validación e incertidumbre (etapa 7) | Falta | 10 |
| 12 | Amenaza por avenidas torrenciales (SGC) | Falta | 2, 9, 10 |
| 13 | Caudal ambiental (Res. 2130, ENA) | Falta | 6, 7 |
| 14 | Informe, memoria de cálculo y firma (etapa 8) | Falta (~5 %) | todos |

Los pasos 7 y 8 no dependen entre sí y pueden hacerse en paralelo. Lo mismo 12 y 13.

---

## Paso 0. Base del estudio
- **Qué se hace:** el estudio es una receta JSON con las decisiones, los archivos y los resultados; cada cálculo apunta a una fuente con su marca (ambiental oficial, otra entidad oficial, referencia técnica, decisión del hidrólogo, sin fuente oficial).
- **Sustento:** regla del proyecto de fuentes en orden (entidades ambientales primero) y trazabilidad de la Res. 940 de 2026.
- **Entradas / salidas:** nada / `core` JSON, archivos y ZIP reproducible.
- **Existe:** `estudio/core.py`, `almacen.py`, `fuentes.py`, `pasos.py`, `ui.py`, `trabajos.py`.
- **Falta:** almacenamiento persistente compartido (Supabase, opcional).

## Paso 1. Terreno: cuenca y red de drenaje (etapa 1)
- **Qué se hace:** obtener el DEM, acondicionarlo (relleno, zonas planas, D8, acumulación), ubicar el punto de cierre, delimitar cuenca y subcuencas, extraer la red con orden de Strahler y comparar con un segundo DEM.
- **Sustento:** procedimiento IDEAM (2013, ERA, p. 104); Barnes et al. (2014a, 2014b); O'Callaghan y Mark (1984). Validación contra la Zonificación hidrográfica del IDEAM y el POMCA del río Bogotá.
- **Entradas / salidas:** área de trabajo y punto de cierre / DEM acondicionado, polígonos de cuenca y subcuencas, red de drenaje (GPKG en EPSG:9377, KML).
- **Existe:** `estudio/terreno.py`, página del estudio. Teusacá: 358,01 km² frente a 358,24 km² oficial (0,06 %).
- **Falta para cerrarla:**
  1. Fusionar PR #37 (calidad del DEM) y PR #38 (buscador de ríos).
  2. Prueba de borde con descarga y unión de la tesela vecina (hoy solo se amplía el rectángulo).
  3. Subcuencas con deslizable de umbral (km²) y confluencias candidatas como puntos de cierre.
  4. Tabla de cuencas con área, subir a cuenca madre y bajar a hijas.
  5. Dos umbrales separados: red del informe y exploración de subcuencas.

## Paso 2. Morfometría y tiempo de concentración (etapa 2)
- **Qué se hace:** calcular por cuenca y subcuenca los parámetros de forma, relieve y drenaje, y el Tc con todas las fórmulas, marcando las que no aplican por rango de validez.
- **Sustento:** Guía POMCA 2014 §1.2.5 (MADS); IDEAM ERA 2013 cap. 1 y Tablas 23 a 26 (torrencialidad, IVET); CAM G-CAM-014 B.1; Res. 940/2026; SGC (Melton, relación de relieve, integral hipsométrica, Hack); INVÍAS §2.1 (Kirpich, mínimo 15 min); Témez según norma 5.2-IC (no el INVÍAS, que tiene el error de %); Clark según POMCA.
- **Entradas / salidas:** DEM y red del paso 1 / tabla morfométrica, curva hipsométrica, mapa de pendientes (rangos IGAC), tabla de Tc y Tc de diseño.
- **Existe:** solo área y elevaciones (paso 1).
- **Falta:** todo el módulo. Meta de validación: POMCA CAR 2019, Tabla 5.9 (Kc 1,89; Kf 0,18; cauce 68,85 km; Clark 26,4 h).

## Paso 3. Estaciones y descarga de series (etapa 3a)
- **Qué se hace:** elegir las estaciones candidatas (dentro de la cuenca y un margen), filtrarlas por la norma del tipo de estudio, descargar las series y medir la completitud real.
- **Sustento:** CAM (≥ 15 años y ≤ 10 % de faltantes); Res. 940/2026 (20 a 30 años, mínimo 10); SGC (≥ 30 años, < 20 % de vacíos); CAM B.2 para estaciones de fuera con justificación.
- **Entradas / salidas:** cuenca del paso 1 / series crudas por estación, resumen de completitud, mapa de huecos, tabla consolidada.
- **Existe:** el descargador DHIME completo (`modules/ideam_downloader.py`, `mapa_huecos.py`, `tabla_consolidada.py`, `escaner.py`).
- **Falta:** vincular el descargador a la cuenca del estudio, filtros por norma, puntaje por estación y clases pilar, apoyo y compuesta, margen justificado con la curva correlación-distancia.

## Paso 4. Control de calidad de las series (etapa 3b)
- **Qué se hace:** detectar valores imposibles, repetidos, fuera de rango y anómalos, y marcarlos sin borrarlos.
- **Sustento:** IDEAM, Manual M-GDI-M-M005 y control de calidad automático 2007; OMM-1269 (2021); manual de INQC; Res. 940/2026 (detección de anómalos obligatoria).
- **Entradas / salidas:** series crudas / series con banderas de calidad y reporte de sospechosos.
- **Existe:** `modules/calidad.py` (niveles de aprobación del IDEAM).
- **Falta:** pruebas de anómalos, reporte por estación, integración con el puntaje del paso 3.

## Paso 5. Homogeneidad y consistencia (etapa 3c)
- **Qué se hace:** probar que la serie no tiene saltos por cambio de sitio o instrumento; doble masa; unir estaciones compuestas.
- **Sustento:** OMM-1245 (2020), OMM-TD 1186 (2003), OMM-100; historia y visitas de la estación del DHIME como metadatos; CAM y Res. 940/2026 (homogeneidad obligatoria).
- **Entradas / salidas:** series con banderas / series homogéneas o con quiebre declarado.
- **Existe:** extracción de historia de estaciones (`ideas/historia-estacion/`) como insumo.
- **Falta:** pruebas de homogeneidad (absolutas y relativas), doble masa, estaciones compuestas.

## Paso 6. Relleno con validación cruzada (etapa 3d)
- **Qué se hace:** rellenar huecos con donantes filtradas; se corren todos los métodos, se ocultan datos reales y gana el de menor error; si ninguno es bueno, el hueco queda declarado.
- **Sustento:** IDEAM GCI-VH-MO001 (razón normal, R > 0,8); OMM-1203 (insesgado, huecos pequeños); Longman et al. (2020); Valencia-González (2022); CHIRPS corregido según IDEAM-METEO/002-2018 y SGC §4.3.3. El promedio simple se descarta y el informe lo explica.
- **Entradas / salidas:** series homogéneas / series completas con bandera de dato observado o estimado y error de validación por estación.
- **Falta:** todo, incluida la doble masa posterior al relleno.

## Paso 7. Clima y régimen (etapa 4)
- **Qué se hace:** lluvia media de la cuenca, temperatura, ETP y ETR, régimen mensual, El Niño y La Niña, clasificación Caldas-Lang.
- **Sustento:** POMCA CAR 2019 (Kriging, validación cruzada); IDEAM 2022 (vecino natural); FAO-56 y Hargreaves modificada (ENA 2018); Budyko (ERA ec. 7); NT IDEAM 2021-003; ONI de la NOAA; IDEAM 2005.
- **Entradas / salidas:** series completas del paso 6 y DEM / mapas de isoyetas y temperatura, balance, régimen, fases ENSO.
- **Falta:** todo. Meta: POMCA Teusacá, P 968,17 mm/año, ETR 711,06 mm/año.

## Paso 8. Suelos, coberturas y número de curva (etapa 5)
- **Qué se hace:** cruzar coberturas y suelos, asignar el grupo hidrológico (a decisión del hidrólogo) y calcular el CN ponderado por subcuenca en AMC I, II y III.
- **Sustento:** método SCS en INVÍAS §2.7.2; guía SGC-UNAL (Ávila 2016); POMCA Vol. V Tabla 2.9, con la corrección de tejido urbano (89, 92, 94, 95); Corine adaptada a 1:25.000.
- **Entradas / salidas:** subcuencas del paso 1, coberturas CAR 2017, suelos IGAC / mapas de grupo, cobertura y CN; tabla con CN, S e Ia.
- **Existe:** insumos descargados en `insumos-etapa5/`.
- **Falta:** cruce espacial, interfaz de confirmación del grupo, cálculo y mapas.

## Paso 9. Análisis de frecuencia, IDF y lluvia de diseño (etapa 6)
- **Qué se hace:** buscar la IDF oficial cercana; si no, ajustar distribuciones a los máximos de 24 h, elegir por pruebas de bondad, construir IDF y hietogramas de bloque alterno.
- **Sustento:** IDF IDEAM-UNAL (131 estaciones; se usa la tabla Gumbel y la ecuación solo para interpolar); MADS 2018 (distribuciones, KS, Chi², AIC/BIC); SGC §4.3.2 y fig. 18 (Díaz-Granados, no extrapolar más de 2n); periodos 2, 2,33, 5, 10, 15, 25, 50, 100 años.
- **Entradas / salidas:** series completas del paso 6, Tc del paso 2 / curvas IDF, lluvia de diseño por periodo de retorno, hietogramas, factor areal.
- **Existe:** `idf/` con parámetros oficiales extraídos y validados.
- **Falta:** análisis de frecuencia, Díaz-Granados, hietogramas. Pendiente de la CAR: curvas de San Luis (2120040) y Parque Sopó (2120134).

## Paso 10. Modelo lluvia-escorrentía y caudales de diseño (etapa 7)
- **Qué se hace:** modelo por subcuencas con pérdidas CN, hidrograma unitario SCS (retardo 0,6 Tc), tránsito Muskingum-Cunge, flujo base por recesión; elegir la rama del árbol de caudal de diseño del IDEAM.
- **Sustento:** IDEAM 2017 (guía de mapas de inundación, 5.4.1.2); Protocolo IDEAM 2018; ANLA 2026 (7.4, 7.5); SGC fig. 22; POMCA Vol. V; manual HEC-HMS resumido en `manual-hec-hms/`.
- **Entradas / salidas:** subcuencas, Tc, CN, lluvia de diseño / hidrogramas y caudales pico para 2 a 100 años, exportación a HEC-HMS.
- **Falta:** todo. Primero un modelo de evento sin calibrar. Metas oficiales: CAR T2 25,6 a T100 65,9 m³/s; Puente Adobes T100 71,7 m³/s. Pendiente de la EAAB: curva y regla del embalse San Rafael.

## Paso 11. Calibración, validación e incertidumbre (etapa 7)
- **Qué se hace:** análisis de sensibilidad, calibración con 2/3 y validación con 1/3 (o 60-70 % y 30-40 %), métricas y evaluación de incertidumbre. Sin eventos observados, el modelo se declara «sin calibrar» y se valida con cifras oficiales.
- **Sustento:** Res. 940/2026 (r y NSE, tablas de Molnar 2011); MADS 2018 (dos criterios a la vez); ANLA 2026 (NSE, KGE, RMSE, PBIAS, error de tiempo al pico).
- **Falta:** todo.

## Paso 12. Amenaza por avenidas torrenciales
- **Qué se hace:** índices morfométricos de torrencialidad contra los rangos de 204 eventos colombianos, caudal líquido y sólido, zonificación de amenaza.
- **Sustento:** SGC-PUJ, Guía de zonificación de amenaza por avenidas torrenciales; resumen en `guia-hidrologica/resumen-sgc-torrenciales-y-res-2130.md`; IDEAM ERA 2013 (IVET).
- **Entradas / salidas:** paso 2, 9 y 10 / clasificación de torrencialidad y mapa de amenaza.
- **Falta:** todo. No está detallado en el plan; hay que diseñarlo antes.

## Paso 13. Caudal ambiental
- **Qué se hace:** curvas de duración de caudales, índice de regulación hídrica y caudal ambiental.
- **Sustento:** Res. 2130/2019 y su anexo metodológico (río Bogotá); IDEAM ENA 2018; IDEAM GCI-VH-MO001.
- **Entradas / salidas:** series de caudal y del paso 7 / curvas de duración, IRH, caudal ambiental.
- **Falta:** todo. El plan dice que se detalla aparte.

## Paso 14. Informe, memoria de cálculo y firma (etapa 8)
- **Qué se hace:** generar el informe con los 18 capítulos, cada dato con su marca de fuente, más anexos; el ingeniero lo revisa y lo firma.
- **Sustento:** Anexo 9 del Protocolo IDEAM 2018; Res. 940/2026 (APA, NTC 1000, PDF/A, GPKG); CAM 3.1.6 (matrícula COPNIA).
- **Entradas / salidas:** todo lo anterior / PDF/A, .docx editable y carpeta de anexos.
- **Existe:** estructura de 18 capítulos y bibliografía APA.
- **Falta:** generador de PDF/A y .docx, tablas y figuras, textos en lenguaje sencillo. Conviene arrancar un esqueleto temprano y llenarlo capítulo a capítulo. La herramienta entrega un borrador técnico, no un documento firmado.

---

## Orden recomendado de construcción
1. Cerrar el paso 1 (PR #37, #38, subcuencas con deslizable, prueba de borde).
2. Paso 2, morfometría: es pequeño, determinista y se valida con el POMCA.
3. Pasos 3 a 6, la cadena de datos: es lo más grande y lo que decide la calidad.
4. Pasos 7 y 8 en paralelo, luego el 9.
5. Pasos 10 y 11: primero modelo sin calibrar contra cifras de la CAR.
6. Esqueleto del informe (14) en paralelo desde el paso 2.
7. Pasos 12 y 13 después del informe base.
8. Trámites con plazo largo, ya: derechos de petición a la CAR (curvas IDF, mapa de CN, términos de referencia) y a la EAAB (embalse San Rafael).

**Producto mínimo sugerido:** cuenca + morfometría + IDF oficial + CN + hidrograma sin calibrar + informe base, antes de las partes costosas.
