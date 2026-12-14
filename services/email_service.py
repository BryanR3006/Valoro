
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

import pandas as pd

from datos_personales import enmascarar_email
from services.email_client import EmailTimeoutError
from services.errores import explicar_error, marcar_claro, tipo_error
from services.variables import COLUMNA_ID_CAMPANA, COLUMNA_ID_MENSAJE, buscar_columna, clave, es_nombre, poner_ids

logger = logging.getLogger(__name__)

EMAIL_LOG_TABLE = "capable-arbor-209819.Temporal.EmailLog"
EMAIL_COLUMNS = ("email", "correo", "e-mail", "mail", "correo_electronico")


class EmailServiceError(Exception):
    """Error personalizado para el servicio de email."""
    pass


def detectar_columna_email(rows: List[Dict]) -> str:
    """
    Detecta la columna de email en los datos. Sin mayúsculas, tildes, espacios
    ni guiones: en un Excel 'Correo electrónico' o 'E-mail' también sirven.
    """
    if not rows:
        raise EmailServiceError("La consulta no devolvió registros.")

    columns = {}
    for key in rows[0]:
        columns.setdefault(clave(key), str(key))

    for candidate in EMAIL_COLUMNS:
        if clave(candidate) in columns:
            return columns[clave(candidate)]
    
    cols_disponibles = ", ".join(rows[0].keys())
    raise EmailServiceError(
        f"No se identificó una columna de email. Columnas disponibles: {cols_disponibles}. "
        "Use un alias como 'email', 'correo', 'mail'."
    )


def extraer_variables(texto: str) -> List[str]:
    """Extrae variables {{nombre}} del texto."""
    return re.findall(r"{{(.*?)}}", texto)


def construir_contenido(row: Dict, plantilla: str, si_falta: Optional[str] = "") -> str:
    """
    Reemplaza las {{variables}} con los datos de la fila. Si la fila no trae la
    columna se pone si_falta; con si_falta=None la variable queda tal cual.
    """
    columnas = list(row.keys())

    def reemplazo(m):
        # Misma comparación que SMS (services/variables.buscar_columna).
        columna = buscar_columna(m.group(1), columnas)
        if columna is None:
            return m.group(0) if si_falta is None else si_falta
        valor = row[columna]
        return "" if valor is None else str(valor)

    return re.sub(r"{{\s*([^{}]+?)\s*}}", reemplazo, plantilla or "")


def _vacio(valor) -> bool:
    return valor is None or str(valor).strip() == "" or str(valor).strip().lower() == "nan"


def vista_previa_email(rows: List[Dict], plantilla: str, asunto: str, email_column: str,
                       limite: int = 5) -> List[Dict]:
    """
    Vista previa con los datos reales de las primeras filas: el HTML y el asunto
    como los recibiría cada cliente. "vacias" son las variables que en esa fila
    vienen sin dato (saldrían en blanco).
    """
    variables = variables_de_plantilla(plantilla, asunto)
    items = []
    for row in rows[:limite]:
        columnas = {v: buscar_columna(v, row.keys()) for v in variables}
        items.append({
            "email": str(row.get(email_column) or "").strip(),
            "asunto": construir_contenido(row, asunto, si_falta=None) if asunto else "(Sin asunto)",
            "contenido": construir_contenido(row, plantilla, si_falta=None),
            "vacias": [v for v, c in columnas.items() if c is not None and _vacio(row[c])],
        })
    return items


def preview_email(rows: List[Dict], plantilla: str, asunto: str, limit: int = 3) -> Dict:
    """Genera una vista previa del email."""
    try:
        email_column = detectar_columna_email(rows)
        variables = extraer_variables(plantilla)
        
        preview_items = []
        for row in rows[:limit]:
            email = str(row.get(email_column, ""))
            contenido = construir_contenido(row, plantilla)
            asunto_personalizado = construir_contenido(row, asunto)
            
            preview_items.append({
                "email": email,
                "asunto": asunto_personalizado,
                "contenido": contenido
            })
        
        return {
            "success": True,
            "total_filas": len(rows),
            "email_column": email_column,
            "variables": variables,
            "preview": preview_items
        }
    
    except EmailServiceError as e:
        return {"success": False, "message": str(e)}


# Filas de EmailLog por INSERT (16 parámetros por fila; BigQuery admite 10.000).
FILAS_POR_INSERT = 300
_COLUMNAS_EMAIL_LOG = ("id", "email", "asunto", "contenido", "campana_id", "campana_nombre", "fecha_envio",
                       "resultado", "bulk_id", "error", "campana", "usuario", "fecha_creacion",
                       "fecha_actualizacion", "id_mensaje", "id_campana")
_FECHAS_EMAIL_LOG = {"fecha_envio", "fecha_creacion", "fecha_actualizacion"}


def guardar_email_log(client, registros: List[Dict]) -> None:
    """
    Guarda los registros en EmailLog con INSERT de varias filas con parámetros
    (de a FILAS_POR_INSERT). Antes era un INSERT por correo: 800 correos, 800
    consultas seguidas a BigQuery (más de 15 minutos).
    """
    if not client or not registros:
        return
    from google.cloud import bigquery

    guardados = 0
    try:
        for inicio in range(0, len(registros), FILAS_POR_INSERT):
            parte = registros[inicio:inicio + FILAS_POR_INSERT]
            valores, parametros = [], []
            for i, registro in enumerate(parte):
                valores.append("(" + ", ".join(f"@{c}_{i}" for c in _COLUMNAS_EMAIL_LOG) + ")")
                for c in _COLUMNAS_EMAIL_LOG:
                    if c in _FECHAS_EMAIL_LOG:
                        parametros.append(bigquery.ScalarQueryParameter(f"{c}_{i}", "TIMESTAMP", registro.get(c) or None))
                    else:
                        parametros.append(bigquery.ScalarQueryParameter(f"{c}_{i}", "STRING", str(registro.get(c) or "")))
            client.query(
                f"INSERT INTO `{EMAIL_LOG_TABLE}` ({', '.join(_COLUMNAS_EMAIL_LOG)}) VALUES {', '.join(valores)}",
                job_config=bigquery.QueryJobConfig(query_parameters=parametros),
            ).result()
            guardados += len(parte)
        logger.info(f"✅ {guardados} registros guardados en EmailLog")
    except Exception as e:
        logger.error(f"Error guardando EmailLog ({guardados} de {len(registros)} guardados): {e}")


def traducir_a_member(html: str, mapeo: Dict[str, int]) -> str:
    """{{variable}} -> %Member:CustomFieldN% (el campo que da campo_de)."""
    resultado = html
    variables = re.findall(r"{{\s*([^{}]+?)\s*}}", html)

    for var in variables:
        var_original = var.strip()
        campo_id = campo_de(var_original, mapeo)

        if campo_id:
            resultado = re.sub(
                r"{{\s*" + re.escape(var_original) + r"\s*}}",
                f"%Member:CustomField{campo_id}%",
                resultado,
                flags=re.IGNORECASE
            )
            logger.info(f"✅ Mapeado: '{var_original}' → CustomField{campo_id}")
        else:
            logger.warning(f"⚠️ Variable sin campo personalizado: '{var_original}'")
    
    return resultado

