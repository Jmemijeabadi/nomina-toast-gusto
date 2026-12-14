# Gusto CLI en Streamlit — OAuth persistente con PostgreSQL

## Alcance y condiciones

Actualización del piloto. Streamlit sigue siendo la interfaz y el motor; PostgreSQL externo guarda únicamente los archivos OAuth cifrados. No se requiere EasyPanel, FastAPI ni Docker. Producción sólo lectura; sandbox conserva piloto de tips voluntarios (no certificado). Se conserva el flujo CSV, los mapeos y reportes manuales de Toast Tips Manager. El calendario de Gusto es informativo: no modifica automáticamente las fechas de la corrida. No se actualizan mapas ni salarios en Gusto o Toast. El listado usa el filtro activo que se comprobó en WSL; empleados dados de baja o en onboarding requieren revisión separada. Tarifas actuales no equivalen a tarifas históricas. No usar el borrador sandbox como fuente de pago.

## 1. Crear PostgreSQL externo

Puede usarse PostgreSQL administrado (por ejemplo Neon, o el proveedor corporativo), en una base privada dedicada. El servidor debe aceptar conexiones desde Streamlit Cloud y desde Ubuntu por TLS con certificado verificable. Preferir conexión directa; no exponer la base a clientes anónimos. No guardar la contraseña en GitHub ni en código. Configurar backups y acceso restringido. Copiar la URL PostgreSQL del proveedor, con contraseña correctamente codificada; el programa fuerza `sslmode=verify-full` con el CA del sistema Linux y tiempos límite. Si el proveedor usa una CA privada, adaptar configuración de CA antes de usar; no desactivar verificación TLS.

Ejecutar `gusto_vault_schema.sql` una vez en el editor SQL del proveedor. Opcionalmente crear roles independientes para importación y runtime con los permisos señalados en el SQL. El runtime sólo necesita SELECT y UPDATE; la importación usa INSERT además. No habilitar API pública de lectura de la tabla. Se puede usar `--init` en el importador sólo con un usuario autorizado a crear tablas.

## 2. Preparar el repositorio y WSL

El ZIP de actualización contiene únicamente los archivos de código modificados, documentación y tests; no contiene CSV de empleados. Extraerlo sobre la raíz del repositorio original/piloto **privado**, conservando los CSV locales existentes y los demás archivos. Hacer backup y revisar el diff antes del commit. `app.py` y `toast_payroll.py` incluyen los cambios del piloto; si tu rama tiene cambios posteriores, integrarlos en lugar de sobrescribirlos. No publicar CSV reales, secrets ni archivos credentials.toml. En Community Cloud conservar entry point `app.py`. Mantener acceso privado de viewers y APP_PASSWORD fuerte; el password compartido no sustituye autenticación individual. No usar app pública para nómina.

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
python -m unittest -v test_gusto_integration test_gusto_vault
python test_payroll.py
```

32 pruebas de integración/almacenamiento simuladas y prueba de stdout grande, 291 reportadas por la suite original (12 skips), sin errores en la ejecución local de esta entrega. No se usó una instancia PostgreSQL real, binario Gusto real ni Streamlit Cloud en el entorno de desarrollo. Las pruebas de vault utilizan un adaptador SQL en memoria; no sustituyen la prueba real de conexión, concurrencia y persistencia. No contiene credenciales reales. No se efectuaron escrituras en Gusto.

Referencias: https://github.com/Gusto/gusto-cli/blob/v0.5.0/README.md ; https://github.com/Gusto/gusto-cli/releases/tag/v0.5.0 ; https://docs.streamlit.io/develop/concepts/connections/connecting-to-data ; https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management
