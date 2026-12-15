> **Guía vigente: [README_OPERACION.md](README_OPERACION.md).** Esta versión usa `app.py`, una pantalla Preparar nómina y Desarrollo con contraseña separada. Las secciones históricas siguientes documentan versiones anteriores; no seguir sus pasos de navegación o políticas supersedidas.

> **Entrada única vigente:** `app.py` (RC3 identidad y puestos). Las instrucciones antiguas quedan subordinadas al modo CSV completo.

# Payroll Workspace — candidato de aceptación

La aplicación consolidada usa únicamente `app.py`. No cambia el motor de cálculo, la configuración de Neon, los secretos ni las operaciones de Gusto. Los únicos cambios remotos posibles son las confirmaciones explícitas de mapeo en las tablas existentes (igual que en V9). Gusto se consulta en solo lectura.

## Qué problema resuelve
- Una vista operativa por periodo, con calendario oficial y estado de Gusto por LLC; ausencia o ambigüedad no se toma como pendiente. Los periodos ya procesados o con estado desconocido permiten análisis y cálculo, pero no liberación para pago.
- Dos reportes de propinas, con fecha, contenido, duplicidad y validación de importes. Si el contenido no permite distinguir la sucursal, el operador debe confirmarla. No interpreta un reporte faltante como cero. Se exige ambos reportes para la corrida conjunta; no admite una liberación independiente por LLC todavía.
- Una ficha por registro de empleado con actividad que agrupa identidad, puesto, compensación y otros controles. Guarda vínculos mediante el almacén existente. Las coincidencias históricas y cruzadas son evidencia, no destino autorizado. Los casos de empleados sin actividad y los cambios de vínculo se consultan en Empleados. El pago de empleados dados de baja, correcciones históricas y relaciones laborales cruzadas requieren un procedimiento especial; no se automatizan.
- Vista previa de regular/OT/doble OT, primas, propinas, cargos y balance origen/archivo/pendientes/manual. Las partidas manuales de Bonita no se confunden con dinero ya transferido.
- Aprobación explícita local: reconsulta calendario, mapeos, turnos y salarios, vuelve a calcular y compara el contenido. Si cambia un dato relevante, se invalida y exige nueva revisión. La exportación requiere estado pendiente de ambas LLC, entradas actuales, cero bloqueos, revisión de avisos y aprobación de esta sesión. La revalidación de liberación caduca en cinco minutos; el archivo previamente descargado no se puede revocar.
- Configuración separada y JSON de soporte seudonimizado. Historial muestra estados de periodos consultados en Gusto, no un libro de aprobaciones locales.

## Cómo probar sin reemplazar producción

1. Conservar la rama y app V9. Crear una rama de prueba con GitHub Desktop, copiar el ZIP al repositorio privado y revisar los archivos añadidos. No subir diagnósticos reales ni secretos.
2. Con `requirements.txt` instalado, ejecutar `streamlit run app.py` en un entorno autorizado. Alternativamente desplegar una app privada de prueba en Streamlit Cloud seleccionando `app.py` como main file. No ejecutar V9 y el candidato simultáneamente contra las mismas sesiones OAuth durante la prueba; no duplicar archivos de tokens. Usar los Secrets existentes con acceso autorizado, sin generar otra clave Fernet. Las confirmaciones de mapeo en esa base son cambios reales y compartidos con V9: comenzar solo con lectura; usar una base/sandbox aislada para pruebas de escritura de mapeos si está disponible.
3. Ejecutar `python -m unittest discover -q`. La suite nueva es offline. Streamlit no está instalado en el entorno de desarrollo: las pruebas AppTest omitidas de la suite original no validan este nuevo entrypoint. No se comprobó renderizado ni la conexión real desde el candidato.

## Criterios de aceptación antes de cambiar el entrypoint de producción