def validar_variables_plantilla(rows: List[Dict], plantilla: str, asunto: str = "") -> Dict:
    """
    Valida que todas las variables de la plantilla existan en los datos.
    Retorna errores si faltan columnas.
    """
    import re
    
    # Extraer todas las variables de la plantilla y el asunto
    vars_plantilla = re.findall(r"{{\s*([^{}]+?)\s*}}", plantilla)
    vars_asunto = re.findall(r"{{\s*([^{}]+?)\s*}}", asunto) if asunto else []
    todas_vars = set(vars_plantilla + vars_asunto)
    
    if not rows:
        return {
            "valido": False,
            "error": "La consulta no devolvió registros.",
            "variables_faltantes": list(todas_vars),
            "variables_encontradas": []
        }
    
    # Columnas disponibles en la primera fila (misma comparación que SMS:
    # services/variables.buscar_columna, con los alias del nombre).
    columnas_disponibles = list(rows[0].keys())

    # Verificar cada variable
    faltantes = []
    encontradas = []

    for var in todas_vars:
        if buscar_columna(var, columnas_disponibles) is not None:
            encontradas.append(var)
        else:
            faltantes.append(var)
    
    return {
        "valido": len(faltantes) == 0,
        "error": f"Faltan {len(faltantes)} variables en la consulta: {', '.join(faltantes)}" if faltantes else None,
        "variables_faltantes": faltantes,
        "variables_encontradas": encontradas,
        "total_variables": len(todas_vars),
        "columnas_disponibles": list(columnas_disponibles)
    }

# ==================== ENVÍO DE UNA CAMPAÑA DE EMAIL ====================
# Lo usan el envío inmediato (/api/email/enviar), los programados
# (execute_email_schedule) y, más adelante, el flujo multicanal: por eso recibe
# filas ya consultadas y no SQL.

from listas_negras import LISTA_NEGRA_EMAIL

EMAIL_TUTELA_TABLE = LISTA_NEGRA_EMAIL  # se cambia en listas_negras.py

# Columna de la consulta -> CustomField de la cuenta de email. Se completa con los
# campos personalizados que devuelve la API (por su nombre).
MAPEO_CAMPOS_DEFECTO = {
    "customer_name": 1, "nombre": 1, "customer_id": 3, "id_cliente": 3,
    "cuotas": 5, "segmento": 7, "link_pago": 8, "link": 8,
    "campaign_id": 10, "id_campana": 10, "id_mensaje": 11,
    "descripcion_campana": 12, "objetivo_campana": 13,
    "nombre_banco": 14, "nombre_campana": 15,
    "canal_ley": 16, "ley_contacto": 17,
    "id_asunto": 18, "asunto": 19,
    "tel1": 21, "telefono": 21, "celular": 21,
    "valor_pagar": 22, "porcentaje": 23, "fecha_pago": 24,
    "valor_pagar_2": 2, "valor_oferta_esp_2": 4,
    "porcentaje_2": 6, "link_2": 9, "fecha_pago_2": 20,
}


class ErrorListaNegraEmail(EmailServiceError):
    """No se pudo consultar la lista negra de emails: el envío se cancela."""


class SinDestinatariosEmail(EmailServiceError):
    """La consulta no trajo registros o los filtros quitaron a todos: no se envía, pero no es una falla."""


class FueraDeHorarioEmail(EmailServiceError):
    """Ahora está fuera del horario de envío: no sale nada más (tampoco los lotes que faltan)."""


class CampanaDetenidaEmail(EmailServiceError):
    """
    La campaña de un lote quedó pausada en la plataforma, o no se pudo confirmar
    si salió: no sale nada más (tampoco los lotes que faltan). Otra campaña
    quedaría igual, o duplicaría si la primera arranca después.
    """


class SinCreditosEmail(CampanaDetenidaEmail):
    """
    La cuenta de email (Envíalo Simple) no tiene créditos para el envío. La API no
    lo dice con un error: deja la campaña en Paused sin enviar (así quedaron la 364
    a la 373, del 2 al 4/12/2026, con la cuenta prepago en 0). No sale nada más.
    """


def hoy_colombia() -> str:
    """Fecha de hoy en Colombia (AAAA-MM-DD). En UTC, después de las 7 p. m. ya es mañana."""
    import pytz
    return datetime.now(pytz.timezone("America/Bogota")).strftime("%Y-%m-%d")


def _variantes(nombre: str) -> List[str]:
    base = str(nombre).strip().lower()
    return [base, base.replace(" ", "_"), base.replace(" ", "")]


def construir_mapeo_campos(email_config: Dict, campos_api: List[Dict]) -> Dict[str, int]:
    """
    Mapeo columna -> CustomField: el de config.json (email.field_mapping) o el
    de por defecto, más los campos personalizados de la cuenta (por su nombre).
    """
    mapeo = dict(email_config.get("field_mapping") or MAPEO_CAMPOS_DEFECTO)
    for campo in campos_api or []:
        for variante in _variantes(campo["name"]):
            mapeo[variante] = campo["id"]
    return mapeo


def campo_de(nombre: str, mapeo: Dict[str, int]) -> Optional[int]:
    """
    CustomField de una columna o variable (sin importar mayúsculas, espacios o
    guiones bajos). El nombre del cliente (nombre, Nombre Cliente,
    customer_name...) va al campo de "nombre" si no tiene uno propio.
    """
    for variante in _variantes(nombre):
        if variante in mapeo:
            return mapeo[variante]
    if es_nombre(nombre):
        for alias in ("nombre", "customer_name", "nombre_cliente"):
            if alias in mapeo:
                return mapeo[alias]
    return None


def campos_ids(mapeo: Dict[str, int], id_mensaje: str = "", id_campana: str = "") -> Dict[int, str]:
    """
    CustomField -> ID asignado (plantilla o pantalla), igual para todos los
    contactos: gana sobre lo que traiga la consulta en ese campo. Lanza
    EmailServiceError si la cuenta no tiene el campo (el ID no saldría en el reporte).
    """
    campos = {}
    for columna, alias, valor in ((COLUMNA_ID_MENSAJE, "id_mensaje", id_mensaje),
                                  (COLUMNA_ID_CAMPANA, "id_campana", id_campana)):
        valor = str(valor or "").strip()
        if not valor:
            continue
        campo_id = campo_de(columna, mapeo) or campo_de(alias, mapeo)
        if campo_id is None:
            raise EmailServiceError(
                f"La cuenta de email no tiene el campo personalizado '{columna}': créalo en la cuenta "
                f"para que el ID se suba con cada contacto, o quita el ID del envío.")
        campos[campo_id] = valor
    return campos


def id_de_fila(row: Dict, columna: str) -> str:
    """Valor de la columna 'Id Mensaje' / 'Id Campaña' de la fila (con poner_ids, el asignado)."""
    encontrada = buscar_columna(columna, row.keys())
    return "" if encontrada is None or _vacio(row[encontrada]) else str(row[encontrada]).strip()


def variables_sin_campo(plantilla: str, asunto: str, mapeo: Dict[str, int]) -> List[str]:
    """Variables {{...}} que no tienen CustomField: saldrían literales en el correo."""
    variables = re.findall(r"{{\s*([^{}]+?)\s*}}", f"{plantilla or ''} {asunto or ''}")
    return sorted({v.strip() for v in variables if campo_de(v, mapeo) is None})


def _emails_en_tabla(client_bq, sql: str, emails: List[str], extra_params=None) -> set:
    """Ejecuta una consulta con @emails (ARRAY<STRING>) y devuelve el set de la columna email."""
    from google.cloud import bigquery
    config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ArrayQueryParameter("emails", "STRING", emails), *(extra_params or [])])
    return {str(r["email"]).strip().lower() for r in client_bq.query(sql, job_config=config).result()}


