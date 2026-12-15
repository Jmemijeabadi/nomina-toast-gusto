> **Guía vigente: [README_OPERACION.md](README_OPERACION.md).** Esta versión usa `app.py`, una pantalla Preparar nómina y Desarrollo con contraseña separada. Las secciones históricas siguientes documentan versiones anteriores; no seguir sus pasos de navegación o políticas supersedidas.

> **Entrada única vigente:** `app.py` (RC3 identidad y puestos). Las instrucciones antiguas quedan subordinadas al modo CSV completo.

# Nómina Toast–Gusto | Piloto de entrega

## Alcance congelado

Se mantiene Streamlit, con el menú lateral existente y el flujo Resumen → Incidencias → Propinas → Revisar y exportar. No se desarrolla otro frontend, MCP ni se cambia el motor de nómina. `app.py` es la entrada del piloto; No se habilitan escrituras en Gusto producción.

## Instalación

1. Guardar una copia o etiqueta Git de la versión desplegada. Trabajar en una rama privada de prueba. Copiar el contenido de esta carpeta al repositorio, incluyendo `.streamlit/config.toml`, sin sustituir secretos, `.git` ni mapas locales más recientes.
2. Mantener los Secrets existentes. No volver a autenticar Gusto ni duplicar credenciales OAuth. Evitar ejecutar ambos frontends contra las mismas sesiones al mismo tiempo. El piloto usa los mismos mapeos en Neon: confirmar un vínculo es una escritura real, incluso en un periodo histórico.
3. En Streamlit usar `app.py` como main file. La app debe ser privada y con acceso autorizado; la contraseña compartida y el nombre declarado no sustituyen identidades individuales. Las credenciales nunca van al repositorio.
4. Ejecutar `python -m unittest discover -q` en un entorno con las dependencias. Para reproducir el piloto localmente: `streamlit run app.py`.

## Controles añadidos a la entrega

- Verificación adicional de los CSV serializados, destinos duplicados, horas negativas o no finitas, totales y partidas manuales.
- Bloqueo por reporte vacío, filas incompletas, columnas sobrantes, encabezados duplicados, importes inválidos y reportes equivalentes de ambas sucursales aunque cambie el orden, formato de línea o BOM.
- Revisión de consistencia entre reportes guardados y los importes procesados.
- La firma de aprobación incluye avisos, revisiones, cambios tardíos y evidencia de mapeos, no solo los CSV.
- Guía de captura manual de propinas disponible al aprobar una corrida; no debe importarse como archivo Gusto.
- Streamlit mínimo 1.49 para soportar los argumentos de ancho usados en el código.

## Validación de aceptación con nómina real (imprescindible antes de pagar)

Usar primero un periodo **ya pagado** como 14–27 de noviembre de 2026. Se puede calcular vista previa, pero nunca liberar como nómina regular pendiente. Reunir los dos CSV originales EmployeeTipTotals del mismo periodo y evidencia de la nómina aprobada en Gusto de ambas LLCs, con código de empleado, puesto, horas regulares, OT, doble OT, primas, propinas cheque/efectivo y cargos de servicio. Si el informe final de Gusto expresa un concepto en dólares y no en horas, verificar la tarifa y unidad antes de comparar. No utilizar el pago neto como sustituto de estos conceptos.

| Prueba | Criterio de aceptación |
|---|---|
| Acceso y calendario | App abre sin error; ambas LLC identificadas; periodo pagado en modo histórico. |
| Entradas | Ambos reportes auténticos reconocidos; reporte cruzado, inválido o duplicado no libera. |
| Identidades | Empleados con obligaciones aparecen y se vinculan únicamente al destino correcto; se verifica persistencia en Neon con un caso autorizado. |
| Cálculo | Comparar empleado + puesto + concepto con la nómina aprobada. Toda diferencia debe estar cuantificada y explicada; no basta el total global. |
| Captura manual | Comprobar los importes de Plaza Bonita también fuera del CSV de importación. |
| Reglas laborales | Responsable de nómina confirma semana laboral, OT/DT, descansos, compensación por periodo, asalariados y relaciones entre LLC. |
| Seguridad | Histórico bloqueado para pago; reporte inválido, obligaciones retenidas y fallo de consulta impiden liberar; revisar vigencia de aprobación. |
| UX | Operador completa el flujo en navegador real sin asistencia técnica, sin perder reportes al navegar. |
| Nómina pendiente | Una vez superado lo anterior, probar con un periodo pendiente, aprobar, importar los CSV y conciliar en Gusto antes de ejecutar pago. |

