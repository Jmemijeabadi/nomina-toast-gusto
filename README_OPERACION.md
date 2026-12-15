# Tacos El Franc — preparación de nómina

**RC3 · Operación y Desarrollo.** Esta guía sustituye las instrucciones de navegación de versiones anteriores. El único entrypoint es `app.py`. Los módulos del motor, plantillas Smart Import, integración OAuth, mapeos cifrados de Neon y política `csv_completo_v2` se conservan.

## Despliegue

1. El repositorio `nomina-toast-gusto` es **público**: todo lo que se sube queda a la vista de cualquiera. Parte siempre de la versión actual de `main` (no sustituyas archivos con un ZIP viejo). Nunca subas credenciales, Secrets, diagnósticos ni CSV reales. Commit, push, reinicio de Streamlit. El main file es `app.py`.
2. En Streamlit Cloud → Settings → Secrets, agrega `DEVELOPMENT_PASSWORD` con una contraseña fuerte, exclusiva del equipo técnico y distinta de `APP_PASSWORD`. No pongas la contraseña real en el repositorio ni la compartas con operadores. Sin esa configuración, la operación normal funciona y Desarrollo permanece cerrado. Las otras variables permanecen iguales; no ejecutar SQL ni cambiar la clave Fernet.
3. No ejecutar instancias duplicadas contra las mismas sesiones OAuth durante una prueba. El almacenamiento de mapeos es compartido y las decisiones de prueba se guardan de verdad en Neon. No se cambia Gusto o Toast desde la app.

## Operación habitual

- Entra con `APP_PASSWORD`. En **Preparar nómina**, consulta periodos si aún no hay calendario. Selecciona periodo; se consultan automáticamente los catálogos y turnos una vez. Usa **Actualizar datos** para reconsultar o reintentar una falla. El nombre del operador se introduce una vez por sesión para auditoría; no es autenticación individual.
- Carga un EmployeeTipTotals por sucursal. El archivo correcto se valida y se guarda automáticamente en la sesión. Si la sucursal no se reconoce, confirma su origen explícitamente. Dos archivos iguales, fechas equivocadas o datos inválidos no permiten calcular una corrida completa. Cambiar de periodo, salir o cambiar de conexión descarta los archivos; reemplazar un archivo invalida la corrida.
- Con ambos reportes válidos se calcula automáticamente la vista previa, una pestaña por LLC, con las columnas y valores exactos de Smart Import. La vista previa muestra incluso los resultados parciales y periodos históricos, sin autorizarlos para importar.
- Debajo se muestra el total incluido y los pendientes reales de asignación. Selecciona un caso y guarda su vínculo o puesto; la vista previa se recalcula con la nueva revisión. Se conservan los vínculos por persona/empresa y los puestos individuales en Neon. Una advertencia salarial no exige guardar una confirmación por turno. Si existen diferencias relevantes, el responsable sigue siendo quien confirma tarifas aplicables antes de pagar.
- Un perfil inactivo, incompleto o sin puesto válido se corrige en Gusto cuando corresponda. No se inventa un destino ni se cambia un empleado de empresa; las obligaciones siguen pendientes. Las propinas ambiguas se confirman contra el reporte original y quedan asociadas a esa fila exacta. Las cuentas de sistema necesitan corrección de reparto, no una selección arbitraria. Un turno abierto debe corregirse en Toast. Si aparece un bloqueo de integridad que no se explica por un pendiente, escalar a Desarrollo.
- Con cero partidas pendientes y demás controles válidos, confirma que revisaste la nómina, que está pendiente de pago y que se importará una sola vez. **Confirmar nómina** reconsulta ambas fuentes y compara la corrida con lo revisado. Descarga el ZIP con dos CSV completos y notas. No se permite Smart Import parcial, periodos procesados, ni aprobaciones vencidas. La aprobación de la descarga dura cinco minutos y es local a la sesión; no ejecuta pagos.

## Conexiones y lectura de datos

En el menú lateral se muestran Toast y Gusto por separado. **Comprobar conexiones** consulta directamente la lista de sucursales de Toast y el calendario de Gusto de ambas LLC. El estado verde requiere una comprobación exitosa para las dos sucursales y una lectura reciente (15 minutos); errores o cobertura parcial muestran consulta pendiente, no verde. Se muestra la hora de la última comprobación exitosa común (la más antigua de las dos), en hora del Pacífico (PT).

Una comprobación de conexión no equivale a refrescar la nómina. **Actualizar datos** reconsulta empleados, puestos y turnos del periodo y calendario. La pantalla muestra las últimas lecturas de datos del periodo. La vista previa también muestra el momento de lectura de Toast reportado por el motor y los tiempos de auditoría de Gusto; si una fuente no tiene evidencia válida, se indica lectura no verificada. Los archivos de propinas siguen siendo cargas manuales. No hay monitoreo/push continuo: los indicadores se recalculan al interactuar y las consultas son bajo demanda. No se declara un estado verde por la mera existencia de Secrets, un archivo local o un catálogo previamente guardado.

## Desarrollo

El operador ve cuatro entradas: Preparar nómina, Empleados, Historial y Desarrollo. **Desarrollo** tiene un control de acceso independiente, validado en el servidor antes de ejecutar los controles técnicos. Requiere la contraseña exclusiva configurada en Secrets. La autorización se limita a esa sesión; se bloquea al salir de Desarrollo, cerrar sesión, cambiar la contraseña o tras 30 minutos al interactuar nuevamente. No es una cuenta individual ni reemplaza controles de acceso de Streamlit Cloud. Mantener la app privada y usar contraseñas fuertes.