def senuelos_email(email_config: Dict) -> List[Dict]:
    """
    Señuelos de email de config.json, sección email:
    "senuelos": [{"email": "...", "nombre": "..."}]. Reciben cada envío de email
    para comprobar que sale bien, como los señuelos de SMS. Van en config.json
    (no en git) porque son datos personales.
    """
    lista, vistos = [], set()
    for s in (email_config or {}).get("senuelos") or []:
        if not isinstance(s, dict):
            continue
        correo = str(s.get("email") or "").strip().lower()
        if "@" in correo and correo not in vistos:
            vistos.add(correo)
            lista.append({"email": correo, "nombre": str(s.get("nombre") or "").strip()})
    return lista


def filas_senuelos(base: Dict, email_column: str, senuelos: List[Dict]) -> List[Dict]:
    """
    Una fila por señuelo, copiada de la fila base (un cliente real, para que las
    variables de la plantilla tengan datos), con el email y el nombre del señuelo
    en las columnas de nombre (services/variables.es_nombre).
    """
    filas = []
    for s in senuelos:
        fila = dict(base)
        fila[email_column] = s["email"]
        if s["nombre"]:
            for columna in fila:
                if es_nombre(columna):
                    fila[columna] = s["nombre"]
        filas.append(fila)
    return filas


def filtrar_destinatarios(client_bq, rows: List[Dict], confirmar_reenvio: bool = False,
                          senuelos: Optional[List[Dict]] = None) -> Dict:
    """
    Quita correos inválidos, lista negra (Email_Tutela) y, salvo confirmar_reenvio,
    los ya enviados hoy (EmailLog, fecha de Colombia).
    Si la lista negra no carga lanza ErrorListaNegraEmail: no se envía.
    Señuelos (senuelos_email): si queda algún cliente, se agregan al final y nunca
    se excluyen (lista negra ni duplicados), como en SMS. Sin clientes no se les envía.
    """
    from google.cloud import bigquery
    if not rows:
        raise SinDestinatariosEmail("La consulta no trajo registros: no se envió nada.")
    email_column = detectar_columna_email(rows)
    todos = [str(r.get(email_column) or "").strip().lower() for r in rows]
    validos = sorted({e for e in todos if "@" in e})
    invalidos = sum(1 for e in todos if "@" not in e)

    blacklist, duplicados = set(), set()
    if validos:
        try:
            blacklist = _emails_en_tabla(client_bq, f"""
                SELECT DISTINCT LOWER(EMAIL) AS email FROM `{EMAIL_TUTELA_TABLE}`
                WHERE LOWER(EMAIL) IN UNNEST(@emails)""", validos)
        except Exception as exc:
            raise ErrorListaNegraEmail(
                f"No se pudo consultar la lista negra de emails (Email_Tutela): {exc}. "
                "El envío se canceló.") from exc
        if not confirmar_reenvio:
            try:
                duplicados = _emails_en_tabla(client_bq, f"""
                    SELECT DISTINCT LOWER(email) AS email FROM `{EMAIL_LOG_TABLE}`
                    WHERE DATE(fecha_envio, 'America/Bogota') = @hoy AND LOWER(email) IN UNNEST(@emails)""",
                    validos, [bigquery.ScalarQueryParameter("hoy", "DATE", hoy_colombia())])
            except Exception as exc:
                logger.warning(f"⚠️ No se pudieron revisar los duplicados del día en EmailLog: {exc}")

    excluir = blacklist | duplicados
    vistos, a_enviar = set(), []
    for row in rows:
        email = str(row.get(email_column) or "").strip().lower()
        if "@" not in email or email in excluir or email in vistos:
            continue
        vistos.add(email)
        a_enviar.append(row)

    # Señuelos: solo si hay clientes; si un señuelo vino en la consulta, va una sola vez.
    correos_senuelo = {s["email"] for s in senuelos or []}
    n_senuelos = 0
    clientes = [r for r in a_enviar if str(r.get(email_column) or "").strip().lower() not in correos_senuelo]
    if clientes and senuelos:
        a_enviar = clientes + filas_senuelos(clientes[0], email_column, senuelos)
        n_senuelos = len(senuelos)

    return {
        "email_column": email_column,
        "rows": a_enviar,
        "total_consulta": len(todos),
        "total_validos": len(validos),
        "invalidos": invalidos,
        "blacklist": len(blacklist),
        "duplicados": len(duplicados & set(validos)),
        "a_enviar": len(a_enviar),
        "senuelos": n_senuelos,
    }


# Contactos que se cargan a la vez en la plataforma (email.max_workers en config.json).
# De a uno, 800 contactos tomaban casi una hora; la API responde en menos de 1 s.
HILOS_CONTACTOS = 5
CONTACTOS_POR_PAGINA = 100        # máximo que devuelve contacts/getall
SUSCRIPCIONES_POR_LLAMADO = 100  # contacts/suscribe no acepta más (invalid_max_elements)

# Los envíos grandes van por lotes: cada lote es su propia lista y su propia
# campaña en la plataforma. El 01/12/2026 un envío de 27.000 correos en una sola
# campaña se cayó completo (no salió ninguno, dos veces) porque la API cortó la
# conexión en un bloque de la lista, después de 30-40 minutos cargando
# contactos. Por lotes, si uno falla los demás salen, y al volver a enviar sale
# solo a los que faltan (los que ya recibieron hoy se excluyen solos).
# email.tamano_lote en config.json lo cambia.
TAMANO_LOTE = 5000
# Si un lote falla por la conexión se espera antes del siguiente; con
# LOTES_FALLIDOS_SEGUIDOS lotes fallidos seguidos el envío se detiene (la API no se repone).
PAUSA_TRAS_LOTE_FALLIDO = 30
LOTES_FALLIDOS_SEGUIDOS = 2
# Bloques de la lista que fallan seguidos (ya con sus reintentos) antes de dar el lote por perdido.
BLOQUES_FALLIDOS_SEGUIDOS = 3
# Estados de la campaña en la plataforma que no son "salió" (además de Draft). El
# 02/12/2026 las campañas 364-367 quedaron en Paused sin enviar a nadie, y la
# revisión solo miraba que no estuvieran en Draft: las habría dado por enviadas.
ESTADOS_DETENIDA = {"Paused", "Canceled", "Cancelled", "Stopped"}
# Estados de una campaña según la documentación de la API (campaign/getAll y
# campaign/:id, https://www.envialosimple.com/en-us/api), para los mensajes. Sending
# es "enviándose o programada"; Completed, "enviada". PendingforApproval (así viene en
# el detalle; el filtro lo escribe PendingForApproval): la plataforma la revisa antes
# de enviarla y todavía no salió.
ESTADOS_CAMPANA = {
    "draft": "en borrador (Draft)",
    "paused": "pausada (Paused)",
    "stopped": "detenida (Stopped)",
    "pendingforapproval": "pendiente de aprobación (PendingForApproval)",
    "sending": "enviándose (Sending)",
    "completed": "enviada (Completed)",
}
# Si la API no contestó al enviar, la campaña puede arrancar minutos después (el
# 02/12/2026 arrancaba unos 3 min después de pedirla): se revisa su estado cada
# 10 s hasta 5 min antes de decidir.
REVISIONES_ESTADO_INCIERTO, ESPERA_ESTADO_INCIERTO = 30, 10
# Una campaña en Sending todavía no salió: se revisa cada 10 s, hasta 10 min, que
# termine (Completed) antes de guardarla en EmailLog y seguir con el próximo lote.
# El 01/12/2026 las de 4.500 correos terminaban en 30-35 s. El 03/12/2026 la 368
# se dio por enviada en Sending (4.536 filas en EmailLog) y después la plataforma
# la pausó sin enviar a nadie.
REVISIONES_FIN_CAMPANA, ESPERA_FIN_CAMPANA = 60, 10
# Peso de cada paso de un lote en la barra de avance: cargar contactos es lo que más tarda.
PESO_CONTACTOS, PESO_LISTA, PESO_CAMPANA = 0.80, 0.15, 0.05