Registrar las diferencias y resultados; si alguna prueba crítica falla, no utilizar la corrida para pago. En la primera entrega no se exige guardar un historial durable nuevo; conservar evidencia de la aprobación, archivos y conciliación en el repositorio documental privado autorizado, nunca en GitHub.

## Evidencia y límites de esta compilación

`python -m unittest discover -q`: 476 pruebas contabilizadas, 464 aprobadas, 12 omitidas, cero fallos. Incluye 16 nuevos controles offline. `python -m compileall -q .`: completado. No se pudo instalar Streamlit desde el índice disponible; no se ejecutó AppTest ni se comprobó el renderizado real. No se conectó a Toast, Gusto o Neon en esta compilación. No se recibieron aquí los dos Tips Manager y una referencia de nómina pagada que permita certificar la conciliación por persona. El piloto no equivale a certificación de nómina, ni de cumplimiento laboral.

Los reportes y aprobaciones siguen siendo de sesión. Una descarga ya emitida no puede revocarse; verificar vigencia y conciliar en Gusto antes de pagar. Las dos LLC se liberan juntas en este flujo, sin modalidad independiente. El archivo manual de propinas requiere captura humana posterior. No se calcula pago neto ni se ejecutan pagos. Si un reporte genuino sin registros necesita procesarse, debe aprobarse un procedimiento explícito; este piloto lo rechaza en vez de inferir cero.

## Consulta histórica de Gusto (lectura)

En **Historial**, selecciona un periodo procesado en ambas empresas y pulsa **Consultar detalle en Gusto**. Descarga `historico_gusto_*.json`. Para relacionar los identificadores con el diagnóstico, analiza el mismo periodo en Resumen y descarga el diagnóstico técnico en Configuración sin cerrar sesión. Los alias no contienen UUID reales ni nombres. Los conceptos y cantidades son confidenciales; comparte únicamente con personal autorizado.

La consulta usa el `payroll_show()` existente, con el mismo vault de Neon y el mismo CLI, y comprueba empresa, UUID, periodo, fecha de cheque y estado procesado. No llama a prepare, update, calculate ni submit. No modifica tablas ni secretos; la renovación OAuth continúa con el procedimiento existente. Si la API no devuelve detalle, la respuesta está incompleta o se detecta una discrepancia, no se entrega el archivo conjunto. La completitud de paginación y los nombres efectivos de los conceptos de producción aún requieren una prueba real. El JSON es evidencia para conciliación, no un archivo para cargar a Gusto ni una certificación de pago. Se conserva en sesión únicamente. Los tests históricos son simulados, sin acceso a Gusto.


## RC1 — cierre de trazabilidad de propinas

