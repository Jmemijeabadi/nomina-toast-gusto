# Payroll Workspace — candidato de aceptación

La aplicación existente V9 (`app.py`) permanece intacta. El nuevo punto de entrada es `app_expert.py`. No cambia el motor de cálculo, la configuración de Neon, los secretos ni las operaciones de Gusto. Los únicos cambios remotos posibles son las confirmaciones explícitas de mapeo en las tablas existentes (igual que en V9). Gusto se consulta en solo lectura.

## Qué problema resuelve
- Una vista operativa por periodo, con calendario oficial y estado de Gusto por LLC; ausencia o ambigüedad no se toma como pendiente. Los periodos ya procesados o con estado desconocido permiten análisis y cálculo, pero no liberación para pago.
- Dos reportes de propinas, con fecha, contenido, duplicidad y validación de importes. Si el contenido no permite distinguir la sucursal, el operador debe confirmarla. No interpreta un reporte faltante como cero. Se exige ambos reportes para la corrida conjunta; no admite una liberación independiente por LLC todavía.
- Una ficha por registro de empleado con actividad que agrupa identidad, puesto, compensación y otros controles. Guarda vínculos mediante el almacén existente. Las coincidencias históricas y cruzadas son evidencia, no destino autorizado. Los casos de empleados sin actividad y los cambios de vínculo se consultan en Empleados. El pago de empleados dados de baja, correcciones históricas y relaciones laborales cruzadas requieren un procedimiento especial; no se automatizan.
- Vista previa de regular/OT/doble OT, primas, propinas, cargos y balance origen/archivo/pendientes/manual. Las partidas manuales de Bonita no se confunden con dinero ya transferido.
- Aprobación explícita local: reconsulta calendario, mapeos, turnos y salarios, vuelve a calcular y compara el contenido. Si cambia un dato relevante, se invalida y exige nueva revisión. La exportación requiere estado pendiente de ambas LLC, entradas actuales, cero bloqueos, revisión de avisos y aprobación de esta sesión. La revalidación de liberación caduca en cinco minutos; el archivo previamente descargado no se puede revocar.
- Configuración separada y JSON de soporte seudonimizado. Historial muestra estados de periodos consultados en Gusto, no un libro de aprobaciones locales.

## Cómo probar sin reemplazar producción

1. Conservar la rama y app V9. Crear una rama de prueba con GitHub Desktop, copiar el ZIP al repositorio privado y revisar los archivos añadidos. No subir diagnósticos reales ni secretos.
2. Con `requirements.txt` instalado, ejecutar `streamlit run app_expert.py` en un entorno autorizado. Alternativamente desplegar una app privada de prueba en Streamlit Cloud seleccionando `app_expert.py` como main file. No ejecutar V9 y el candidato simultáneamente contra las mismas sesiones OAuth durante la prueba; no duplicar archivos de tokens. Usar los Secrets existentes con acceso autorizado, sin generar otra clave Fernet. Las confirmaciones de mapeo en esa base son cambios reales y compartidos con V9: comenzar solo con lectura; usar una base/sandbox aislada para pruebas de escritura de mapeos si está disponible.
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

Para probar: abrir `app_expert.py`, consultar calendario, analizar periodo, usar Resolver desde Resumen, guardar un CSV válido, cambiar a Incidencias y volver a Propinas, confirmar que el reporte sigue guardado, cambiar de periodo y comprobar que se descarta. Verificar que el menú lateral cambia realmente el área de trabajo. No se habilitan escrituras en Gusto. Las 8 pruebas nuevas son offline; falta comprobar navegación y aspecto con Streamlit real. El entorno no dispone de Streamlit y no permitió instalarlo desde el índice disponible.
