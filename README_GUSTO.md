> **Guía vigente: [README_OPERACION.md](README_OPERACION.md).** Esta versión usa `app.py`, una pantalla Preparar nómina y Desarrollo con contraseña separada. Las secciones históricas siguientes documentan versiones anteriores; no seguir sus pasos de navegación o políticas supersedidas.

> **Entrada única vigente:** `app.py` (RC3 identidad y puestos). Las instrucciones antiguas quedan subordinadas al modo CSV completo.

# Gusto CLI en Streamlit — OAuth persistente con PostgreSQL

## Alcance y condiciones

Actualización del piloto. Streamlit sigue siendo la interfaz y el motor; PostgreSQL externo guarda únicamente los archivos OAuth cifrados. No se requiere EasyPanel, FastAPI ni Docker. Producción sólo lectura; sandbox conserva piloto de tips voluntarios (no certificado). Se conserva el flujo CSV, los mapeos y reportes manuales de Toast Tips Manager. El calendario de Gusto ofrece los periodos cerrados comunes como selección en el paso 1; se conserva respaldo local. Los catálogos y tarifas se concilian con datos en vivo. No se actualizan mapas ni salarios automáticamente, ni en Gusto ni en Toast. El listado usa el filtro activo que se comprobó en WSL; empleados dados de baja o en onboarding requieren revisión separada. Tarifas actuales no equivalen a tarifas históricas. No usar el borrador sandbox como fuente de pago.

## 1. Crear PostgreSQL externo

Puede usarse PostgreSQL administrado (por ejemplo Neon, o el proveedor corporativo), en una base privada dedicada. El servidor debe aceptar conexiones desde Streamlit Cloud y desde Ubuntu por TLS con certificado verificable. Preferir conexión directa; no exponer la base a clientes anónimos. No guardar la contraseña en GitHub ni en código. Configurar backups y acceso restringido. Copiar la URL PostgreSQL del proveedor, con contraseña correctamente codificada; el programa fuerza `sslmode=verify-full` con el CA del sistema Linux y tiempos límite. Si el proveedor usa una CA privada, adaptar configuración de CA antes de usar; no desactivar verificación TLS.

Ejecutar `gusto_vault_schema.sql` una vez en el editor SQL del proveedor. Opcionalmente crear roles independientes para importación y runtime con los permisos señalados en el SQL. El runtime sólo necesita SELECT y UPDATE; la importación usa INSERT además. No habilitar API pública de lectura de la tabla. Se puede usar `--init` en el importador sólo con un usuario autorizado a crear tablas.

## 2. Preparar el repositorio y WSL

El ZIP completo conserva todos los archivos de la versión desplegada, incluidos mapas y plantillas CSV privados. Una actualización sobre un repo existente debe preservar los cambios locales y los mapas más recientes. Extraerlo sobre la raíz del repositorio original/piloto **privado**, conservando los CSV locales existentes y los demás archivos. Hacer backup y revisar el diff antes del commit. `app.py` y `toast_payroll.py` incluyen los cambios del piloto; si tu rama tiene cambios posteriores, integrarlos en lugar de sobrescribirlos. No publicar CSV reales, secrets ni archivos credentials.toml. En Community Cloud usar `app.py` como entry point. Mantener acceso privado de viewers y APP_PASSWORD fuerte; el password compartido no sustituye autenticación individual. No usar app pública para nómina.

En Ubuntu, desde la raíz del repositorio actualizado (no desde /mnt/c/WINDOWS/system32):

```sh
cd ~/ruta-de-tu-repositorio
python3 -m venv .venv-gusto
source .venv-gusto/bin/activate
python -m pip install 'psycopg[binary]>=3.2,<4' 'cryptography>=44,<48'
gusto --version
```

Si falta venv: `sudo apt update && sudo apt install python3-venv`. Gusto debe ser v0.5.0. Generar UNA clave Fernet, guardar en gestor de contraseñas (misma para WSL y Streamlit):