- Abrir, analizar un periodo histórico y verificar estado oficial para ambas LLC. Una nómina procesada debe impedir exportar para pago.
- Comparar resultados exactos del mismo periodo y los mismos reportes con V9 y con una nómina real previamente aprobada: por empleado, puesto y concepto; no basta comparar totales globales. Investigar cualquier diferencia.
- Confirmar un vínculo de prueba autorizado; comprobar lectura posterior y persistencia después de cerrar sesión. Revisar equivalencia de puesto, recontratación, empleado de baja, registro duplicado y trabajador de ambas LLC.
- Validar reportes reales de ambas sucursales, incluyendo montos negativos, datos con formato monetario y casos de propinas manuales. Si las validaciones estrictas rechazan formatos legítimos, corregirlas con los archivos reales antes de usar el candidato para pagar.
- Verificar que las descargas no aparezcan con horas, primas o propinas retenidas; cuando cambie un reporte, estado Gusto, un mapeo, compensación o turno; cuando haya una falla de conexión; o si falta aprobación. Una corrida histórica debe seguir siendo consultable, no una autorización para pagar otra vez.
- Validar tiempos, accesibilidad, renderizado en navegador, navegación entre secciones y experiencia del operador con usuarios reales. Incluir el escenario de salida y regreso con trabajo pendiente.
- Antes de producción: crear historial durable de corridas, evidencia de aprobaciones con usuario autenticado, reglas laborales validadas por responsable de nómina, tratamiento de salarios fijos, bajas/final pay, ajustes/off-cycle y conciliación posterior a la importación en Gusto. El motor heredado no se certifica por las pruebas unitarias. No se habilitan escrituras en Gusto ni se declara pago ejecutado.

## Decisiones de alcance

La primera entrega es un candidato funcional separado, no un release definitivo. No añade tablas de base de datos ni cambios de infraestructura. Las aprobaciones y corridas nuevas solo existen en la sesión; el historial persistente de decisiones de mapeo ya existía. No se almacena una aprobación con identidad autenticada. El periodo conjunto requiere que ambas empresas tengan nómina regular pendiente, lo que deliberadamente impide liberar una LLC por separado. No se asegura que la inferencia de coincidencias o las tarifas sean correctas sin validación humana. No hay cálculo de pago neto ni envío de nómina; Gusto sigue siendo el sistema de pago. El cálculo previo de impacto salarial es base, no deuda confirmada.

## Revisión de navegación — Payroll Workspace

El menú lateral se abre por defecto y permanece disponible: Resumen, Incidencias, Propinas, Revisar y exportar, Directorio, Historial, Configuración. El espacio derecho muestra únicamente la sección seleccionada. Resumen enlaza directamente a las tareas; cada pantalla explica su propósito. La selección de periodo permanece en el encabezado de las pantallas operativas.

Los reportes de Tips Manager deben guardarse explícitamente en la pantalla Propinas. Sus bytes se mantienen exclusivamente en memoria de la sesión (no en Neon ni en GitHub) y se vuelven a validar al navegar. Cambiar de periodo, salir de sesión o cambiar de conexión descarta los reportes guardados; al seleccionar un archivo distinto se invalida la corrida anterior. La aprobación y las descargas mantienen los controles del candidato original. Historial sigue mostrando estados de Gusto, no aprobaciones durables. El cierre de sesión elimina el estado local, no revoca el OAuth.

Para probar: abrir `app.py`, consultar calendario, analizar periodo, usar Resolver desde Resumen, guardar un CSV válido, cambiar a Incidencias y volver a Propinas, confirmar que el reporte sigue guardado, cambiar de periodo y comprobar que se descarta. Verificar que el menú lateral cambia realmente el área de trabajo. No se habilitan escrituras en Gusto. Las 8 pruebas nuevas son offline; falta comprobar navegación y aspecto con Streamlit real. El entorno no dispone de Streamlit y no permitió instalarlo desde el índice disponible.

## Candidata de validación histórica (entrega de cierre)

No modifica el motor de horas, overtime, propinas, primas, mapeos ni esquemas SQL. Mantiene Gusto en solo lectura para producción. Usar **`app.py`** como punto de entrada. Sustituir todos los archivos de la entrega juntos, no únicamente el punto de entrada. Mantener los Secrets existentes y las decisiones en Neon; conservar copia de configuración personalizada antes de copiar los CSV base. No ejecutar dos consumidores OAuth simultáneamente.

### Prueba operativa con 19 septiembre–2 octubre de 2026