# Imágenes pegadas dentro del HTML (src="data:image/...;base64,..."). El 01/12/2026
# la plantilla de INFORMACION_VALORO_EMAIL traía 7 y pesaba 3,4 MB (las demás 15-28
# KB): la plataforma de email respondió HTTP 500 al crear la campaña, después de
# 12 minutos cargando contactos, y la dejó dañada. Gmail además no muestra esas
# imágenes y corta los correos de más de ~100 KB. Las imágenes van por enlace.
IMAGEN_PEGADA = re.compile(r"data:image/[a-z0-9.+-]+;base64,", re.IGNORECASE)
TAMANO_MAXIMO_HTML = 500 * 1024  # bytes; una plantilla con imágenes por enlace pesa ~20-30 KB


def _peso(n_bytes: int) -> str:
    """3471788 -> '3,3 MB'; 28106 -> '27 KB'."""
    if n_bytes >= 1024 * 1024:
        return f"{n_bytes / (1024 * 1024):.1f} MB".replace(".", ",")
    return f"{max(1, round(n_bytes / 1024))} KB"


def problema_contenido_email(html: str) -> Optional[str]:
    """
    Por qué este HTML no se puede enviar por la plataforma de email (imágenes
    pegadas en base64 o demasiado pesado), o None si se puede. Se revisa al
    guardar la plantilla, al probar la consulta, al programar y antes de enviar
    (antes de cargar contactos: falla en segundos y no a los 12 minutos).
    """
    html = html or ""
    tamano = len(html.encode("utf-8"))
    pegadas = len(IMAGEN_PEGADA.findall(html))
    if pegadas:
        return (f"La plantilla tiene {pegadas} {'imágenes pegadas' if pegadas > 1 else 'imagen pegada'} "
                f"dentro del HTML (base64) y pesa {_peso(tamano)}. Así no se puede enviar: la plataforma de email "
                f"falla al crear la campaña y Gmail no muestra esas imágenes. Sube las imágenes a internet (por "
                f"ejemplo, a la galería de imágenes de la plataforma de email) y pon su enlace en la plantilla: "
                f"<img src=\"https://…\">.")
    if tamano > TAMANO_MAXIMO_HTML:
        return (f"La plantilla pesa {_peso(tamano)} (máximo {_peso(TAMANO_MAXIMO_HTML)}): la plataforma de email "
                f"puede fallar al crear la campaña y Gmail corta los correos pesados. Revisa que no tenga imágenes "
                f"ni archivos pegados dentro del HTML.")
    return None


def tamano_lote(email_config: Dict) -> int:
    """Correos por lote (email.tamano_lote en config.json; por defecto TAMANO_LOTE, mínimo 100)."""
    try:
        return max(100, int((email_config or {}).get("tamano_lote") or TAMANO_LOTE))
    except (TypeError, ValueError):
        return TAMANO_LOTE