```sh
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

No copiar esta clave en chats, capturas, GitHub, comandos con argumentos secretos ni en PostgreSQL. Si se pierde, reautorizar las sesiones. Respaldarla por separado de la DB.

## 3. Transferir las dos sesiones existentes

Con la app detenida o todavía sin configurar Gusto, y sin ningún otro proceso usando esos perfiles de WSL:

```sh
chmod 600 ~/.config/gusto-bonita/gusto/credentials.toml
chmod 600 ~/.config/gusto-gaslamp/gusto/credentials.toml
python import_gusto_sessions.py --company bonita
python import_gusto_sessions.py --company gaslamp
```

El programa pide URL de PostgreSQL (rol importador) y clave Fernet con entrada oculta, verifica la empresa y ambiente con `auth whoami`, importa la versión más reciente del archivo si la CLI lo renovó, y no imprime los tokens. Resultado esperado: `Sesión de bonita (production) guardada cifrada.` y equivalente para gaslamp. Si no ejecutaste SQL, agrega `--init` a la primera importación (usuario con DDL). No ejecutar `cat credentials.toml`, no subir los archivos por navegador. Después de importar, **no uses de nuevo** `gusto-bonita`, `gusto-gaslamp`, ni la sesión predeterminada de Bonita de WSL: son copias del mismo refresh token. No ejecutes `auth logout` sobre esas copias, porque podría revocar la sesión utilizada por Streamlit. Trátalas como credenciales obsoletas; conserva o elimina localmente según política, sin volver a utilizarlas. No las copies a backups sin cifrado.

## 4. Streamlit Secrets

En Streamlit Community Cloud > app > Settings > Secrets, conserva los secretos de Toast y APP_PASSWORD existentes. Añade los siguientes valores reales, sin comitearlos. No usar tokens estáticos del piloto; ya no se leen en la UI.

```toml
GUSTO_ENVIRONMENT = "production"
GUSTO_COMPANY_UUID_BONITA = "525d1510-05be-432c-b5a2-1fc2a1ac2de8"
GUSTO_COMPANY_UUID_GASLAMP = "5ec45e98-8184-4c07-81f0-7af91d9e19db"
GUSTO_DATABASE_URL = "postgresql://usuario:password@host:5432/database"
GUSTO_VAULT_KEY = "misma-clave-fernet-generada-en-WSL"
GUSTO_CLI_SHA256 = "2add1d704900a10beea0178480a1e3bd177e270ea4590ac6425e6eab100503bc"
```

El checksum es del binario Linux x64 v0.5.0 publicado en el release oficial. El instalador de la app descarga el ejecutable fijo y verifica SHA-256; no ejecuta instaladores remotos. En Linux local puedes configurar alternativamente `GUSTO_CLI_PATH` (ruta absoluta a ejecutable de confianza v0.5.0). Elimina los access tokens estáticos anteriores de los Secrets, si los configuraste. Nunca reiniciar una app durante una consulta salvo emergencia. No cambiar a sandbox con UUID/token de producción; sandbox requiere empresas, autorizaciones y filas independientes, `--environment sandbox --company-uuid ... --profile ...` en el importador.

## 5. Prueba de aceptación en Streamlit (sin escrituras)

1. Subir código y requirements.txt a rama de prueba privada, desplegar en app privada. Abrir `Gusto — conexión y calendario oficial`, pulsar `Consultar ambas empresas en Gusto`. Deben salir conexiones OK, conteos de activos y puestos (en las pruebas reales del 14 dic: Bonita 51/57, Gaslamp 26/26; pueden variar). Calendario oficial con inicio, fin, fecha de cheque cuando coincide la nómina y estado procesado/pendiente.
2. Reiniciar Streamlit **después de que termine la consulta**, consultar de nuevo. Verificar que no pide autenticación local. Comprobar también después de la expiración normal del access token, sin usar CLI local; es la prueba pendiente de renovación real. En SQL sólo inspeccionar `environment, company_uuid, lease IS NULL AS disponible, updated_at` (no ciphertext).
3. Procesar un periodo cerrado como siempre; abrir `Gusto CLI — sincronización y borrador (OAuth externo)`. Comparar nombres/códigos/puestos, tarifas y discrepancias; la UI no remapea por nombre. Para periodos ya procesados no habrá borrador pendiente, aunque la comparación de empleados sigue siendo posible. No modificar nómina real.
4. Confirmar CSV y flujo Toast intactos, validar que usuarios no autorizados no pueden acceder. No habilitar escrituras de producción hasta probar Sandbox, datos históricos, permisos, reglas y conciliación de todos los conceptos. `payroll show` puede no devolver compensaciones antes de `calculate`; probar respuesta directa de `prepare` en sandbox. No asumir que horas/tips se escribieron por tener scopes.

## 6. Arquitectura y recuperación

Cada fila se identifica por `(environment,company_uuid)`. Fernet cifra y autentica el archivo completo y lo vincula a empresa/ambiente. La clave se guarda fuera de DB en Secrets; no se almacenan tokens en texto plano. El runtime adquiere un lease durable atómicamente, restaura `credentials.toml` en un directorio temporal privado, ejecuta la CLI con XDG_CONFIG_HOME aislado y sin --token-stdin, guarda la última versión cifrada antes de entregar resultados y elimina los temporales. El lease impide uso simultáneo de un mismo refresh token; empresas diferentes se procesan independientemente. No hay job de refresh permanente: la CLI renueva al hacer consultas cuando corresponde. Los JSON se capturan en archivos temporales para evitar truncamiento de pipes; se minimizan los campos de empleados antes de devolverlos. El almacenamiento de respuestas y resultados del motor original se mantiene como estaba; revisar su retención por separado.

Una interrupción durante renovación no puede ser transaccional con Gusto y PostgreSQL al mismo tiempo. Si ocurre timeout, caída de proceso o fallo al guardar, el lease queda bloqueado sin expiración automática. No resetear lease a mano ni reutilizar un token antiguo. Detener todas las instancias que usen esa fila, autorizar un perfil local nuevo con la empresa correcta, comprobar `auth whoami`, y ejecutar el importador con `--replace --profile /ruta/al/nuevo/perfil`, confirmar RECUPERAR. Reiniciar y consultar. Si la CLI no renueva con el archivo migrado (por política de Gusto o registro OAuth), reautorizar o contactar a Gusto; no usar un access token estático como solución permanente. No registrar stderr ni cuerpos de error de Gusto. La app no implementa recuperación automática ni rotación de la clave de cifrado.

## 7. Pruebas locales

```sh
python -m unittest -v test_gusto_reconcile test_gusto_integration test_gusto_vault
python test_payroll.py
```

55 pruebas de integración, almacenamiento y conciliación (23 nuevas), incluidas respuestas simuladas y captura real de stdout grande, y 291 reportadas por la suite original (12 skips), sin errores en la ejecución local de esta entrega. No se usó una instancia PostgreSQL real, binario Gusto real ni Streamlit Cloud en el entorno de desarrollo. Las pruebas de vault utilizan un adaptador SQL en memoria; no sustituyen la prueba real de conexión, concurrencia y persistencia. No contiene credenciales reales. No se efectuaron escrituras en Gusto.

Referencias: https://github.com/Gusto/gusto-cli/blob/v0.5.0/README.md ; https://github.com/Gusto/gusto-cli/releases/tag/v0.5.0 ; https://docs.streamlit.io/develop/concepts/connections/connecting-to-data ; https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management

## 8. Actualización: conciliación operativa (v3)

**Si ya funciona la conexión con Neon, no vuelvas a importar sesiones ni cambies Secrets.** La actualización usa la misma tabla, clave, UUID y credenciales existentes. No se necesita ninguna migración SQL.

1. Actualiza el repo privado desde GitHub Desktop. Conserva tus mapas/plantillas si los has editado desde la última entrega. Los archivos de código cambiados son `app.py`, `gusto_client.py`, `gusto_export.py`, `gusto_streamlit.py`; nuevos `gusto_reconcile.py` y `test_gusto_reconcile.py`; documentación `README_GUSTO.md`.
2. Consulta ambas empresas en `Gusto — conexión y calendario oficial`. El selector de periodo ofrece las ventanas cerradas comunes de 14 días (sábado–viernes), con fecha de cheque coincidente e identificación de nómina no ambigua. La instantánea dura 30 minutos. Si deja de estar disponible mientras se usa Gusto, hay que actualizar o elegir expresamente el calendario local. El periodo local es respaldo y sigue disponible. Una nómina procesada puede seleccionarse para auditoría histórica, no para volver a pagarla.
3. Abre `Conciliación de catálogo — empleados y puestos Toast / Gusto` y pulsa `Comparar catálogos actuales de Toast y Gusto`. Muestra registros Toast con mapa confirmado, nombres discordantes, códigos ausentes o ambiguos, puestos sin mapeo, activos de Gusto sin correspondencia y puestos sin fila de plantilla validada. Incluye puestos secundarios y marca cambios de primario o duplicados. Los resultados se invalidan al cambiar los mapas/plantillas. No diagnostica una baja sólo porque el empleado no figura en el listado activo. No fusiona personas de distintas LLCs.
4. Procesa los reportes de tips de un periodo cerrado como siempre. Al generar se guarda en memoria una instantánea mínima de los turnos ya auditados, incluyendo fecha, código confirmado, nombre, puesto y tarifa horaria; no se releen los turnos para comparar. Se consulta Gusto en vivo para las empresas procesadas. El panel `Conciliación salarial de esta corrida (Toast vs Gusto)` aparece antes de las descargas; muestra diferencias USD/h, turnos no verificables y discrepancias de plantilla. Puedes refrescar la consulta de Gusto sin volver a extraer Toast. La tarifa de Gusto sólo se compara cuando la compensación actual está identificada por UUID, unidad Hour, tarifa coherente y vigencia anterior o igual a la fecha del turno; no reconstruye el historial de compensaciones ni demuestra retroactividad. Los turnos abiertos, puestos sin confirmar, identidades dudosas, filas duplicadas y tarifas ausentes quedan pendientes.
5. Revisa las discrepancias y corrige mapas/plantillas mediante el proceso de confirmación ya existente, antes de pagar. El cálculo original de horas, overtime, primas y tips no cambia; las discrepancias no bloquean por sí solas la descarga del CSV de respaldo. No se sustituyen tarifas de Toast usadas por el motor. La conciliación no implica autorización de pago ni modifica Gusto. Producción sigue sólo lectura.

**Aceptación:** verifica los conteos reales, prueba el calendario y el catálogo, genera una corrida cerrada con los mismos archivos de antes y comprueba que la conciliación se muestre antes de descargar. Un salario distinto debe quedar marcado y una tarifa histórica no verificable debe quedar pendiente. No comparar los CSV de distinta lectura de Toast como si fueran una regresión del motor. Confirma que ambas sesiones sigan operativas después de un reinicio y de la expiración normal. La UI no se ejecutó en Community Cloud en el entorno de pruebas. Las pruebas nuevas son sintéticas; no se utilizaron datos reales para ellas.

## 9. Actualización V4 — administrador persistente de mapeos

**No hay que reautorizar Gusto, importar tokens ni cambiar Secrets.** Se conserva el mismo PostgreSQL directo con TLS verificado, la tabla OAuth y la clave Fernet existente. El ZIP es el proyecto completo, basado en V3. Antes de copiarlo al repositorio privado, conserva cualquier cambio local reciente, especialmente los mapas y plantillas de nómina; revisa el diff y no copies secretos ni archivos de credenciales.

### Migración única en Neon

Abre el SQL Editor de la misma base de datos utilizada por Streamlit y ejecuta íntegramente `gusto_mapping_schema.sql`. Crea dos tablas de manera idempotente, sin cambiar `public.gusto_oauth_sessions`:

- `public.payroll_mapping_state`: estado cifrado por ambiente, empresa Gusto y sucursal Toast, con revisión monotónica.
- `public.payroll_mapping_audit`: eventos cifrados de las modificaciones, con revisión, fecha, decisión, motivo, estado previo y operador declarado. El nombre del operador no constituye identidad autenticada individual: se mantiene el candado existente de la aplicación. El historial es de sólo anexado desde la aplicación; el administrador de DB puede modificarlo. No se guarda correo ni teléfono en las nuevas tablas.

No borres la tabla OAuth, no rotes la clave Fernet y no vuelvas a utilizar los perfiles locales de CLI. El rol configurado debe poder SELECT, INSERT y UPDATE sobre la tabla de estado, y SELECT e INSERT sobre la tabla de auditoría. No se habilitan escrituras en Gusto en producción. Si el esquema no existe o la DB falla, la aplicación informa el error; no vuelve al CSV automáticamente dentro del modo V4.

Verifica las tablas sin revelar contenido cifrado:

```sql
SELECT to_regclass('public.payroll_mapping_state') IS NOT NULL AS estado,
       to_regclass('public.payroll_mapping_audit') IS NOT NULL AS historial;