1. Historial → seleccionar ese periodo → Consultar detalle en Gusto. Revisar número de páginas, empleados y diferencia gross pay vs suma del detalle. Descargar `historico_gusto_...json` si se requiere soporte. El histórico anterior de Bonita tenía 25 registros, $34,613.17 en detalle y $66,679.93 gross pay; Gaslamp tenía 24 y detalle $40,426.66. El nuevo histórico debe superar la limitación de primera página, no se presupone el número de empleados pagados.
2. Resumen → seleccionar exactamente el mismo periodo → Analizar periodo. Propinas → guardar los dos EmployeeTipTotals de ese periodo, verificar origen.
3. Revisar y exportar → Calcular vista previa → Consultar histórico y conciliar. Se permite una vista previa con incidencias, pero no se libera para pago un periodo procesado. Los nombres se muestran localmente si el catálogo los conoce; el JSON contiene alias de sesión. Descargar `conciliacion_...json` y el diagnóstico en Configuración sin cerrar sesión.
4. Revisar las diferencias, los casos de empleados/puestos sin destino, los importes retenidos, las tarifas con vigencia insuficiente y los conceptos que requieren revisión humana. Confirmar vínculos sólo con evidencia de identidad; que coincidan las horas no basta.

### Paginación y alcance

`gusto_history_pages.py` consulta páginas de 25 hasta una página corta; en múltiplos exactos solicita una página adicional. Valida UUID de nómina/empresa, estado procesado, metadatos estables, duplicados, límite de páginas y continuación indicada. Consulta las opciones `--help` de la CLI aislada (sin credenciales); si están disponibles usa flags nativos de paginación, o GET mediante `api request` si la sintaxis coincide. Si no están disponibles utiliza el endpoint GET documentado (versión API 2025-06-15) con la sesión del ambiente correcto. En modo vault, primero ejecuta la lectura CLI existente para renovar OAuth si hace falta, luego abre el mismo vault bajo lease y selecciona un único token de un único slot de ambiente. No implementa refresh alternativo, no escribe credenciales fuera del vault ni permite redirecciones, no registra tokens ni cuerpos de error. Si el formato de credencial, permisos o API no se reconocen, falla explícitamente. Esta ruta directa exige Python 3.11+ (`tomllib`); Streamlit usa el entorno Python configurado en el despliegue. No cambiar la versión de CLI o los secretos por anticipado.

La documentación de Gusto define `page` y `per`: https://docs.gusto.com/app-integrations/reference/get-v1-companies-company_id-payrolls-payroll_id . La CLI instalada y la lectura directa no se pudieron ejecutar contra producción aquí; las opciones de CLI y el formato exacto de los TOML reales todavía requieren aceptación en el despliegue. `pages_traversed` indica recorrido según el contrato, no certificación financiera. La suma de importes de detalle no necesariamente reproduce gross pay (PTO, conceptos no incluidos y otros ajustes), por eso la diferencia es evidencia, no un ajuste automático.

### Comparación

`gusto_history_compare.py` cruza código de empleado/empresa y título de puesto único con UUID del catálogo de la corrida; no adivina identidad por nombre ni usa historial para modificar tarifas. Compara regular, OT, doble OT, propinas por puesto, sumas de propinas/cargos por empleado (incluidas las partidas manuales de Bonita), y tarifa regular efectiva observada cuando hay una tarifa vigente única verificable. Tolerancia 0.01 en cada concepto comparable. Las primas se muestran en horas calculadas y dólares históricos por separado: no se convierten a dinero sin una tarifa regular aplicable verificada. PTO y otros conceptos no homologados aparecen como revisión. Los empleados ausentes o excluidos en el histórico no se convierten a cero. El comparador no reconstruye empleados inactivos ni salarios históricos que el catálogo actual no permita validar. No certifica gross/net, impuestos, pago de primas ni exactitud legal del motor; no libera exportaciones automáticamente.

Pruebas: `python -m unittest discover -q`. No incluir datos de nómina reales ni diagnósticos en el repositorio. El histórico y las aprobaciones permanecen en sesión, no se agregaron tablas.

### RC3: CSV completo en ambas LLC

El flujo `app.py` usa `complete_csv=True` para generar y revalidar. Las propinas de Bonita dejan de quedar en una lista manual: las partidas verificadas se serializan en las columnas existentes de Gusto. Los controles se aplican según `tip_delivery` de la corrida, no según la constante legacy. La aprobación exige cero captura manual. Los ajustes posteriores a la importación son responsabilidad de Gusto y su operador; no reimportar sin revisar. Ver la sección RC3 de `ENTREGA_PILOTO.md`, que reemplaza las instrucciones anteriores de captura manual.