- Instalar el ZIP completo sobre la entrega hotfix; conservar Secrets, Neon y mapeos. Entrada `app.py`. No ejecutar dos instancias sobre la misma sesión OAuth.
- Caso de aceptación: 19 sep–2 oct 2026, los dos EmployeeTipTotals originales (61 filas Plaza Bonita, 29 Gaslamp, total $35,997.24). Analizar, cargar archivos, calcular vista previa. En Revisar y exportar, abrir **Propinas: destino por fila de Tips Manager**. Cada fila procesada de un reporte aceptado indica origen, componentes, candidatos, destino o causa de retención. Revisar las coincidencias resueltas por nombre legal + horas del puesto; solo se usan vínculos existentes verificados y se exige que los demás candidatos sean archivados sin actividad del periodo. No se crean vínculos ni se deduce identidad a partir del pago histórico. No se resuelven homónimos activos, registros con actividad, diferencias de horas, montos negativos ambiguos ni puestos sin autorización.
- Los importes trazados como destinados a CSV o captura manual se comparan por empresa, empleado, puesto y componente contra las salidas. Las partidas pendientes, incluso las que netean cero, siguen bloqueando exportación. No se relaja la conciliación anterior.
- Toast Tips Manager es el origen; Gusto procesado puede incluir modificaciones manuales. No se fuerza coincidencia con el histórico, no se infieren ajustes autorizados sin evidencia. Plaza Bonita conserva captura manual; Gaslamp conserva CSV. No se cambia Cash Tips / Paycheck Tips / Service Charges. No ejecutar Run desde esta app; no se incorporaron escrituras en Gusto ni reconciliación del borrador pendiente en esta entrega.
- Para Tany: seleccionar periodo, cargar ambos CSV, resolver solo las partidas pendientes, revisar horas, tarifas, primas y propinas; aprobar únicamente una nómina pendiente sin bloqueos. Importar una sola vez; revisar y hacer ajustes autorizados en Gusto antes de procesar. Si se modifica un borrador ya importado, no volver a subir el CSV indiscriminadamente. El histórico nunca se libera para pago.
- Validación local: 520 pruebas contabilizadas (508 aprobadas, 12 omitidas). Se verificó el importador de los dos CSV reales con origen previamente identificado; los escenarios de resolución usan datos sintéticos. No se reproduce el catálogo completo real desde JSON anonimizados ni se accede a Neon/Gusto/Streamlit real en esta compilación. La recuperación de los $7,354.04 aún requiere la corrida del periodo en producción.

## RC2 — destino de captura de propinas y ajustes posteriores

- Sobre RC1, se admite un destino alternativo únicamente para propinas puras (sin gratuity/cargos por servicio ni importes negativos), con vínculo verificado de la misma empresa, un solo renglón de captura vigente, nombre legal exacto y horas positivas del puesto de Toast que coincidan con el reporte dentro de 0.02 h. No se sustituye una decisión individual de puesto, aun si dejó de ser válida. No se resuelven múltiples destinos ni identidades ambiguas. Se conserva el puesto original de Toast en la traza y se etiqueta `captura_propina_puesto_unico`. No cambia el cálculo de horas, tarifas o primas, ni los mapeos guardados.
- Gaslamp conserva sus columnas de propinas; Plaza Bonita conserva la lista de captura manual. Mantener los cargos por servicio separados y revisar los casos mixtos antes de exportar. La clasificación de propinas no se infiere del pago histórico.
- Las diferencias de propinas contra Gusto procesado se identifican como variaciones históricas a verificar, no como ajustes confirmados ni fallos demostrados. El control de integridad de Toast y los bloqueos de exportación permanecen. No se escribe ni se procesa payroll en Gusto; no reimportar sobre modificaciones manuales sin revisión del operador.
- Prueba de aceptación: instalar sobre RC1, mismo `app.py`, Secrets y Neon. Analizar 19 sep–2 oct 2026 con los mismos dos CSV. En Revisar y exportar comprobar traza por fila, cuadre de importes, destinos recuperados y bloqueos. La referencia RC1 es $29,772.88 asignados, 3,568.10 h asignadas y 395.07 h retenidas. A partir de los datos anonimizados, nueve filas por $2,469.68 parecen candidatas; falta verificar el nombre legal y el destino en ejecución real. El objetivo no es igualar los tips históricos. No exportar ni pagar un periodo procesado.
- Tras comprobar esta ruta, probar una nómina pendiente con Tany, resolver las obligaciones restantes y revisar el borrador antes de Run. La lectura del borrador no está integrada aún. No liberar una nómina bloqueada. 529 pruebas locales contabilizadas, 517 aprobadas, 12 omitidas, sin fallos; sin prueba de conexión real en esta compilación.

