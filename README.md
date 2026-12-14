# Valoro — Envíos de SMS y email

Aplicación web en **Flask + SQLite (Flask-SQLAlchemy) + APScheduler** para enviar
**SMS (Infobip)** y **email (API esmsv.com)** a bases que salen de una consulta de
**Google BigQuery** (proyecto `capable-arbor-209819`) o de un Excel (SMS y email).
Envíos inmediatos o programados (simples o recurrentes), plantillas guardadas por
momento del cliente, listas negras, resumen de lo enviado hoy y dashboard de SMS.
Código, logs e interfaz en español.

## Instalar y correr

```bash
pip install -r requirements.txt
python app.py              # http://localhost:5000 (la variable PORT cambia el puerto)
```

La app corre con `debug=False, use_reloader=False` a propósito (un solo proceso,
un solo scheduler). **Después de editar un `.py` hay que reiniciarla a mano.**

## Credenciales (no van en git)

| Archivo | Para qué |
|---|---|
| `config/google_key.json` | Cuenta de servicio de BigQuery (o `gcloud` ADC). La lee `conexion_bigquery.py`. |
| `config.json` (raíz) | Claves de Infobip y de la API de email. Se crea copiando `config.example.json`. |

Llaves de `config.json`:

```jsonc
{
  "secret_key": "",                       // firma las sesiones del login (o variable SECRET_KEY);
                                          // sin ella se genera una al azar y cada reinicio cierra las sesiones
  "usuario_admin_clave": "",              // opcional: clave inicial del usuario "admin" (por defecto Admin123)
  "general_parameters": {                 // se editan en Administración > Parámetros generales
    "console_message_interval_seconds": 60,
    "log_retention_hours": 72
  },
  "infobip": {                            // SMS
    "api_key": "",                        // obligatorio para enviar
    "base_url": "",                       // obligatorio: https://<cuenta>.api.infobip.com
    "sender_id": "",                      // obligatorio: remitente de los SMS
    "batch_size": 500,                    // opcional: SMS por lote (máx. 500)
    "max_workers": 3,                     // opcional: lotes en paralelo (máx. 5)
    "senuelos": []                        // opcional: números de control que reciben cada envío
                                          // [{"telefono": "300...", "nombre": "...", "link": "https://..."}]
  },
  "email": {                              // email
    "api_key": "",                        // obligatorio para enviar
    "from_email": "",                     // obligatorio: remitente
    "from_alias": "",                     // opcional: nombre del remitente (por defecto "Valoro")
    "max_workers": 5,                     // opcional: contactos que se cargan a la vez (máx. 10)
    "tamano_lote": 5000,                  // opcional: correos por lote (cada lote es una campaña; mín. 100)
    "senuelos": []                        // opcional: correos de control que reciben cada envío
                                          // [{"email": "...", "nombre": "..."}]
    // "field_mapping": {"columna": id}   // opcional: columna -> campo personalizado de la cuenta
  }
}
```

`config.json`, `config/google_key.json`, `app.db` y los logs están en `.gitignore`.
Nunca escriba claves en el código.

## Usuarios y perfiles

Todas las páginas piden **ingresar** (`/login`), igual que en Omnic (`usuarios.py`).

- **Admin**: usa todo (enviar y programar SMS y email, plantillas, configuración) y
  administra los usuarios (*Administración > Usuarios*) y ve el registro de acciones
  (*Administración > Registro*).
- **Analítica**: ve el inicio, el historial de programaciones, los envíos, la galería de
  plantillas y el dashboard SMS, pero no envía, programa, edita plantillas ni configura
  (esas páginas muestran *Sin permiso* y el servidor rechaza esas acciones).

**Primer ingreso**: al arrancar, si no existe se crea el usuario `admin` (perfil Admin) con la
clave `usuario_admin_clave` de `config.json` o `Admin123`, y al ingresar obliga a cambiarla.
Con ese usuario se crean los demás en *Administración > Usuarios* (usuario = el correo).
Si se pierde el acceso, desde la carpeta de la app:

```bash
python usuarios.py crear <usuario> "<Nombre>" <admin|analitica>
python usuarios.py clave <usuario>
```

- Los usuarios son los mismos en todos los PC: se sincronizan con `Temporal.Valoro_Usuarios`
  (BigQuery, `usuarios_bq.py`) al arrancar, cada minuto y tras cada cambio. Solo se guarda el
  hash de la clave.