- **Configuración:** descarga del diagnóstico JSON anonimizado, fechas de conexión por sistema/empresa y detalle de lecturas.
- **Incidencias / Directorio:** evidencia técnica, correspondencias avanzadas, revisión en lote, tarifas, seguimiento y auditoría de mapeos.
- **Revisar y exportar:** análisis detallado, trazas de Tips Manager, historial de decisiones, conciliación contra procesado, descargas de revisión NO IMPORTAR. No relaja el gate de CSV definitivo.
- **Historial:** paginación, detalle de nómina procesada y JSON técnico. El menú Historial de operación muestra únicamente el calendario consultado, no un historial durable de aprobaciones.

No se supervisan cambios posteriores a la importación ni se ejecuta payroll en Gusto. Las conexiones siguen en solo lectura y las únicas escrituras de la aplicación son las sesiones OAuth renovadas y las decisiones autorizadas de mapeo/seguimiento en Neon ya existentes.

## Comprobación de entrega

- Ejecutar `python -m unittest discover -q` (pytest no viene en `requirements.txt`). En Windows fallan siempre dos pruebas que dependen de Linux (`test_session_paths_isolated` y `test_rotation_and_permissions`). Las pruebas incluyen protección de Desarrollo, expiración, estados de conexión parcial/antigua, separación de ping y lectura de datos, cola de casos accionables, vista previa aun bloqueada y política de CSV completo.
- En Streamlit: entrar como operador, comprobar que no puede abrir Desarrollo con la contraseña de la app, verificar los dos indicadores con las conexiones reales, analizar periodo y cargar ambos CSV. Corregir una incidencia autorizada y confirmar que la vista cambia automáticamente. Abrir Desarrollo con la contraseña exclusiva, descargar JSON, salir y verificar que vuelve a pedir acceso. Probar un periodo histórico y uno realmente pendiente; nunca volver a importar el procesado.
- La entrega se probó offline con datos sintéticos y simulaciones de interfaz. No se probaron en este entorno el renderizado real de Streamlit ni la API de producción de Toast/Gusto ni la importación. La aceptación en la instalación privada sigue pendiente.

### Hotfix de consulta
Actualizar datos registra el resultado de cada intento antes de recargar la pantalla. Si la consulta falla, se conserva el mensaje y la etapa por sucursal; no se vuelve a intentar automáticamente el mismo periodo. Si el error persiste, descargar el diagnóstico técnico desde Desarrollo → Configuración. Contiene la última consulta, etapas y motivos de verificación, sin credenciales.

### Revisión del 15 de diciembre
- **Tercera sucursal en Toast.** Toast reporta "Tacos El Franc - Fresno", sin empresa de Gusto. Ya no detiene Actualizar datos: aparece en la barra lateral. Si tiene turnos en el periodo (o no se pueden leer), la descarga se bloquea hasta darla de alta en `GUSTO_COMPANIES` (`toast_payroll.py`) con su empresa y plantilla, y su mínimo en `salario_minimo.py`.
- **Vista previa sin descarga.** La tabla de Smart Import es estática. El único archivo que se importa sale de **Confirmar nómina**.
- **Cálculo automático una sola vez.** Si falla, no se repite en cada clic. **Calcular vista previa** o **Actualizar datos** lo vuelven a intentar, y también se recalcula solo después de cambiar o volver a subir un reporte, guardar un vínculo o una propina.
- **Propinas ambiguas en Preparar nómina** con la evidencia de todos los candidatos, motivo obligatorio y opción de retirar. Las filas ya confirmadas se listan en "Propinas confirmadas a mano en este periodo". Si la descarga está bloqueada, se muestran los motivos.
- **Propinas en cheque.** Antes de Confirmar nómina se ven, por empresa, las propinas en cheque (`paycheck_tips`), en efectivo (`cash_tips`) y los cargos de servicio, y hay una casilla obligatoria: las propinas en cheque no se entregaron ya en efectivo. En Plaza Bonita se capturaban como Cash Tips: confirma con nómina cómo se entregan antes de importar.
- **Avisos de propinas.** Antes de Confirmar nómina se ven las propinas que se pusieron solas en el único puesto de la persona con algo raro (ajuste negativo, sin horas o puesto que Toast no tiene), quien trabajó y no recibió nada del pool y el efectivo en un puesto que no lo recibe. No bloquean: se revisan en Tips Manager.
- **Tarifas.** Bloquean los turnos en un puesto de Gusto que no es por hora o cuya compensación no se puede verificar (salvo asalariados), aunque Toast traiga la tarifa en 0. Las diferencias de tarifa siguen siendo avisos. Nuevo aviso de salario mínimo (no bloquea): `salario_minimo.py` trae 2025 a 2027 y hay que agregar cada año nuevo.
- **Desarrollo.** 5 fallos de la contraseña de Desarrollo en 5 minutos cierran esa sesión 5 minutos (recargar la página abre otra). 15 fallos en 15 minutos, sumando todas las sesiones, cierran Desarrollo 15 minutos para todos, también para quien sí la sabe; quien ya estaba dentro sigue dentro. Si pasa sin que nadie del equipo se haya equivocado, alguien está probando contraseñas: reinicia la app en Streamlit (eso lo libera) y cambia `DEVELOPMENT_PASSWORD`. La defensa de fondo es una contraseña de Desarrollo larga. No puede ser la de la app con otras mayúsculas o espacios.
- **Secrets.** Si faltan los de Toast o Gusto, la app lo dice al entrar.