def partir_en_lotes(filas: List, tamano: int) -> List[List]:
    """
    Parte las filas en lotes parejos de a lo sumo `tamano`, en orden
    (26.959 de a 5.000 → 6 lotes de 4.493 o 4.494). Sin filas, ningún lote.
    """
    if not filas:
        return []
    cantidad = -(-len(filas) // max(1, int(tamano)))
    base, sobran = divmod(len(filas), cantidad)
    lotes, inicio = [], 0
    for i in range(cantidad):
        fin = inicio + base + (1 if i < sobran else 0)
        lotes.append(filas[inicio:fin])
        inicio = fin
    return lotes


def porcentaje_envio(previos: int, lote: int, total: int, contactos: int = 0,
                     en_lista: int = 0, campana: bool = False) -> float:
    """
    Avance del envío (0-100, con 2 decimales) para la barra de avance. previos:
    correos de los lotes ya terminados; lote: correos del lote en curso;
    contactos y en_lista: cuántos de ese lote ya se cargaron y ya pasaron por la
    lista; campana: ya salió su campaña. Con decimales la barra se mueve con
    cada contacto: en 27.000 correos un 1 % entero son 270 contactos (~20 s).
    """
    if total <= 0:
        return 0.0
    hecho = 0.0
    if lote > 0:
        hecho = (PESO_CONTACTOS * min(contactos, lote) + PESO_LISTA * min(en_lista, lote)) / lote
        hecho += PESO_CAMPANA if campana else 0
    return max(0.0, min(100.0, round((previos + hecho * lote) * 100 / total, 2)))


def _miles(n: int) -> str:
    """26959 -> '26.959'."""
    return f"{int(n):,}".replace(",", ".")


def campos_de_fila(row: Dict, mapeo: Dict[str, int], con_vacios: bool = False) -> Dict[int, str]:
    """
    CustomField -> valor de las columnas de la fila que tienen campo en la cuenta.
    con_vacios: también los vacíos (al actualizar un contacto, para borrar el
    dato de un envío anterior). Si dos columnas van al mismo campo gana la que trae dato.
    """
    campos = {}
    for columna, valor in row.items():
        campo_id = campo_de(columna, mapeo)
        if campo_id is None:
            continue
        texto = "" if _vacio(valor) else str(valor).strip()
        if texto or (con_vacios and campo_id not in campos):
            campos[campo_id] = texto
    return campos


def directorio_contactos(client, hilos: int = HILOS_CONTACTOS, max_paginas: Optional[int] = None) -> Optional[Dict[str, int]]:
    """
    email (minúsculas) -> id de todos los contactos de la cuenta, leídos de a
    100 (páginas en paralelo). Con max_paginas, si la cuenta tiene más páginas
    devuelve None: sale más barato buscar contacto por contacto.
    """
    def pagina(numero):
        return client.obtener_contactos(limit=CONTACTOS_POR_PAGINA, page=numero).get("data", {})

    primera = pagina(1)
    paginas = int(primera.get("last_page") or 1)
    if max_paginas is not None and paginas > max_paginas:
        return None
    datos = [primera]
    if paginas > 1:
        with ThreadPoolExecutor(max_workers=hilos) as ejecutor:
            datos += list(ejecutor.map(pagina, range(2, paginas + 1)))
    return {str(c["email"]).strip().lower(): c["id"]
            for d in datos for c in d.get("data", []) if c.get("email") and c.get("id")}


def suscribir_en_bloques(client, contact_ids: List[int], lista_id, tamano: int = SUSCRIPCIONES_POR_LLAMADO,
                         al_avanzar: Optional[Callable[[int], None]] = None) -> List[int]:
    """
    Suscribe los contactos a la lista de a `tamano` (la API acepta 100 por
    llamado) y devuelve los ids que no se pudieron suscribir. Si la API rechaza
    el bloque por grande (invalid_max_elements), lo parte en dos. Si un bloque
    sigue fallando por la conexión (ya con los reintentos del cliente) queda
    por fuera y se sigue con los demás: un bloque no tumba el envío. Con
    BLOQUES_FALLIDOS_SEGUIDOS bloques fallidos seguidos la API no se está
    reponiendo y se lanza el error; otros errores de la API se lanzan de una vez.
    al_avanzar(n): n contactos más pasaron por la lista (suscritos o no).
    """
    from services.email_client import EmailClientError
    fallidos, seguidos = [], 0
    for i in range(0, len(contact_ids), tamano):
        bloque = contact_ids[i:i + tamano]
        try:
            client.suscribir_contactos(bloque, lista_id)
            seguidos = 0
        except EmailClientError as exc:
            if "invalid_max_elements" in str(exc) and len(bloque) > 1:
                logger.warning(f"⚠️ La API no acepta {len(bloque)} contactos por suscripción: se parten en dos.")
                fallidos += suscribir_en_bloques(client, bloque, lista_id, max(1, len(bloque) // 2))
            elif tipo_error(exc) in ("conexion", "limite"):
                seguidos += 1
                if seguidos >= BLOQUES_FALLIDOS_SEGUIDOS:
                    raise
                logger.warning(f"⚠️ No se pudieron agregar {len(bloque)} contacto(s) a la lista de envío "
                               f"({exc}): quedan por fuera y se sigue con los demás.")
                fallidos += bloque
            else:
                raise
        if al_avanzar:
            al_avanzar(len(bloque))
    return fallidos


def _cargar_contactos(client, filas: List[Dict], email_column: str, mapeo: Dict[str, int],
                      directorio: Optional[Dict[str, int]], fijos: Dict[int, str], hilos: int,
                      al_avanzar: Optional[Callable[[int, int], None]] = None):
    """
    Carga los contactos de las filas en la plataforma, `hilos` a la vez (cada
    contacto es un llamado). Devuelve (ids, filas cargadas, errores), con ids y
    filas en el mismo orden. al_avanzar(hechos, con_error) con cada contacto
    (la barra de avance se mueve de a uno).
    """
    ids, cargadas, errores = [], [], []
    with ThreadPoolExecutor(max_workers=hilos) as ejecutor:
        futuros = {}
        for row in filas:
            email = str(row.get(email_column) or "").strip()
            futuros[ejecutor.submit(_cargar_contacto, client, email, row, mapeo, directorio, fijos)] = (email, row)
        for hechos, futuro in enumerate(as_completed(futuros), 1):
            email, row = futuros[futuro]
            try:
                ids.append(futuro.result())
                cargadas.append(row)
            except Exception as exc:
                errores.append({"email": enmascarar_email(email), "error": str(exc)})
                logger.warning(f"⚠️ No se pudo cargar el contacto {enmascarar_email(email)}: {exc}")
            if al_avanzar:
                al_avanzar(hechos, len(errores))
    return ids, cargadas, errores


def _cargar_contacto(client, email: str, row: Dict, mapeo: Dict[str, int],
                     directorio: Optional[Dict[str, int]], fijos: Optional[Dict[int, str]] = None) -> int:
    """
    Deja el contacto en la cuenta con los datos de esta fila y devuelve su id.
    Si ya existe se actualizan sus campos (contacts/edit): un llamado, y no se
    pierde su historial ni si se dio de baja. Si es nuevo se crea.
    fijos: campos con el mismo valor para todos (los IDs asignados, campos_ids).
    """
    fijos = fijos or {}
    contact_id = (directorio or {}).get(email.lower())
    if not contact_id:
        resultado = client.crear_contacto(email, {**campos_de_fila(row, mapeo), **fijos})
        if not resultado.get("success"):
            raise EmailServiceError(str(resultado.get("error", "Error creando contacto")))
        contact_id = resultado.get("data", {}).get("id")
        if contact_id:
            return contact_id
        if not resultado.get("ya_existe"):
            raise EmailServiceError("No se obtuvo ID del contacto")
        # Ya existía (no estaba en el directorio): se busca para actualizarlo.
        encontrados = client.obtener_contactos(email=email).get("data", {}).get("data", [])
        exacto = [c for c in encontrados if str(c.get("email") or "").strip().lower() == email.lower()]
        if not (exacto or encontrados):
            raise EmailServiceError("Contacto existente no encontrado")
        contact_id = (exacto or encontrados)[0]["id"]
    campos = {**campos_de_fila(row, mapeo, con_vacios=True), **fijos}
    if campos:
        client.editar_contacto(contact_id, campos)
    return contact_id


def _crear_campana(client, datos: Dict, lista_id) -> int:
    """
    Crea la campaña y devuelve su ID. Si la API no responde a tiempo, la
    campaña pudo quedar creada: se busca por nombre y por la lista de este
    envío para no dejarla en borrador.
    """
    try:
        resultado = client.crear_campana(datos)
    except EmailTimeoutError as exc:
        logger.warning(f"⚠️ {exc}. Se busca si la campaña quedó creada.")
        time.sleep(5)
        encontrada = client.buscar_campana_por_nombre(datos["name"])
        if encontrada:
            detalle = client.detalle_campana(encontrada["id"]).get("data", {})
            if lista_id in [m.get("id") for m in detalle.get("maillists") or []]:
                logger.info(f"✅ La campaña sí quedó creada: ID {encontrada['id']}")
                return encontrada["id"]
        raise marcar_claro(EmailServiceError(
            "La API de email no respondió a tiempo y la campaña no quedó creada: no se envió nada. "
            "Intente de nuevo en unos minutos.")) from exc
    if not resultado.get("success") or not resultado.get("data", {}).get("id"):
        raise EmailServiceError("No se pudo crear la campaña")
    return resultado["data"]["id"]


def _leer_estado_campana(client, campana_id) -> Dict:
    """Detalle de la campaña en la plataforma, o {} si la API no respondió (NotFound: EmailServiceError)."""
    from services.email_client import EmailClientError
    try:
        return client.detalle_campana(campana_id).get("data", {}) or {}
    except EmailClientError as exc:
        if "NotFound" in str(exc):
            raise EmailServiceError(
                f"La campaña {campana_id} no existe en la cuenta de email configurada: revise "
                f"email.api_key en config.json. No se envió nada.") from exc
        logger.warning(f"⚠️ No se pudo leer el estado de la campaña {campana_id}: {exc}")
        return {}


def texto_estado_campana(status) -> str:
    """'pausada (Paused)', 'enviada (Completed)'… (ESTADOS_CAMPANA), o el estado tal cual."""
    return ESTADOS_CAMPANA.get(str(status or "").lower(), f"en estado {status}")


def creditos_email(client) -> Optional[int]:
    """Créditos disponibles de la cuenta de email (uno por email), o None si no se pudieron leer."""
    try:
        creditos = client.suscripcion().get("Credits")
        return int(creditos) if creditos is not None else None
    except Exception as exc:
        logger.warning(f"⚠️ No se pudieron leer los créditos de la cuenta de email: {exc}")
        return None


def error_sin_creditos(creditos: int, necesarios: int, campana_id=None) -> SinCreditosEmail:
    """
    SinCreditosEmail con mensaje claro: antes de cargar contactos (sin campana_id)
    o cuando la plataforma ya dejó la campaña en Paused por falta de créditos.
    """
    if campana_id is None:
        texto = (f"Sin saldo en Envíalo Simple: la cuenta tiene {_miles(creditos)} créditos y este envío necesita "
                 f"{_miles(necesarios)} (1 por email). No se envió nada ni se creó la campaña: recargue créditos "
                 "en Envíalo Simple y vuelva a enviar.")
    else:
        texto = (f"Sin saldo en Envíalo Simple: la cuenta tiene {_miles(creditos)} créditos y este lote necesita "
                 f"{_miles(necesarios)} (1 por email), por eso la plataforma dejó la campaña {campana_id} en "
                 "pausa sin enviar. Recargue créditos y vuelva a enviar desde Valoro; no reanude allá la campaña "
                 "pausada (se duplicaría).")
    return marcar_claro(SinCreditosEmail(texto))


def error_campana_detenida(client, campana_id, status, necesarios: int = 0) -> CampanaDetenidaEmail:
    """
    Por qué la campaña quedó pausada o detenida (ESTADOS_DETENIDA). La API no da
    el motivo, así que se miran los créditos de la cuenta: si no alcanzan, es
    falta de saldo (SinCreditosEmail); si alcanzan, la campaña quedó así por otra
    razón y hay que revisarla en la plataforma.
    """
    creditos = creditos_email(client)
    if creditos is not None and creditos < max(1, necesarios):
        return error_sin_creditos(creditos, necesarios, campana_id)
    saldo = f" (la cuenta tiene {_miles(creditos)} créditos: no es el saldo)" if creditos is not None else ""
    return marcar_claro(CampanaDetenidaEmail(
        f"La plataforma de email dejó la campaña {campana_id} {texto_estado_campana(status)} sin terminarla"
        f"{saldo}: no salió, o salió solo en parte. El envío se detuvo. Revise la campaña en Envíalo Simple "
        "antes de reintentar; si la reanuda allá, no la reintente en Valoro (se duplicaría)."))


def verificar_campana_enviada(client, campana_id, intentos: int = 6, espera: int = 5,
                              incierto: bool = False, necesarios: int = 0) -> Dict:
    """
    Confirma en la cuenta de email que la campaña salió: que exista, que ya no
    esté en borrador (Draft), que termine (de Sending a Completed, hasta
    REVISIONES_FIN_CAMPANA revisiones) sin quedar pausada (ESTADOS_DETENIDA) ni
    pendiente de aprobación, y que tenga destinatarios. La API responde "ok" al
    enviar aunque la campaña no salga, por eso se revisa. incierto: la API no
    contestó al envío (pudo arrancar o no): se espera más y, si no se confirma,
    CampanaDetenidaEmail. necesarios: correos del lote, para saber si una campaña
    pausada fue por falta de créditos (error_campana_detenida).
    Lanza EmailServiceError si no salió. Devuelve {"status", "recipients_count"}.
    """
    if incierto:
        intentos, espera = REVISIONES_ESTADO_INCIERTO, ESPERA_ESTADO_INCIERTO
    detalle = {}
    for intento in range(intentos):
        detalle = _leer_estado_campana(client, campana_id) or detalle
        if detalle.get("status") and detalle["status"] != "Draft":
            break
        if intento < intentos - 1:
            time.sleep(espera)
    # Arrancó: se espera a que termine (Completed) o a que la plataforma la pause.
    for _ in range(REVISIONES_FIN_CAMPANA):
        if detalle.get("status") != "Sending":
            break
        time.sleep(ESPERA_FIN_CAMPANA)
        detalle = _leer_estado_campana(client, campana_id) or detalle
    status = detalle.get("status") or "desconocido"
    destinatarios = int(detalle.get("recipients_count") or 0)
    logger.info(f"📧 Campaña {campana_id}: estado {status}, {destinatarios} destinatarios")
    if status in ESTADOS_DETENIDA:
        raise error_campana_detenida(client, campana_id, status, necesarios)
    if status.lower() == "pendingforapproval":
        raise marcar_claro(CampanaDetenidaEmail(
            f"La campaña {campana_id} quedó pendiente de aprobación (PendingForApproval) en Envíalo Simple: "
            "sale cuando la plataforma la apruebe. No se registró como enviada y el envío se detuvo; revise "
            "allá antes de reintentar, para no duplicar."))
    if status == "Sending":
        logger.warning(f"⚠️ Campaña {campana_id}: sigue en Sending después de "
                       f"{REVISIONES_FIN_CAMPANA * ESPERA_FIN_CAMPANA // 60} min; se da por enviada.")
    if status == "Draft" and incierto:
        raise marcar_claro(CampanaDetenidaEmail(
            f"La API de email no contestó al enviar la campaña {campana_id} y sigue en borrador (Draft): "
            "puede arrancar más tarde. El envío se detuvo: revise la campaña en la plataforma antes de "
            "reintentar, para no duplicar."))
    if status == "Draft":
        raise EmailServiceError(
            f"La campaña {campana_id} quedó en borrador (Draft) en la plataforma de email: no se envió. "
            "Revísela allá o intente de nuevo.")
    if status == "desconocido":
        raise marcar_claro(CampanaDetenidaEmail(
            f"No se pudo confirmar que la campaña {campana_id} salió (la API de email no respondió). "
            "Revise en la plataforma antes de reintentar, para no duplicar."))
    if not destinatarios and status == "Completed":
        raise EmailServiceError(f"La campaña {campana_id} terminó (Completed) sin destinatarios: no llegó a nadie.")
    return {"status": status, "recipients_count": destinatarios}


ZONA_COLOMBIA = timezone(timedelta(hours=-5))


def _revisar_horario_envio(campana: str, dia_inicio=None) -> None:
    """
    FueraDeHorarioEmail (mensaje claro) si ahora está fuera del horario de envío
    (Parámetros generales) o si el envío empezó otro día (dia_inicio): el 02/12/2026
    el equipo se suspendió a las 16:44 a mitad de un envío y al despertar, el 03/12
    a las 08:04, la app siguió con el lote 2 como si nada.
    """
    from general_params import get_horario_envio
    from services.sms_horarios import MARGEN_FIN_ENVIO_MIN, fuera_de_horario
    ahora = datetime.now(ZONA_COLOMBIA)
    if dia_inicio and ahora.date() != dia_inicio:
        aviso = (f"El envío empezó el {dia_inicio:%d/%m/%Y} y no terminó ese día (el equipo se suspendió o "
                 f"se demoró): no se sigue hoy. Revise qué salió y vuelva a enviarlo si todavía aplica.")
    else:
        aviso = fuera_de_horario(ahora, *get_horario_envio(), margen_min=MARGEN_FIN_ENVIO_MIN)
    if aviso:
        logger.warning(f"⛔ Email de la campaña '{campana}' no enviado: {aviso}")
        raise marcar_claro(FueraDeHorarioEmail(aviso))


def enviar_campana_email(client_bq, rows: List[Dict], plantilla: str, asunto: str, campana: str,
                         usuario: str, reply_email: str, confirmar_reenvio: bool,
                         email_config: Dict, email_client=None,
                         progreso: Optional[Callable[[Dict], None]] = None,
                         id_mensaje: str = "", id_campana: str = "") -> Dict:
    """
    Envía una campaña de email a las filas dadas: filtros (lista negra y
    duplicados del día), validación de variables y, por lotes de
    tamano_lote(email_config) correos, contactos, lista, campaña, envío y
    EmailLog. Cada lote es su propia campaña en la plataforma: si uno falla por
    la conexión se sigue con los demás, y el resultado dice cuáles no salieron
    (lotes_fallidos). Lanza EmailServiceError (o ErrorListaNegraEmail,
    FueraDeHorarioEmail…) si no salió ningún lote.
    progreso(avance) recibe el avance para la barra de /config-email y la
    actividad en vivo: etapa, lote, lotes, porcentaje (0-100), texto, enviados.
    id_mensaje / id_campana (de la plantilla o la pantalla) reemplazan los de la
    consulta: van a los campos Id Mensaje / Id Campaña de cada contacto (salen
    en el reporte de la plataforma) y a EmailLog. Vacíos: quedan los de la consulta.
    """
    from services.email_client import EmailClient

    _revisar_horario_envio(campana)
    dia_inicio = datetime.now(ZONA_COLOMBIA).date()
    api_key = email_config.get("api_key", "")
    from_email = email_config.get("from_email", "")
    if not api_key:
        raise EmailServiceError("Configure email.api_key en config.json")
    if not from_email:
        raise EmailServiceError("Configure email.from_email en config.json")
    if not plantilla:
        raise EmailServiceError("La plantilla (HTML) es obligatoria.")
    problema = problema_contenido_email(plantilla)
    if problema:
        raise marcar_claro(EmailServiceError(problema))

    # Antes de los filtros: los señuelos copian la fila de un cliente y llevan los mismos IDs.
    rows = [poner_ids(r, id_mensaje, id_campana) for r in rows]
    filtro = filtrar_destinatarios(client_bq, rows, confirmar_reenvio, senuelos_email(email_config))
    destinatarios, email_column = filtro["rows"], filtro["email_column"]
    if not destinatarios:
        raise SinDestinatariosEmail(
            f"No hay destinatarios después de los filtros (lista negra: {filtro['blacklist']}, "
            f"duplicados de hoy: {filtro['duplicados']}, inválidos: {filtro['invalidos']}).")

    validacion = validar_variables_plantilla(destinatarios, plantilla, asunto)
    if not validacion["valido"]:
        raise EmailServiceError(validacion["error"])

    client = email_client or EmailClient(api_key)
    # Sin créditos la plataforma no da error: deja la campaña en Paused sin enviar. Se
    # revisa antes de cargar contactos (lo que más tarda) y de crear campañas. Si los
    # créditos no se pueden leer, se sigue (y error_campana_detenida dirá la causa).
    creditos = creditos_email(client)
    if creditos is not None and creditos < len(destinatarios):
        logger.warning(f"⛔ Email de la campaña '{campana}' no enviado: {creditos} créditos en la cuenta "
                       f"para {len(destinatarios)} correos.")
        raise error_sin_creditos(creditos, len(destinatarios))
    campos_api = client.obtener_campos_personalizados()
    if not campos_api.get("success"):
        raise EmailServiceError("No se pudieron obtener los campos personalizados de la cuenta de email.")
    mapeo = construir_mapeo_campos(email_config, campos_api.get("data", []))
    sin_campo = variables_sin_campo(plantilla, asunto, mapeo)
    if sin_campo:
        raise EmailServiceError(
            f"Estas variables no tienen campo personalizado en la cuenta de email y saldrían "
            f"como texto: {', '.join(sin_campo)}. Créalas en la cuenta o quítalas de la plantilla.")
    fijos = campos_ids(mapeo, id_mensaje, id_campana)

    # Lotes parejos de clientes; los señuelos (al final de destinatarios) van en
    # el primero: confirman temprano que el envío está saliendo.
    n_senuelos = filtro.get("senuelos") or 0
    lotes = partir_en_lotes(destinatarios[:len(destinatarios) - n_senuelos], tamano_lote(email_config))
    lotes[0] = lotes[0] + destinatarios[len(destinatarios) - n_senuelos:]
    total = len(destinatarios)
    hilos = max(1, min(int(email_config.get("max_workers") or HILOS_CONTACTOS), 10))
    previos, n_enviados = 0, 0  # correos de los lotes ya terminados / que sí salieron

    def avisar(etapa: str, texto: str, numero: int = 0, lote: int = 0, **pasos) -> None:
        """Avance para quien llama (barra y actividad en vivo). Un error aquí nunca frena el envío."""
        if not progreso:
            return
        prefijo = f"Lote {numero} de {len(lotes)} · " if numero and len(lotes) > 1 else ""
        try:
            progreso({"etapa": etapa, "lote": numero, "lotes": len(lotes), "total": total,
                      "enviados": n_enviados, "texto": prefijo + texto,
                      "porcentaje": porcentaje_envio(previos, lote, total, **pasos)})
        except Exception:
            logger.exception("No se pudo informar el avance del envío de email")

    # Contactos: se lee una vez el directorio de la cuenta (si sale más barato que
    # buscarlos de a uno) y cada contacto es un solo llamado, varios a la vez.
    avisar("preparando", "revisando qué contactos ya están en la plataforma de email…")
    try:
        directorio = directorio_contactos(client, hilos, max_paginas=max(1, total // 2))
    except Exception as exc:
        logger.warning(f"⚠️ No se pudo leer el directorio de contactos ({exc}): se buscan de a uno.")
        directorio = None

    nombre_base = campana or f"Email {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    datos_base = {
        "subject": traducir_a_member(asunto, mapeo) if asunto else "Sin asunto",
        "fromAlias": email_config.get("from_alias") or "Valoro",
        "fromEmail": from_email,
        "replyEmail": reply_email or from_email,
        "content": traducir_a_member(plantilla, mapeo),
    }

    def enviar_lote(numero: int, filas: List[Dict]) -> Dict:
        """Un lote: su lista, sus contactos, su campaña y su EmailLog."""
        n = len(filas)
        etiqueta = f"lote {numero}/{len(lotes)}: " if len(lotes) > 1 else ""
        _revisar_horario_envio(campana, dia_inicio)
        # El nombre lleva un sufijo al azar: dos envíos en el mismo segundo (p. ej. dos
        # programaciones del mismo turno) chocaban con 'is_used'.
        lista = client.crear_lista(f"API_Email_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6]}")
        if not lista.get("success"):
            raise EmailServiceError("No se pudo crear la lista de contactos")
        lista_id = lista["data"]["id"]

        inicio = time.time()
        avisar("contactos", f"cargando contactos: 0 de {_miles(n)}", numero, n)

        def al_cargar(hechos, con_error):
            avisar("contactos", f"cargando contactos: {_miles(hechos)} de {_miles(n)}"
                   + (f" · {_miles(con_error)} con error" if con_error else ""), numero, n, contactos=hechos)

        ids, cargadas, errores_lote = _cargar_contactos(client, filas, email_column, mapeo, directorio,
                                                        fijos, hilos, al_cargar)
        logger.info(f"📧 {etiqueta}Contactos: {len(ids)} de {n} cargados en {time.time() - inicio:.0f} s "
                    f"({len(errores_lote)} con error, {hilos} a la vez, "
                    f"directorio: {'sí' if directorio is not None else 'no'})")
        if not ids:
            raise EmailServiceError(
                "No se pudo cargar ningún contacto en la plataforma de email"
                + (f": {errores_lote[0]['error']}" if errores_lote else "."))

        en_lista = 0

        def al_suscribir(cuantos):
            nonlocal en_lista
            en_lista += cuantos
            avisar("lista", f"armando la lista de envío: {_miles(en_lista)} de {_miles(len(ids))}",
                   numero, n, contactos=n, en_lista=en_lista * n // len(ids))

        fuera = set(suscribir_en_bloques(client, ids, lista_id, al_avanzar=al_suscribir))
        if fuera:
            quedan = []
            for contact_id, row in zip(ids, cargadas):
                if contact_id in fuera:
                    errores_lote.append({"email": enmascarar_email(str(row.get(email_column) or "")),
                                         "error": "No se pudo agregar a la lista de envío: la plataforma de "
                                                  "email cortó la conexión."})
                else:
                    quedan.append(row)
            cargadas = quedan
            logger.warning(f"⚠️ {etiqueta}{len(fuera)} contacto(s) no quedaron en la lista de envío: no les llega.")
            if not cargadas:
                raise EmailServiceError("No se pudo agregar ningún contacto a la lista de envío.")

        avisar("campana", "creando y enviando la campaña…", numero, n, contactos=n, en_lista=n)
        nombre = nombre_base + (f" · lote {numero}/{len(lotes)}" if len(lotes) > 1 else "")
        # Otra vez justo antes de crear y enviar la campaña: cargar contactos tarda, y
        # si el equipo se suspendió a mitad, al despertar no sale fuera de horario.
        _revisar_horario_envio(campana, dia_inicio)
        campana_id = _crear_campana(client, {"name": nombre, **datos_base, "mailListsIds": [lista_id]}, lista_id)
        avisar("campana", f"campaña {campana_id} creada: esperando que la plataforma la envíe "
                          f"(puede tardar unos minutos)…", numero, n, contactos=n, en_lista=n)
        incierto = False
        try:
            if not client.enviar_campana(campana_id, send_now=1).get("success"):
                raise EmailServiceError("No se pudo enviar la campaña")
        except EmailTimeoutError as exc:
            # Pudo salir igual: lo dice el estado de la campaña (abajo). Nunca se repite el envío.
            logger.warning(f"⚠️ {exc}. Se revisa el estado de la campaña.")
            avisar("campana", f"la plataforma no contestó al enviar la campaña {campana_id}: "
                              f"revisando si salió…", numero, n, contactos=n, en_lista=n)
            incierto = True
        estado = verificar_campana_enviada(client, campana_id, incierto=incierto, necesarios=len(cargadas))

        ahora = datetime.now(timezone.utc).isoformat()
        primera = cargadas[0]
        asunto_ejemplo = construir_contenido(primera, asunto) if asunto else "Sin asunto"
        contenido_ejemplo = construir_contenido(primera, plantilla)[:1000]
        guardar_email_log(client_bq, [{
            "id": str(uuid4()),
            "email": str(row.get(email_column) or "").strip(),
            "asunto": asunto_ejemplo,
            "contenido": contenido_ejemplo,
            "campana_id": str(campana_id),
            "campana_nombre": campana or "",
            "fecha_envio": ahora,
            "resultado": "enviado",
            "bulk_id": str(campana_id),
            "error": "",
            "campana": campana or "",
            "usuario": usuario or "",
            "fecha_creacion": ahora,
            "fecha_actualizacion": ahora,
            "id_mensaje": id_de_fila(row, COLUMNA_ID_MENSAJE),
            "id_campana": id_de_fila(row, COLUMNA_ID_CAMPANA),
        } for row in cargadas])
        return {"lote": numero, "campana_id": campana_id, "nombre": nombre, "estado": estado["status"],
                "destinatarios": estado["recipients_count"], "enviados": len(cargadas), "errores": errores_lote}

    campanas, errores, lotes_fallidos = [], [], []
    primer_error, seguidos = None, 0
    for numero, filas in enumerate(lotes, 1):
        try:
            hecho = enviar_lote(numero, filas)
        except Exception as exc:
            motivo = explicar_error(exc, "la plataforma de email")
            logger.exception(f"❌ Email '{campana}': el lote {numero} de {len(lotes)} ({len(filas)} correos) "
                             f"no salió: {exc}")
            primer_error = primer_error or exc
            seguidos += 1
            previos += len(filas)
            lotes_fallidos.append({"lote": numero, "correos": len(filas), "error": motivo})
            # Se sigue con el siguiente lote solo si fue la conexión o el límite de la
            # API (suele ser momentáneo) y no van LOTES_FALLIDOS_SEGUIDOS seguidos. Un
            # error de datos o de la cuenta en el primer lote sería igual en todos. Una
            # campaña pausada o sin confirmar (CampanaDetenidaEmail) detiene todo.
            fuera_de_horario = isinstance(exc, FueraDeHorarioEmail)
            detener = (fuera_de_horario or isinstance(exc, CampanaDetenidaEmail)
                       or seguidos >= LOTES_FALLIDOS_SEGUIDOS
                       or (not campanas and tipo_error(exc) not in ("conexion", "limite")))
            if detener or numero == len(lotes):
                for siguiente in range(numero + 1, len(lotes) + 1):
                    lotes_fallidos.append({
                        "lote": siguiente, "correos": len(lotes[siguiente - 1]),
                        "error": f"No se intentó: {motivo}" if fuera_de_horario else
                                 f"No se intentó: el envío se detuvo por el error del lote {numero}."})
                avisar("lote_fallido", f"no salió: {motivo}", numero)
                break
            avisar("lote_fallido", f"no salió: {motivo} Se sigue con el siguiente lote en "
                                   f"{PAUSA_TRAS_LOTE_FALLIDO} s.", numero)
            time.sleep(PAUSA_TRAS_LOTE_FALLIDO)
            continue
        campanas.append({k: v for k, v in hecho.items() if k != "errores"})
        errores += hecho["errores"]
        n_enviados += hecho["enviados"]
        previos += len(filas)
        seguidos = 0
        avisar("lote_listo", f"enviado a {_miles(hecho['enviados'])} correos (campaña {hecho['campana_id']})", numero)

    if not campanas:
        raise primer_error

    return {
        "campana_id": campanas[0]["campana_id"],
        "estado_campana": campanas[0]["estado"],
        "destinatarios_campana": sum(c["destinatarios"] for c in campanas),
        "campanas": campanas,
        "lotes": len(lotes),
        "lotes_fallidos": lotes_fallidos,
        "no_enviados": sum(f["correos"] for f in lotes_fallidos),
        "enviados": n_enviados,
        "fallidos": len(errores),
        "errores": errores[:10],
        "blacklist_excluidos": filtro["blacklist"],
        "duplicados_excluidos": filtro["duplicados"],
        "invalidos": filtro["invalidos"],
    }


# ==================== PLANTILLAS GUARDADAS ====================

def variables_de_plantilla(html: str, asunto: str = "") -> List[str]:
    """Variables {{...}} del asunto y el HTML, sin repetir y en orden de aparición."""
    vistas, resultado = set(), []
    for var in re.findall(r"{{\s*([^{}]+?)\s*}}", f"{asunto or ''} {html or ''}"):
        clave = var.strip().lower()
        if clave not in vistas:
            vistas.add(clave)
            resultado.append(var.strip())
    return resultado


def errores_plantilla(nombre: str, asunto: str, html: str) -> List[str]:
    """Problemas de una plantilla antes de guardarla."""
    errores = []
    if not (nombre or "").strip():
        errores.append("El nombre es obligatorio.")
    elif len(nombre.strip()) > 120:
        errores.append("El nombre tiene más de 120 caracteres.")
    if not (html or "").strip():
        errores.append("El HTML no puede estar vacío.")
    if len(asunto or "") > 255:
        errores.append("El asunto tiene más de 255 caracteres.")
    for campo, texto in (("asunto", asunto), ("HTML", html)):
        sin_variables = re.sub(r"{{\s*[^{}]+?\s*}}", "", texto or "")
        if "{{" in sin_variables or "}}" in sin_variables:
            errores.append(f"El {campo} tiene una variable mal cerrada: cada {{{{ debe tener su }}}}.")
    problema = problema_contenido_email(html)
    if problema:
        errores.append(problema)
    return errores


def nombre_libre(base: str, existentes, sufijo: str) -> str:
    """
    Primer nombre libre: "<base> <sufijo>2", "... 3"... (sufijo "v" -> "<base> v2";
    sufijo "copia " -> "<base> copia 2"). Quita una versión vieja del final de base.
    """
    usados = {str(n).strip().lower() for n in existentes}
    base = re.sub(r"\s+v\d+$", "", base.strip()) if sufijo == "v" else base.strip()
    if sufijo.strip() == "copia" and f"{base} copia".lower() not in usados:
        return f"{base} copia"  # la primera copia va sin número
    n = 2
    while f"{base} {sufijo}{n}".lower() in usados:
        n += 1
    return f"{base} {sufijo}{n}"