## RC3 — Excepciones por periodo (app.py)

Esta actualización conserva los vínculos de personas y puestos, las credenciales OAuth, las dos plantillas Smart Import y los controles de exportación. No se ejecutan escrituras de nómina en Gusto o Toast. No requiere migración SQL: utiliza el estado y las auditorías cifrados existentes de Neon, por empresa y ubicación.

### Casos con identidad vinculada, pero sin destino laboral

En **Incidencias** (también en **Directorio**), selecciona al empleado. En la tarjeta **Registrar seguimiento de esta incidencia**, indica operador, acción y justificación/referencia de evidencia, y pulsa **Guardar seguimiento**. Las acciones distinguen corrección en Gusto, revisión administrativa, declaración de pago separado, corrección de Toast y revisión de tarifa. Se guardan exclusivamente para el periodo seleccionado; las cantidades observadas se registran junto a la decisión cuando están disponibles. Si no existe corrida vigente, las horas retenidas, primas y propinas no se presentan como cero: se registran como desconocidas. El dato `source_hours` representa horas observadas en el análisis, no necesariamente horas retenidas.

**Importante:** este seguimiento no verifica un pago externo, no certifica una tarifa ni convierte una incidencia abierta en una obligación atendida. Un pago separado declarado debe contrastarse con evidencia real; esta versión no incorpora verificación de pagos externos ni una dispensa para liberar archivos incompletos. Para desbloquear el archivo de pago, corrige los datos de origen que correspondan, consulta nuevamente y genera la vista previa; conserva las obligaciones sin destino bloqueadas. No reactives a un ex empleado solo para superar una prueba histórica. Los periodos ya procesados no se pueden liberar para pago.

### Propinas ambiguas

1. Guarda los dos CSV originales de Tips Manager en **Propinas**.
2. Calcula la vista previa. En **Preparar nómina**, la fila ambigua aparece como pendiente con su tarjeta de evidencia; en **Desarrollo → Revisar y exportar**, elige **Resolver pendientes → Resolver propinas ambiguas / seguimiento**.
3. En una fila con nombre ambiguo, comprueba los candidatos exactos de Toast, sus horas y puestos y su vínculo Gusto. Solo pueden elegirse registros vinculados con destino laboral autorizado en esa misma empresa. Selecciona al destinatario únicamente si verificaste el reparto original, indica el motivo y guarda.
4. Calcula otra vez. El motor vuelve a validar la identidad, el puesto y cada componente monetario con las reglas existentes. Un destino inválido permanece retenido. No se modifica el reparto de Toast ni se asignan automáticamente las cuentas de sistema. El motivo de traza `nombre_confirmado_por_operador` identifica la decisión explícita; `confirmacion_propina_no_vigente` indica que dejó de ser aplicable.

La decisión está ligada a empresa, ubicación, periodo, SHA-256 del archivo original, número y huella de la fila, GUID de Toast y UUID Gusto. Un archivo modificado o un periodo diferente no reutiliza la confirmación. No se infiere una identidad a partir del importe de propina. Para cuentas de sistema (por ejemplo Online Ordering), documenta el seguimiento y corrige el reparto en Toast con el responsable; no se fuerza un destinatario.

### Trazabilidad y retiro

Cada cambio utiliza el mecanismo de revisión compare-and-swap, cifrado y lectura posterior al guardado ya utilizado por los vínculos. En **Desarrollo → Revisar y exportar → Historial de decisiones → Retirar decisiones de este periodo / historial**, puedes retirar un seguimiento o una confirmación de fila, incluso de un archivo sustituido. El evento queda en `payroll_mapping_audit`; las identidades y equivalencias no se tocan. El historial de la interfaz muestra hasta las últimas 30 revisiones de la sucursal. Retirar no borra el historial ni restaura automáticamente una revisión completa. No borres ni modifiques `gusto_oauth_sessions`.

### Archivos de validación histórica

