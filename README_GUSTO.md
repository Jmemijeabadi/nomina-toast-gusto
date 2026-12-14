# Gusto CLI en Streamlit — OAuth persistente con PostgreSQL

## Alcance y condiciones

Actualización del piloto. Streamlit sigue siendo la interfaz y el motor; PostgreSQL externo guarda únicamente los archivos OAuth cifrados. No se requiere EasyPanel, FastAPI ni Docker. Producción sólo lectura; sandbox conserva piloto de tips voluntarios (no certificado). Se conserva el flujo CSV, los mapeos y reportes manuales de Toast Tips Manager. El calendario de Gusto ofrece los periodos cerrados comunes como selección en el paso 1; se conserva respaldo local. Los catálogos y tarifas se concilian con datos en vivo. No se actualizan mapas ni salarios automáticamente, ni en Gusto ni en Toast. El listado usa el filtro activo que se comprobó en WSL; empleados dados de baja o en onboarding requieren revisión separada. Tarifas actuales no equivalen a tarifas históricas. No usar el borrador sandbox como fuente de pago.

## 1. Crear PostgreSQL externo

Puede usarse PostgreSQL administrado (por ejemplo Neon, o el proveedor corporativo), en una base privada dedicada. El servidor debe aceptar conexiones desde Streamlit Cloud y desde Ubuntu por TLS con certificado verificable. Preferir conexión directa; no exponer la base a clientes anónimos. No guardar la contraseña en GitHub ni en código. Configurar backups y acceso restringido. Copiar la URL PostgreSQL del proveedor, con contraseña correctamente codificada; el programa fuerza `sslmode=verify-full` con el CA del sistema Linux y tiempos límite. Si el proveedor usa una CA privada, adaptar configuración de CA antes de usar; no desactivar verificación TLS.

Ejecutar `gusto_vault_schema.sql` una vez en el editor SQL del proveedor. Opcionalmente crear roles independientes para importación y runtime con los permisos señalados en el SQL. El runtime sólo necesita SELECT y UPDATE; la importación usa INSERT además. No habilitar API pública de lectura de la tabla. Se puede usar `--init` en el importador sólo con un usuario autorizado a crear tablas.

## 2. Preparar el repositorio y WSL

El ZIP completo conserva todos los archivos de la versión desplegada, incluidos mapas y plantillas CSV privados. Una actualización sobre un repo existente debe preservar los cambios locales y los mapas más recientes. Extraerlo sobre la raíz del repositorio original/piloto **privado**, conservando los CSV locales existentes y los demás archivos. Hacer backup y revisar el diff antes del commit. `app.py` y `toast_payroll.py` incluyen los cambios del piloto; si tu rama tiene cambios posteriores, integrarlos en lugar de sobrescribirlos. No publicar CSV reales, secrets ni archivos credentials.toml. En Community Cloud conservar entry point `app.py`. Mantener acceso privado de viewers y APP_PASSWORD fuerte; el password compartido no sustituye autenticación individual. No usar app pública para nómina.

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