- **Registro de acciones**: cada envío, programación, cambio, descarga e ingreso (quién, cuándo,
  canal, campaña, registros, resultado) en *Administración > Registro* y en `logs/acciones/` y
  `logs/usuarios/<usuario>/`. Quien envía o programa queda como responsable automáticamente.

## Páginas

| Menú | Ruta | Qué hace |
|---|---|---|
| Inicio | `/` | Resumen de hoy: SMS y emails enviados (SmsLog / EmailLog), programaciones de hoy con su estado (ya corrió / pendiente hoy / error, hora, mensajes), enviado por campaña y actividad en vivo. Datos de `/api/inicio/resumen`; si BigQuery falla se ve lo de SQLite y el error. |
| SMS > Enviar SMS | `/config-sms` | Envío inmediato: consulta o Excel → constructor o mensaje escrito → probar consulta → enviar. |
| SMS > Programaciones SMS | `/sms/programaciones` | Mismo formulario + *Cuándo se envía* (simple: fecha y hora; recurrente: hora y fecha fin). Debajo, la lista para editar, cancelar, eliminar y reintentar. |
| SMS > Plantillas SMS | `/config-mensajes` | Mensajes del constructor, cada uno con su **momento**. |
| SMS > Dashboard SMS | `/dashboards` | Estados de Infobip. |
| Email > Enviar Email | `/config-email` | Envío inmediato e historial. Base: consulta o Excel (`.xlsx` con columna `Email`/`Correo` y una por variable; botón *Plantilla* lo arma con las variables de la plantilla elegida). |
| Email > Programaciones email | `/email/programaciones` | Mismo formulario con fecha/hora y tipo; debajo, las programaciones para editar o cancelar. |
| Email > Plantillas email | `/email/plantillas` | Asunto + HTML guardados, cada uno con su **momento**. |
| Administración > Usuarios | `/usuarios` | Crear usuarios, cambiar perfil o clave, activar, desactivar y eliminar (solo Admin). |
| Administración > Registro | `/registro` | Registro de acciones por usuario, canal y fechas (solo Admin). |
| Administración > Parámetros generales | `/config-general` | Parámetros de `config.json`. |

**Momento del cliente**: las plantillas SMS y de email se asignan a un momento
(ej. *Mora corta*, *Mora larga*, *Cliente al día*, *Acuerdo de pago*). Es texto libre:
el campo sugiere esos y los ya guardados (`MOMENTOS_SUGERIDOS` en `app.py`). En el
constructor de SMS se elige el momento y luego el mensaje; en email las plantillas
salen agrupadas por momento. En las plantillas SMS el momento es obligatorio.

## Flujo de un envío

1. **Consulta** SQL (solo `SELECT`/`WITH`) o **Excel** (SMS y email; con Excel solo se programa un envío simple, no recurrente).
2. **Validación en BigQuery** (*dry run*, `consulta_segura.py`); si BigQuery la rechaza, la pantalla muestra su mensaje.
3. **Mensaje**: con el *Constructor de mensaje* (Plantillas SMS por momento del cliente) o escrito a mano, con `{{Columna}}`.
4. **Acortador**: Infobip acorta los links de los SMS (`urlOptions.shortenUrl`).
5. **Listas negras** (`listas_negras.py`) y duplicados del día. Si la lista negra no carga, no se envía.
6. **Enviar ya** (*Enviar SMS* / *Enviar Email*) o **programar** (*Programaciones SMS* /
   *Programaciones email*; simple: fecha y hora; recurrente: todos los días a una hora, hasta una fecha fin).

Si una ejecución programada falla queda en estado **error** con el mensaje del error
(se ve en la lista y en Inicio).

**Avance de los emails**: mientras un envío de email corre (manual o programado), arriba de
todas las páginas sale una barra con el porcentaje en décimas (avanza con cada contacto),
el paso en que va (lote, contactos cargados) y cuánto falta. En *Enviar Email* la barra del
envío propio va bajo el botón de enviar.

**Imágenes del email**: van por enlace (`<img src="https://…">`), nunca pegadas dentro del
HTML (base64). Una plantilla con imágenes pegadas (o de más de 500 KB) no se puede guardar,
probar, programar ni enviar: la plataforma de email falla al crear la campaña y Gmail no las muestra.

## Listas negras

`listas_negras.py` tiene las tablas en un solo lugar:

- `LISTA_NEGRA_SMS` → `Tablas_Reporteria.Telefonos_Tutela` (teléfonos)
- `LISTA_NEGRA_EMAIL` → `Tablas_Reporteria.Email_Tutela` (correos)