Después de calcular una vista previa vigente, abre **Descargar archivos de revisión (NO IMPORTAR)** y confirma el aviso. El ZIP incluye dos CSV con las cantidades calculadas, encabezados `revision_...` y una columna `NO_IMPORTAR`, además de un aviso. Sirven para comparar contenido, incluso con periodos históricos o bloqueados. **No son plantillas Smart Import y no deben importarse.** Los botones de descarga real, con sus encabezados originales, siguen sujetos a todas las validaciones anteriores y a aprobación fresca de una nómina regular pendiente. No se cambia el alcance: la operación termina al entregar ambos CSV válidos, antes de los ajustes manuales en Gusto.

El diagnóstico JSON incluye conteos de seguimientos y confirmaciones por periodo, sin las justificaciones privadas ni nombres; `stale_run` comprueba las entradas vigentes en lugar de marcar siempre `true`. Los importes de seguimiento pueden quedar desactualizados después de una corrección; son evidencia administrativa del momento del registro, no una nueva fuente de pago.

## RC3 — CSV completo operativo (política vigente)

Esta sección sustituye la entrega con pendientes y cualquier criterio anterior incompatible **en app.py**. Una vista previa puede estar incompleta; los archivos Smart Import definitivos nunca. Se conservan los vínculos, equivalencias y excepciones cifradas de Neon; no hay migraciones ni cambios de Secrets. No se escribe a Gusto ni se supervisan modificaciones posteriores a la importación.

Flujo: seleccionar periodo, analizar, vincular identidades con actividad, cargar ambos Tips Manager, calcular y revisar el resumen. Cuando todos los destinos sean válidos, confirmar una sola vez y descargar el ZIP de los dos CSV. Las diferencias de tarifas son advertencias; no se exige documentar cada diferencia ni se modifica la tarifa de Gusto. El puesto individual guardado tiene prioridad. Un empleado verificado con exactamente un puesto real horario y una fila válida puede usarlo automáticamente para horas, propinas y cargos, aun si la equivalencia general no corresponde a su catálogo. No se sustituye una equivalencia individual explícita inválida ni se adivina entre varios puestos o nombres ambiguos. Una selección de propinas por fila conserva la vigencia por archivo y periodo.

Solo se libera si todas las horas, primas, propinas y cargos de las fuentes procesadas están asignados a destinos válidos, sin partidas retenidas, excluidas con actividad, importes neteados sin resolver, ni captura manual. Los componentes monetarios de cada destino se contrastan al centavo con los CSV; se mantiene la tolerancia existente de redondeo de horas (0.05 h), con cuadre por empresa, empleado y puesto. También se conservan los controles de reportes, integridad, turnos abiertos, periodo cerrado y pendiente en Gusto, vigencia de datos y aprobación. Una identidad vinculada no basta si su perfil está inactivo o su puesto no figura en una fila válida; debe resolverse en Gusto si corresponde. Las cuentas de sistema con importes requieren corregir el reparto en origen. Las notas administrativas no autorizan omitir obligaciones.

El ZIP definitivo contiene los dos CSV Smart Import con encabezados originales y `LEER_ANTES_DE_PROCESAR.txt` con advertencias. No contiene CSV parciales ni un reporte de partidas para captura posterior. El botón de revisión NO IMPORTAR continúa disponible para periodos históricos o vistas previas con pendientes, con encabezados diferenciados intencionalmente. Las pruebas locales no sustituyen una importación real en una nómina nueva y pendiente.

### RC3 — Vista previa primero

En **Revisar y exportar**, la tabla Smart Import aparece antes de los
controles de descarga y de cualquier análisis. Con el periodo analizado y los
dos reportes de Tips Manager guardados, la vista previa se calcula al entrar
si no hay una corrida vigente. Se puede actualizar manualmente; un error no
provoca reintentos automáticos repetidos. Las pestañas Plaza Bonita y Gaslamp
muestran las filas serializadas por `csv_de_gusto`, con todas las columnas,
los códigos y los campos vacíos sin reinterpretar.

Las incidencias pendientes no ocultan la vista previa: aparece un aviso
breve, con acceso a **Resolver pendientes**. El cuadre, la trazabilidad,
los avisos y la conciliación histórica se consultan únicamente al elegir
**Análisis y conciliación**. Las decisiones de excepción se consultan en
**Historial de decisiones**. Los archivos de revisión siguen disponibles con
encabezados NO IMPORTAR. No se altera el contrato de exportación completa:
la descarga Smart Import requiere cobertura íntegra, calendario pendiente,
aprobación y revalidación. No se modifican las conexiones ni los datos de Neon.