```

### Uso

1. Despliega el ZIP completo con GitHub Desktop (Fetch/Pull, Repository > Show in Explorer, copia el contenido del directorio del ZIP, revisa los cambios, Commit, Push). Mantén `.git` y archivos ajenos a esta entrega. No cambies Secrets.
2. Consulta Gusto como en V3. Abre **V4 — Administrador de mapeos persistentes**, selecciona la empresa y pulsa **Actualizar catálogo y mapeos**. Revisa activos sin vínculo, incidencias, puestos y la plantilla dinámica. Los mapeos se aíslan por empresa y sucursal. Las sugerencias consideran código confirmado/propuesto, correo utilizable, código externo, nombre legal, preferido y coincidencia parcial normalizada. La puntuación ordena candidatos, no es probabilidad ni autoriza un mapeo.
3. En Empleados, elige un registro Toast y un empleado de Gusto de forma explícita, indica operador y motivo, marca la revisión y guarda. Puedes dejar pendiente o excluir una cuenta no personal. En Puestos, elige el job Toast y el título de destino; las coincidencias exactas se priorizan, no se aceptan solas. No se crean puestos o empleados en Gusto. Cada guardado incrementa la revisión y se registra en el historial cifrado. Si dos operadores editan simultáneamente, el segundo debe actualizar y volver a revisar. Refresca el catálogo tras guardar. La vista caduca a los 15 minutos. Si hay una corrida del mismo periodo en esta sesión, puedes filtrar los empleados con horas de esa última corrida (no son horas en vivo y el filtro no prueba que alguien no tenga tips).
4. Los mapas originales siguen sirviendo de arranque: un vínculo anterior sólo se usa si no estaba pendiente y el código, la identidad de plantilla anterior y el catálogo actual son coherentes. No se escriben los CSV originales ni se insertan automáticamente todas sus filas en Neon. Las nuevas decisiones tienen prioridad. La plantilla se construye desde los empleados activos de Gusto, con código y título exactos y primario/ secundario. Un catálogo ambiguo o incompleto no genera filas de pago; queda como incidencia. El motor sigue necesitando el mapa base para las confirmaciones `person_key` / `persona_confirmada` y reglas entre LLCs. No se infiere joint employment por correo ni nombre; un cambio que afecte un vínculo previo entre LLCs requiere revisión del mapa base. Las bajas con horas o tips pendientes requieren manejo separado, no se reconstruye el catálogo histórico. No se sustituyen salarios de Toast por tarifas actuales de Gusto.
5. Selecciona **PostgreSQL + catálogo activo de Gusto (V4)** en Fuente de mapeos para generar nómina. Se mantiene **CSV locales (respaldo anterior)** como opción predeterminada deliberadamente hasta validar V4. La corrida V4 toma una nueva instantánea del catálogo y revisiones, usa los mapas efectivos y genera la plantilla actual por empresa. No asigna por descarte el único puesto que tenga un empleado si el puesto de Toast falta o es ambiguo. Conserva las columnas especiales, distribución de horas, reglas de overtime, primas y tips del motor. En Bonita se conserva el tratamiento manual de tips. La nómina no se envía a Gusto; exportación CSV. Revisa los retenidos y las diferencias antes de pagar. No se descarta una exclusión con horas trabajadas: la UI bloquea descarga en ese caso. Si la revisión cambia después de generar, la corrida deja de ser válida y debes generar de nuevo. No reemplaza el juicio del operador sobre los importes retenidos o las reglas salariales.
6. Valida una corrida cerrada de cada empresa con los mismos reportes de tips, revisa identidad, tarifas, horas, compensaciones, primas, cuentas pendientes y cuadre. Descarga la plantilla dinámica para comparar el formato con una exportación oficial de Gusto; aún no se ha verificado una importación real de ese archivo. Comprueba que los cambios persistan al recargar y reiniciar Streamlit después de terminar las consultas, y que el historial muestre la decisión. Si existe una emergencia operativa, elige explícitamente el modo CSV anterior y revisa qué decisiones persistentes quedan fuera.

### Pruebas y limitaciones

```sh
python -m unittest -v test_gusto_mapping test_gusto_reconcile test_gusto_integration test_gusto_vault
python test_payroll.py
```

Pruebas nuevas V4 sintéticas: sugerencias no vinculantes, vinculación por UUID, exclusiones y pendientes, duplicados, empresa equivocada, primario y secundario, plantillas sin mapeo, revisión transaccional simulada, cifrado, aislamiento de estado, alteración del ciphertext y ejecución del motor real contra Toast falso. El entorno de desarrollo no tiene PostgreSQL/psycopg ni Streamlit instalados; el adaptador SQL de prueba simula transacciones, no sustituye la ejecución real contra Neon. La UI V4, la concurrencia real de PostgreSQL, importación real en Gusto y la renovación de OAuth en producción siguen pendientes de aceptación. Los 12 skips de la suite original se conservan; no se hicieron escrituras reales en Gusto, Neon o GitHub. Los archivos de configuración originales pueden contener PII: conserva repositorio y app privados, restringe accesos y no compartas reportes con datos de empleados. Antes de habilitar envíos de nómina, validar en Sandbox todos los conceptos y tarifas históricas.

## 10. V5 — bandeja operativa y diagnóstico técnico JSON

**No requiere tablas nuevas, migración, reimportación de OAuth ni cambios en Secrets si V4 ya está instalada.** Si aún no creaste las tablas V4, ejecuta `gusto_mapping_schema.sql` primero. El modo Gusto + mapeos guardados es ahora el predeterminado cuando Gusto está configurado; el respaldo CSV queda disponible explícitamente y no utiliza los cambios de Neon. No se modifican salarios, horas ni pagos en Gusto. El cálculo y las reglas de nómina existentes permanecen.

1. Selecciona el periodo cerrado; puedes consultar el calendario oficial como antes.
2. En **Revisar empleados y puestos**, pulsa **Actualizar catálogos** una vez para consultar ambas empresas. Selecciona sucursal. Los vínculos previamente confirmados y revalidados por código, plantilla y registro Toast se utilizan automáticamente. Los nuevos candidatos se ordenan por evidencia; una sugerencia fuerte y única puede estar preseleccionada, pero no se usa para pagar hasta que el operador confirme. Los nombres discordantes no reasignan empleados automáticamente.
3. La pestaña Empleados muestra pendientes por defecto; selecciona un registro Toast, revisa el candidato Gusto (o busca manualmente cualquier empleado activo), indica el nombre del operador una vez y pulsa **Confirmar vínculo Toast → Gusto**. Se guarda el UUID, con revisión transaccional e historial, y el registro sale de la bandeja. No hace falta consultar de nuevo después de cada guardado. Un destino duplicado, no activo, sin puesto válido o con identidad compartida entre LLCs que exige revisión del mapa base no se asigna por descarte. Activa Mostrar también los empleados ligados o excluidos para corregir vínculos, incluso antiguos/archivados. Para excluir una cuenta no personal se exige motivo y una corrida del periodo sin horas para ese registro; no autoriza dejar de pagar obligaciones pendientes.
4. En Puestos selecciona un título Toast y su equivalente Gusto. Si un empleado no tiene ese puesto, sus horas siguen retenidas. Los puestos y empleados con horas de la última corrida del periodo se priorizan. Los datos del catálogo expiran en 15 min; actualiza si cambian o si otro operador guardó una revisión.
5. Sube tips y genera. La app vuelve a leer catálogos para procesar y refresca la bandeja con horas reales de la corrida. Si ligas un empleado o puesto después de generar, el resultado anterior se invalida: **vuelve a generar** antes de descargar. Para revisar nombres de activos sin vínculo, plantilla dinámica e historial utiliza Avanzado. No se cambian las confirmaciones joint-employer en el mapa base; no se reconstruyen compensaciones históricas ni se incorporan automáticamente empleados inactivos de Gusto.
6. En **Soporte técnico · descargar JSON** (debajo del paso de mapeos) descarga `diagnostico_v5_<inicio>_<fin>.json`. Funciona también antes de generar, y registra fallos de consulta/generación con categoría, tipo y marcos de código permitidos, no la excepción cruda. El archivo reúne catálogos consultados y su hora/revisión, vínculos existentes y pendientes, candidatos/evidencia, puestos y tarifas, periodos, turnos, importes del CSV, diferencias salariales, casos retenidos y totales. Si el resultado es anterior al periodo/configuración actual, `stale_run` y `run.period` lo distinguen; si no hay resultado, no hay sección `run`. Un error o auditoría ausente no se reporta como OK. Identificadores Toast, Gusto, códigos y puestos están seudonimizados mediante una clave aleatoria por sesión, no incluida; `Ref. técnica` en la bandeja permite cruzar el mismo empleado dentro de la sesión. No exporta nombres de empleados, emails, teléfono, SSN, datos bancarios, credenciales OAuth, URL DB, clave Fernet, notas libres ni respuestas API crudas. Las etiquetas de puesto, fechas e importes siguen siendo datos confidenciales; comparte solo con soporte autorizado, no subas el JSON a GitHub.

Pruebas locales: `python -m unittest test_gusto_debug test_gusto_mapping test_gusto_reconcile test_gusto_integration test_gusto_vault`; `python test_payroll.py`. Las pruebas son sintéticas y no acceden a Gusto/Neon reales; no se dispone de Streamlit en el entorno local de desarrollo para ejecutar la interfaz. Validar en el despliegue la navegación, el guardado y la persistencia de una decisión, la generación y el JSON. Producción continúa en solo lectura respecto a Gusto; no se autoriza envío de nómina.

## V6 — revisión previa del periodo y vínculos desde Gusto

No requiere nuevas tablas ni cambios de Secrets respecto a V4/V5. Mantener la
aplicación y el repositorio privados. Los CSV originales son respaldo; conservar
modificaciones locales posteriores a V5 si existen.

1. Seleccionar el periodo (calendario oficial cuando se ha consultado Gusto).
2. Pulsar **Analizar periodo**: consulta ambos catálogos y los turnos por
   businessDate, sin generar archivos ni modificar Gusto. Deduplica y excluye
   turnos borrados según las mismas funciones del motor. La lectura se conserva
   30 minutos; los catálogos 15. Un cambio de periodo exige una lectura nueva.
3. **Vincular desde Gusto**: revisar coincidencias recomendadas, marcar sólo
   las verificadas y guardar juntas (transacción y revisión optimista por
   empresa). Las sugerencias requieren evidencia de nombre e identificador,
   no hay guardado automático. Usar el buscador manual si no hay candidato;
   para corregir vínculos existentes ir a Turnos / corregir vínculos y mostrar
   los ligados. Una decisión que afecta una relación entre LLCs conserva los
   controles de identidad previos. Los turnos con empleado o puesto ausente
   quedan como incidencias, incluso si tienen cero horas o están abiertos.
4. Resolver puestos usados en el periodo y revisar turnos con incidencias.
   La vista Gusto incluye los activos sin turno para mantenimiento del catálogo;
   no equivale a obligaciones de pago. No excluir cuentas sin revisar también
   los tips y pagos pendientes. Los empleados archivados con actividad se ven.
5. Cargar los reportes de tips como antes y generar. El motor lee nuevamente
   Toast (incluida su ventana previa de siete días) y Gusto para evitar pagar con
   datos desactualizados. El análisis previo no es una autorización de pago;
   sigue vigente la conciliación y revisión de retenidos del motor original.
6. Descargar JSON en Soporte técnico. `toast-gusto-debug/2` incluye `stage`,
   `preflight` por empresa, fechas, indicadores de vigencia, horas por GUID
   seudonimizado, turnos, causas de incidencias y recomendaciones desde Gusto.
   `run` aparece sólo si se generó una nómina. Los datos de tips en preflight
   proceden de los turnos y NO son el reparto final de Tips Manager. El archivo
   contiene cantidades salariales confidenciales; no incluye claves, correos,
   nombres ni respuestas originales. No contiene decisiones automáticas.

No se escriben horas o tips en Gusto producción. El almacenamiento de vínculos
usa las mismas tablas V4. Pruebas locales: `python -m unittest test_gusto_preflight
 test_gusto_debug test_gusto_mapping test_gusto_reconcile test_gusto_integration
 test_gusto_vault test_payroll` (una sola línea). Pruebas sintéticas, no sustituyen
la validación de interfaz y conexión real. Los datos de Gusto con puesto sin
título, UUID ambiguo, etc. se muestran con motivo específico; no se inventan
puestos. La lectura previa agrega consultas Toast; no sustituye la lectura
fresca durante generación.

## V7 — auditoría preventiva y puestos individuales

En modo Gusto + mapeos guardados, selecciona el periodo y pulsa Analizar periodo.
La pestaña Puestos y salarios muestra automáticamente las diferencias de tarifa
por empleado, puesto y horas afectadas. Se verifica la compensación vigente y
su fecha efectiva; cuando falta historial, no se supone una tarifa histórica.
No se cambia ningún salario en Toast o Gusto.

Las equivalencias individuales se guardan cifradas en la misma tabla de mapeos
V4, dentro de `individual_jobs`, con GUID Toast de persona y puesto, UUID Gusto
de empleado y puesto, motivo y revisión. Una equivalencia retirada o inválida
no vuelve al mapa general silenciosamente. Se aplica en el motor de horas y
resolución de tips por puesto cuando el nombre del puesto Toast es inequívoco.
No modifica el catálogo Gusto ni autoriza pagos. Verifica el resultado antes de
pagar. No requiere nueva migración SQL ni secretos.

Después de generar, se impide la descarga definitiva en la interfaz cuando
quedan horas, primas o propinas retenidas o sin asignar, o cuando en modo
Gusto falta auditoría salarial final, hay turnos abiertos o diferencias de tarifa
en turnos horarios positivos. El modo CSV local no ofrece la misma garantía de
comparación Gusto. El diagnóstico JSON (`toast-gusto-debug/3`) incluye la
comparación previa, equivalencias individuales y motivos del bloqueo final.
Los diagnósticos no son una aprobación de pago. La comparación salarial no
reconstruye el historial completo ni sustituye el análisis de deducciones,
impuestos, reglas laborales o propinas manuales. Las escrituras en producción
siguen deshabilitadas. Las pruebas son locales; validar en Streamlit con ambos
catálogos y reportes de Tips Manager antes de utilizar para pago real.

## V8 · Centro de control y UX/UI

Instalación: copiar el proyecto completo sobre el repositorio privado (incluyendo
`.streamlit/config.toml`, que contiene sólo el tema visual), revisar cambios y
hacer commit/push. No reemplazar `.streamlit/secrets.toml`, `.git` ni mapas
locales posteriores. No requiere migración de Neon ni autorización OAuth nueva.

- Seleccionar periodo, pulsar **Analizar ambas empresas**, filtrar el resumen
  por sucursal y elegir una incidencia. Las vistas de resolución están en el
  menú lateral; el botón de la incidencia preselecciona sucursal y, cuando es
  posible, empleado/puesto. Los nombres/puntos son evidencia, no probabilidades.
- Cada turno cuenta una sola vez en la barra de cobertura (identidad, puesto,
  salario, marcaje, asalariado/no comparado, sin verificar o sin incidencia).
  La bandeja puede mostrar más de una alerta por turno; sus horas no se suman.
- El impacto base compara tarifas aplicables: (Gusto - Toast) × horas. El neto
  puede compensar diferencias de signo contrario; el absoluto no. No incluye OT,
  impuestos, primas ni implica un importe adeudado confirmado.
- El catálogo completo se solicita con `gusto employee list --all --status all`
  (CLI v0.5.0). Se verifica empresa, paginación y conteos. Los registros no
  activos quedan separados del catálogo utilizable; sirven sólo como evidencia
  de búsqueda de identidad en ambas LLCs. No se crean destinos de pago históricos
  ni se modifican salarios/puestos en Gusto. La comparación de cambios de
  catálogo es entre consultas consecutivas de la misma sesión, no un historial
  persistente de altas/bajas ni una reconstrucción de vigencias pasadas.
- Después de cada confirmación se verifica la revisión y el contenido guardado
  en Neon. Si no se puede comprobar, se invalida la vista y se pide volver a
  analizar antes de repetir; el commit podría haberse aplicado.
- El diagnóstico `toast-gusto-debug/4` incluye agregados del centro de control,
  estado de recepción de tips, frescura del análisis y conteos históricos. No
  contiene los nombres ni contactos del catálogo histórico. Mantener privado.
- El modo administrado conserva la verificación final de V7 y los bloqueos de
  exportación. El resumen previo no certifica el pago, no valida el sueldo fijo
  de los asalariados y no sustituye el cierre de horas, propinas y primas.
  Las escrituras de producción permanecen deshabilitadas.

Pruebas locales: `python -m unittest discover -q` (427 casos reportados, 415
aprobados, 12 omitidos). En este entorno no se instaló Streamlit ni se conectó
Neon real; falta verificar el render y guardado en la instancia desplegada. Se
reprodujeron los agregados del JSON real V7 del 14–27 nov 2026 a partir de sus
incidencias y auditoría salarial ya calculadas (no nueva consulta a Gusto).

## V9 · Nómina en tres pasos (interfaz minimalista)

La pantalla de operación tiene un único selector de periodo y el botón **Analizar
periodo**, seguido de tres indicadores y tres pestañas: **Revisar incidencias**,
**Cargar propinas** y **Generar y exportar**. Se conserva el estado de los
uploaders al cambiar de pestaña, ya que las tres pestañas nativas se ejecutan
juntas. Los indicadores muestran ambas sucursales; la revisión tiene un solo
selector de sucursal. El estado de avance no es certificación de pago.

- En Empleados se muestra una correspondencia Toast/Gusto por vez; el selector
  de destino está en la tarjeta Gusto y la confirmación sigue siendo explícita.
  La revisión por lotes prioriza empleados con actividad. Los candidatos
  históricos y de otra LLC son información, no destinos autorizados.
- En Puestos se conserva la equivalencia individual; el mapeo general queda
  plegado. En Salarios se muestra un caso a la vez; para corregirlo se debe
  actualizar el sistema original y volver a analizar. Otros agrupa controles
  de marcaje y datos no comparables o ausentes del catálogo.
- Configuración, calendario oficial, tests, modo respaldo, JSON de soporte y
  herramientas CLI están en el menú lateral, cerrado al inicio. La fecha de
  pago del calendario local sigue identificada como respaldo. El JSON conserva
  el esquema `toast-gusto-debug/4`, con `app_version: V9`.
- Las descargas definitivas siguen condicionadas por los controles V7. Se
  recalculan los bloqueos de auditoría final y se invalida la descarga si un
  reporte de propinas presenta problemas. Una corrida parcial se identifica
  como tal. Las tablas de revisión y los pagos manuales requeridos se conservan.
- Sin cambios de esquema en Neon, OAuth, motor de cálculo o archivos CSV base.
  No habilita escritura de nómina en Gusto producción. Los 12 casos omitidos de
  la suite original y las pruebas de navegador requieren su entorno correspondiente.

Pruebas offline: `python -m unittest discover -q` (437 casos reportados,
425 aprobados, 12 omitidos, sin errores ni fallos). Las 10 pruebas añadidas
verifican estados de avance, conteos y estructura de la interfaz. No se pudo
instalar Streamlit en el entorno de preparación; no se ha validado el render
real ni la operación contra Neon/Toast/Gusto de producción.