## Logs

- `logs/sms.log` y `logs/email.log`: eventos y errores de cada canal (rotan a los 5 MB).
- `app_log.txt`: todo lo de la consola. `execution_log.txt`: tareas (lo lee la actividad en vivo de Inicio).
- `logs/acciones/acciones_AAAA-MM-DD.txt` y `logs/usuarios/<usuario>/AAAA-MM.txt`: lo que hace cada persona (`registro_logs.py`).

## Tablas en BigQuery

- `Temporal.SmsLog` (cada SMS), `Temporal.SmsInfobip_Valoro` (copia de Infobip para el dashboard), `Temporal.EmailLog`. Esquemas de SMS en `sms_bigquery_schema.sql`.
- `Temporal.Valoro_Usuarios`: usuarios del login compartidos entre PC (la crea `usuarios_bq.py`). Omnic (QNT) usa otra tabla.
- Inicio cuenta lo de hoy (hora de Colombia) con `campana` y `fecha_envio` de `SmsLog` y `EmailLog`. Una programación de email "ya corrió" si `EmailLog` tiene envíos de hoy con su mismo nombre de campaña (si dos programaciones usan el mismo nombre, se suman). Las de SMS salen de SQLite (`fecha_ejecucion`, `ultimo_enviados`, `ultimo_error`). No hace falta cambiar tablas de BigQuery.
- Las programaciones de email están en SQLite (`app.db`, tabla `programaciones_email`), igual que las de SMS: se crean, editan, cancelan y eliminan desde *Email → Programaciones*. BigQuery solo se usa para leer la base de la consulta al enviar. La tabla vieja `Temporal.ProgramacionEmail_Valoro` ya no se usa.

- Email recurrente: sale todos los días a la hora de `fecha_programada`. Después de cada envío queda `pendiente` para el día siguiente. Si falla queda en `error` y se reactiva al editarla.

## Estructura

| Archivo | Qué hace |
|---|---|
| `app.py` | Rutas web y jobs del scheduler (SMS, email, dashboard SMS). |
| `backend.py` | Crea la app Flask, la base SQLite, los logs y el scheduler (`America/Bogota`). `APP_NOMBRE` = nombre en la interfaz. |
| `database.py` | Modelos: `ProgramacionSms`, `MensajeOperacion` (plantillas SMS, tabla `Mensajes_`, con `Momento`), `PlantillaEmail` (con `momento`), `ProgramacionEmail` (programaciones de email). Columnas nuevas: se agregan solas al arrancar (`_ensure_programacion_sms_columns()`, `_ensure_momento_columns()`). |
| `services/sms_service.py` | Envío Infobip, variables, lista negra, duplicados, SmsLog, polling de estados. |
| `services/sms_excel.py`, `services/sms_exclusiones.py` | Base SMS desde Excel (links fijos por Id Mensaje en `LINK_POR_ID_MENSAJE`, vacío hasta tener los de Valoro); exclusiones del equipo de SMS. |
| `services/email_service.py`, `services/email_client.py` | Envío de email (contactos, lista, campaña), lista negra, EmailLog, plantillas. |
| `services/email_excel.py` | Base de email desde Excel (lectura y plantilla descargable). |
| `dashboard_sms.py`, `infobip_sync.py`, `infobip_logs.py` | Dashboard SMS y copia de los SMS de Infobip a BigQuery. |
| `bigquery.py`, `conexion_bigquery.py`, `consulta_segura.py` | Lectura de bases en BigQuery, credenciales, validación de consultas. |
| `listas_negras.py` | Tablas de lista negra. |
| `general_params.py` | Parámetros generales en `config.json`. |
| `modo_prueba.py` | Copia de prueba (`APP_COPIA_PRUEBA=1`, otra carpeta, puerto distinto de 5000). |
| `usuarios.py`, `usuarios_bq.py`, `registro_logs.py` | Login, perfiles (Admin, Analítica), páginas de usuarios y registro, usuarios compartidos por BigQuery y acciones en `logs/`. |
| `templates/`, `static/css/valoro.css` | Interfaz (AdminLTE + diseño Valoro: barra lateral verde oscuro con el logo, contenido blanco). `config_sms.html` y `config_email.html` sirven a dos páginas cada una (`modo` = `enviar` o `programar`; lo de un solo modo lleva la clase `solo-enviar` / `solo-programar`). La lista de programaciones SMS está en `templates/sms/_lista_programaciones.html`. Logo: `static/img/logo-valoro.png`. |