## RC3 — alcance definitivo: dos CSV completos

Esta sección reemplaza las instrucciones de captura manual de Plaza Bonita de las entregas anteriores. El punto de entrada soportado para esta entrega es `app.py`.

- La vista previa y la verificación final llaman al motor con `complete_csv=True`. Ambas empresas incluyen los importes de Toast asignados en `paycheck_tips`, `cash_tips` y `custom_earning_distributed_service_charges`, sin mezclarlos. No se emite una guía de captura manual de propinas. Se conserva el modo legacy únicamente para compatibilidad con otros consumidores y pruebas.
- Se mantienen los encabezados, orden, IDs y títulos de las plantillas de Gusto. No cambia la lógica de turnos, tarifas, primas, identidades, destinos, conexión ni almacenamiento. `missed_break_hours` permanece en horas; no duplicar el pago en `custom_earning_meal_break_violation`.
- Se exige política `csv_completo`, cero captura manual y trazabilidad disponible antes de liberar. No se permite reutilizar una corrida anterior con la política legacy. No se eliminan los controles de horas, primas, partidas retenidas, salarios, duplicidad, revisión y vigencia. Una vista previa con bloqueos no es un CSV autorizado para importar.
- La importación se realiza una vez en el payroll pendiente correcto, antes de los ajustes manuales de Tany. No reimportar sobre importes ya ajustados ni capturar por segunda vez las propinas incluidas. Los importes originales de Toast no sustituyen la obligación de revisar y clasificar correctamente los pagos antes del Run.
- La conciliación histórica es evidencia técnica opcional; los ajustes posteriores y el procesamiento de pagos quedan en Gusto. No se agrega escritura ni supervisión del borrador por API.

### Aceptación de entrega

1. Conservar Secrets y mapeos Neon; desplegar `app.py` desde el proyecto completo.
2. Elegir un periodo cerrado con payroll regular pendiente para ambas empresas; analizar, cargar los dos reportes y calcular. Resolver solo las excepciones del periodo, sin eliminar obligaciones para liberar archivos.
3. Verificar que el diagnóstico indique `tip_delivery: csv_completo`, `tips_a_mano: 0` y `tips_placed` igual al importe preparado de ambas empresas. Comprobar cash, paycheck y service charges por destino; no interpretar este control como coincidencia obligatoria con el histórico.
4. Aprobar únicamente sin bloqueos; descargar dos CSV. Importar en la empresa y periodo correspondientes y comprobar aceptación del formato y los importes antes de ajustar. Tany revisa y ejecuta Run en Gusto. La aplicación no procesa pagos.

La entrega local no certifica aceptación real de Smart Import: las pruebas son offline con plantillas existentes y empleados sintéticos. Es necesaria una prueba de aceptación de importación por el operador; no hay acceso directo al Gusto de producción desde el entorno de desarrollo. El periodo 2026-11-28 a 2026-12-11 ya estaba procesado en el último diagnóstico y no debe reimportarse.

### RC3 — revisión guiada (solo interfaz)

- Sigue utilizando `app.py`, los Secrets, los reportes y los mapeos existentes.
- En Incidencias, escribe una vez el nombre del operador. La cola prioriza identidades (primero las coincidencias recomendadas), luego puestos, marcajes, tarifas y demás controles. Selecciona la persona correcta y guarda. La recomendación es únicamente una sugerencia: requiere confirmación explícita; no se modifica ningún vínculo automáticamente.
- Si un candidato tiene un puesto sin nombre, código duplicado, vínculo ocupado u otro problema de catálogo, se muestra el motivo. Corrige el sistema de origen y vuelve a Analizar periodo. Si no puedes resolver un registro, revisa el siguiente: el registro queda pendiente y no se elimina ningún bloqueo.
- En Revisar y exportar, los detalles técnicos de bloqueo quedan en un desplegable; las partidas de Tips Manager sin destino muestran instrucciones. Los controles de exportación y los CSV de ambas empresas son exactamente los de RC3.
- La validación local cubre la lógica de cola, recomendaciones, ambigüedad, catálogos y regresión del motor. Falta prueba visual y operativa en Streamlit desplegado; no se realizaron cambios en Gusto/Neon.

## RC3 — Identidad y puestos (entrada principal app.py)

- El vínculo de identidad guarda el UUID de Gusto en la misma decisión `employee` y las mismas tablas de Neon; no requiere migración SQL. Puede confirmarse un registro activo, inactivo o incompleto de la misma LLC. Un vínculo confirmado no autoriza por sí solo un pago: el motor sólo usa el código y los puestos de la plantilla verificada, y conserva retenciones ante catálogos incompletos, colisiones o conflictos entre LLCs.
- En Incidencias y Directorio se muestran puestos trabajados en Toast, horas y tarifas de los turnos; se muestran también puestos asignados sin actividad si Toast los devuelve. En Gusto se muestran los puestos, título faltante, tarifa, unidad, estado y código. La lista de puestos de destino está limitada a los renglones válidos del empleado; una selección explícita guarda la equivalencia individual UUID a UUID. Si un perfil no produce renglones válidos, corrígelo en Gusto. No se modifica el catálogo remoto ni se cambia una tarifa automáticamente.
- Para aceptar: consultar/analizar, elegir a Kassandra (o un registro con título vacío), confirmar identidad, observar que deja de ser una incidencia de identidad pero queda como catálogo laboral pendiente. Verificar que al corregir el perfil en Gusto y volver a analizar se conserva el vínculo. Probar la lista de puestos en otro empleado válido, confirmar sólo un puesto autorizado y revisar que la equivalencia afecte el renglón correcto. Los bloqueos de CSV permanecen. El guardado en lote conserva la restricción a destinos completos; usar la tarjeta individual para identidades incompletas.
- `app.py` es la única aplicación. No ejecutar dos despliegues contra el mismo OAuth simultáneamente.
- Se verificaron pruebas offline y compilación; no se verificó UI con Streamlit real, ni escrituras en Neon, ni importación en Gusto. Mantener aplicación privada y secretos actuales.

## Consolidación de entrada única

Ejecutar `streamlit run app.py`. En una actualización de un repositorio existente, eliminar los antiguos archivos de entrada `app_expert.py` y `app_legacy.py` del repositorio (extraer un ZIP no elimina archivos anteriores). Cambiar el Main file path del despliegue a `app.py`. Mantener los secretos y la configuración vigente. Las pruebas exclusivas de la interfaz retirada se retiraron y las comprobaciones aplicables se trasladaron a la interfaz actual; los tests de cálculo y exportación siguen vigentes.

### Actualización RC3: excepciones

Usar `app.py` como único punto de entrada. Se añadieron seguimiento por periodo, confirmación explícita de fila ambigua de propinas, retiro auditable y descarga de revisión con formato deliberadamente distinto de Smart Import. No se requiere migración de Neon ni cambiar Secrets. Los seguimientos no autorizan omitir obligaciones ni verifican pagos externos. No se libera una nómina histórica o con bloqueos; revisar las instrucciones en README_WORKSPACE.md. Validación local con datos sintéticos, sin conexión a sistemas de producción.

## RC3 CSV completo operativo — criterio vigente

`app.py` utiliza la política `csv_completo_v2` de `payroll_delivery.py`: solo exporta Smart Import cuando el total de horas, primas, propinas y cargos de origen está asignado a destinos válidos, sin partidas pendientes. Las diferencias salariales son avisos, no confirmaciones obligatorias. Se mantiene la resolución automática de puesto horario único y se amplía a los componentes monetarios de un empleado identificado. No se altera una equivalencia individual guardada; si hay varias opciones, se requiere la selección correcta. Los archivos históricos son de revisión NO IMPORTAR. No se modifica Gusto ni la estructura de Neon. Ver última sección de README_WORKSPACE.md.
