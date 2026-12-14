
import hashlib
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from uuid import uuid4
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ConnectTimeoutError
from urllib3.util.retry import Retry

from datos_personales import enmascarar_email

logger = logging.getLogger(__name__)

BASE_URL = "https://api.esmsv.com/v1"
# La API a veces tarda más de 30 s en crear o enviar una campaña: con menos
# espera la campaña quedaba creada en borrador y nunca salía.
TIMEOUT_CAMPANA = 120
# campaign/send no se repite nunca (duplicaría), así que se espera su respuesta
# todo lo que haga falta. El 01/12/2026 respondía en 20 s; el 02/12/2026 tardaba
# unos 3 minutos con lotes de 4.500 correos: la app dejaba de esperar a los 120 s
# y las 4 campañas (364-367) quedaron en Paused en la plataforma, sin salir.
TIMEOUT_ENVIO_CAMPANA = 600
# A veces la API no acepta la conexión y Windows tarda 21 s en rendirse: con 6 s
# y reintentos un corte cuesta unos segundos y el contacto no se pierde. Solo se
# reintenta al conectar (la petición no salió: no se duplica nada).
TIMEOUT_CONEXION = 6
TIMEOUT_RESPUESTA = 30
REINTENTOS_CONEXION = 4
# Consultas de solo lectura (campos, contactos, campañas): también se reintentan
# si la respuesta tarda o se corta, porque repetir una lectura no cambia nada en
# la cuenta. El 22/10/2026 una sola demora de customfields/getall (más de 30 s)
# tumbó un email programado y dejó la recurrente en error.
INTENTOS_LECTURA = 3
ESPERAS_LECTURA = (2, 5)  # segundos antes del 2.º y del 3.er intento
# La API (Apache) cierra a los 5 s las conexiones que nadie usa (medido el
# 03/11/2026). Una petición que sale justo cuando la está cerrando se pierde sin
# respuesta (RemoteDisconnected): el 27/10, 30/10 y 03/11/2026 el turno de las
# 10:00 de MOM6 falló así en contacts/suscribe, que sale por la conexión que
# queda quieta mientras los contactos se cargan por otras, y las tres veces la
# carga tardó unos 5 s. Una conexión quieta más de 3 s no se reusa: se abre otra.
CONEXION_QUIETA_MAXIMA = 3
# contacts/suscribe solo agrega contactos a la lista (no envía nada): si la
# conexión se corta o tarda se repite con otra conexión, esperando cada vez más.
# El 01/12/2026 (primer envío grande: 27.000 correos) la API cortó la conexión
# (ConnectionResetError 10054) en los 3 intentos de un bloque, con 2 s entre
# ellos, y el envío completo se canceló: con más espera la API alcanza a reponerse.
INTENTOS_SUSCRIBIR = 5
ESPERAS_SUSCRIBIR = (2, 5, 15, 30)
# contacts/create y contacts/edit también se repiten si la conexión se corta o
# tarda: editar deja los mismos datos, y crear un contacto que sí quedó creado
# responde "ya existe" (el servicio lo busca y lo actualiza). No duplican nada.
# Ese mismo día 848 contactos se perdieron por cortes de conexión sin repetirse.
INTENTOS_CONTACTO = 3
ESPERAS_CONTACTO = (3, 10)

# Campos personalizados: casi nunca cambian. Se guardan los últimos leídos (en
# memoria y en disco, por cuenta) para seguir enviando si la API no los entrega.
ARCHIVO_CAMPOS = Path(__file__).resolve().parent.parent / "email_campos_cache.json"
_campos_memoria = {}


def _cuenta(api_key: str) -> str:
    """Identificador de la cuenta para la caché (nunca se guarda la api_key)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _guardar_campos(api_key: str, campos: List[Dict]) -> None:
    _campos_memoria[_cuenta(api_key)] = (campos, datetime.now().isoformat(timespec="seconds"))
    try:
        ARCHIVO_CAMPOS.write_text(json.dumps({
            "cuenta": _cuenta(api_key), "fecha": datetime.now().isoformat(timespec="seconds"), "campos": campos,
        }, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        logger.warning(f"⚠️ No se pudieron guardar los campos personalizados en {ARCHIVO_CAMPOS.name}: {e}")


def _campos_guardados(api_key: str):
    """(campos, fecha) de los últimos campos leídos de esa cuenta, o (None, None)."""
    cuenta = _cuenta(api_key)
    if cuenta in _campos_memoria:
        return _campos_memoria[cuenta]
    try:
        datos = json.loads(ARCHIVO_CAMPOS.read_text(encoding="utf-8"))
        if datos.get("cuenta") == cuenta and datos.get("campos"):
            return datos["campos"], datos.get("fecha")
    except (OSError, ValueError):
        pass
    return None, None


class EmailClientError(Exception):
    """Error personalizado para el cliente de Email."""
    pass


# Códigos de error de la API que se ven en pantalla: qué pasó y qué hacer.
ERRORES_API = {
    "errorMsg_senderDomainNotVerified": (
        "El dominio del remitente (email.from_email en config.json) no está verificado en esta cuenta de "
        "email. Use un remitente de un dominio verificado en la cuenta (por ejemplo comercial@valoro.com.co) "
        "o verifique el dominio en la plataforma."),
    "errorMsg_campaignNotFound": "La campaña no existe en la cuenta de email configurada (revise email.api_key).",
    # Errores de campaign/send y campaign/checkstatus según la documentación de la API
    # (https://www.envialosimple.com/en-us/api). La falta de créditos no tiene código:
    # la plataforma deja la campaña en Paused (ver email_service.error_sin_creditos).
    "errorMsg_campaignPaused": "La campaña está pausada en la plataforma de email.",
    "errorMsg_campaignStopped": "La campaña está detenida en la plataforma de email.",
    "errorMsg_campaignSending": "La campaña ya se está enviando o está programada.",
    "errorMsg_campaignPendingForApproval": "La campaña está pendiente de aprobación en la plataforma de email.",
    "errorMsg_campaignCompleted": "La campaña ya se envió.",
    "errorMsg_campaignIntegrityFail-subject": "La campaña no tiene asunto.",
    "errorMsg_campaignIntegrityFail-replyTo": "La campaña no tiene correo de respuesta (reply-to).",
    # fromToName antes que fromTo: el código de uno contiene al otro.
    "errorMsg_campaignIntegrityFail-fromToName": "La campaña no tiene nombre de remitente (email.from_alias).",
    "errorMsg_campaignIntegrityFail-fromTo": "La campaña no tiene remitente (email.from_email en config.json).",
    "errorMsg_campaignIntegrityFail-content": "La campaña no tiene contenido.",
    "errorMsg_noListNoSegmentSelected": "La campaña no tiene lista de contactos.",
    "errorMsg_noContactsInMailLists": "La lista de la campaña no tiene contactos.",
    "errorMsg_invalidMaillistsSelected": "La lista de la campaña no existe en la cuenta de email.",
    "errorMsg_maxSimultaneousCampaignLimitExceeded": (
        "La cuenta de email llegó al máximo de campañas enviándose a la vez: espere a que terminen."),
    "errorMsg_contactListFilter": "La cuenta de email no tiene permiso para enviar campañas.",
    "errorMsg_spamRateErrorThreshold": (
        "La campaña no pasó el control de SPAM de la plataforma de email: revise el asunto y el contenido."),
}


def _error_api(codigo) -> str:
    """Texto del error de la API: la explicación si se conoce el código, si no el código tal cual."""
    for clave, texto in ERRORES_API.items():
        if clave in str(codigo):
            return f"{texto} ({clave})"
    return str(codigo)


class EmailTimeoutError(EmailClientError):
    """
    La API recibió la petición y no dio una respuesta clara (tardó, cortó la
    conexión o falló el servidor): la operación pudo quedar hecha o no. Quien
    llama revisa cómo quedó (la campaña existe, salió...) antes de decidir.
    """


def _peticion_no_salio(e: Exception) -> bool:
    """
    True si la petición no llegó a la API (no se pudo conectar): darla por
    fallida no deja nada hecho. Cualquier otro error de red (la respuesta tardó o
    la conexión se cortó esperándola) deja la duda: la API pudo hacerla.
    Con los reintentos de conexión de la sesión (Retry con read=0) una respuesta
    que tarda no llega como Timeout sino como ConnectionError(MaxRetryError(
    ReadTimeoutError)): el 02/12/2026 por eso nunca se revisó si las campañas
    habían salido y cada lote se dio por perdido.
    """
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return True
    razon = e.args[0] if e.args else None
    razon = getattr(razon, "reason", razon)  # MaxRetryError -> su causa
    return isinstance(razon, ConnectTimeoutError)  # NewConnectionError también lo es


class EmailClient:
    """Cliente para interactuar con la API de Email Marketing."""

    def __init__(self, api_key: str):
        if not api_key:
            raise EmailClientError("API Key de Email Marketing es requerida.")
        
        self.api_key = api_key
        self._hilo = threading.local()

    @property
    def session(self) -> requests.Session:
        """
        Sesión HTTP de este hilo (los contactos se cargan en paralelo y una
        sesión no se comparte entre hilos), con reintentos de conexión. Si la
        última petición del hilo fue hace más de CONEXION_QUIETA_MAXIMA, se
        sueltan sus conexiones abiertas: la API ya pudo cerrarlas.
        """
        sesion = getattr(self._hilo, "sesion", None)
        ahora = time.monotonic()
        if sesion is not None and ahora - self._hilo.ultimo_uso > CONEXION_QUIETA_MAXIMA:
            sesion.close()  # la sesión sigue sirviendo: la próxima petición abre una conexión nueva
        self._hilo.ultimo_uso = ahora
        if sesion is None:
            sesion = requests.Session()
            sesion.headers.update({
                "Authorization": self.api_key,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json"
            })
            reintentos = Retry(total=REINTENTOS_CONEXION, connect=REINTENTOS_CONEXION, read=0, status=0,
                               other=0, backoff_factor=1, allowed_methods=None, raise_on_status=False)
            sesion.mount("https://", HTTPAdapter(max_retries=reintentos))
            self._hilo.sesion = sesion
        return sesion

    def _repetible(self, metodo: str, url: str, intentos: int, esperas, **kwargs) -> requests.Response:
        """
        Petición que se puede repetir sin duplicar nada (lecturas, cargar o
        suscribir contactos): si la respuesta tarda o la conexión se corta se
        repite con una conexión nueva, esperando esperas[0], esperas[1]... Crear
        o enviar campañas no pasan por aquí: repetirlas podría duplicar.
        """
        kwargs.setdefault("timeout", (TIMEOUT_CONEXION, TIMEOUT_RESPUESTA))
        for intento in range(intentos):
            try:
                return self.session.request(metodo, url, **kwargs)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if intento == intentos - 1:
                    raise
                espera = esperas[min(intento, len(esperas) - 1)]
                logger.warning(f"⚠️ La API de email no respondió ({url.split('/v1/', 1)[-1]}, {type(e).__name__}): "
                               f"intento {intento + 2} de {intentos} en {espera} s con otra conexión")
                self.session.close()  # la sesión sigue sirviendo: la próxima petición abre una conexión nueva
                time.sleep(espera)

    def _leer(self, metodo: str, url: str, **kwargs) -> requests.Response:
        """Petición de solo lectura, con reintentos (INTENTOS_LECTURA)."""
        return self._repetible(metodo, url, INTENTOS_LECTURA, ESPERAS_LECTURA, **kwargs)

    # ==================================================
    # 💳 CUENTA
    # ==================================================

    def suscripcion(self) -> Dict:
        """
        Plan y saldo de la cuenta (GET /v1/administrator/profile → data.subscription):
        {"Type": "Prepaid", "Credits": 0} o, en plan mensual, también Quota,
        TermBegin y TermEnd. Credits = créditos disponibles (uno por email). El
        resto del perfil (nombre, correo del administrador) no se devuelve.
        Sin créditos la plataforma deja las campañas en Paused sin enviar: así
        quedaron la 364 a la 371 (2 y 3/12/2026), con la cuenta prepago en 0.
        """
        url = f"{BASE_URL}/administrator/profile"
        try:
            resp = self._leer("GET", url, timeout=(TIMEOUT_CONEXION, 20))
            result = resp.json()
            if result.get("status") == "ok":
                return (result.get("data") or {}).get("subscription") or {}
            raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    # ==================================================
    # 📋 CONTACTOS
    # ==================================================

    def crear_contacto(self, email: str, campos_personalizados: Optional[Dict[int, str]] = None) -> Dict:
       
        url = f"{BASE_URL}/contacts/create"
        data = {"email": email}

        if campos_personalizados:
            for field_id, value in campos_personalizados.items():
                data[f"customFields[{field_id}]"] = value
        
        try:
            resp = self._repetible("POST", url, INTENTOS_CONTACTO, ESPERAS_CONTACTO, data=data)
            result = resp.json()

            if result.get("status") == "ok":
                logger.debug(f"✅ Contacto creado: {enmascarar_email(email)}")
                return {"success": True, "data": result.get("data", {})}
            elif result.get("status") == "error":
                if result.get("code") == "errorMsg_contactAlreadyExist":
                    logger.debug(f"Contacto ya existe: {enmascarar_email(email)}")
                    return {"success": True, "data": {"email": email}, "ya_existe": True}
                raise EmailClientError(_error_api(result.get("code", "Error desconocido")))
            return {"success": False, "error": result}
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")
        except EmailClientError:
            raise
        except Exception as e:
            raise EmailClientError(f"Error inesperado: {e}")

    def obtener_contactos(self, email: Optional[str] = None, list_id: Optional[int] = None,
                          limit: int = 100, page: int = 1) -> Dict:
        """
        Obtiene colección de contactos.
        POST /v1/contacts/getall
        """
        url = f"{BASE_URL}/contacts/getall"
        data = {"limit": limit, "page": page}
        
        if email:
            data["email"] = email
        if list_id:
            data["listId"] = list_id

        try:
            resp = self._leer("POST", url, data=data)
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "data": result.get("data", {})}
            raise EmailClientError(_error_api(result.get("code", "Error desconocido")))
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    def editar_contacto(self, contact_id: int, campos_personalizados: Dict[int, str]) -> Dict:
        """
        Actualiza los campos personalizados de un contacto que ya existe, en un
        solo llamado. POST /v1/contacts/edit (id + customFields[N]).
        """
        url = f"{BASE_URL}/contacts/edit"
        data = {"id": contact_id}
        for field_id, value in (campos_personalizados or {}).items():
            data[f"customFields[{field_id}]"] = value

        try:
            resp = self._repetible("POST", url, INTENTOS_CONTACTO, ESPERAS_CONTACTO, data=data)
            result = resp.json()

            if result.get("status") == "ok":
                return {"success": True}
            raise EmailClientError(_error_api(result.get("code", "Error desconocido")))

        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    def eliminar_contactos(self, contact_ids: List[int]) -> Dict:
        """
        Elimina contactos.
        POST /v1/contacts/delete
        """
        url = f"{BASE_URL}/contacts/delete"
        data = {}
        for i, cid in enumerate(contact_ids):
            data[f"contactsIds[{i}]"] = cid
        
        try:
            resp = self.session.post(url, data=data, timeout=(TIMEOUT_CONEXION, TIMEOUT_RESPUESTA))
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "data": result}
            raise EmailClientError(_error_api(result.get("code", "Error desconocido")))
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    # ==================================================
    # 📋 LISTAS DE CONTACTOS
    # ==================================================

    def crear_lista(self, nombre: str, _reintento: bool = False) -> Dict:
        """
        Crea una lista de contactos.
        POST /v1/listscontacts/create
        """
        url = f"{BASE_URL}/listscontacts/create"
        data = {"name": nombre}
        
        try:
            resp = self.session.post(url, data=data, timeout=(TIMEOUT_CONEXION, TIMEOUT_RESPUESTA))
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "data": result.get("data", {})}
            elif result.get("status") == "error":
                codigo = result.get("code") or {}
                nombre_err = codigo.get("name") if isinstance(codigo, dict) else None
                if isinstance(nombre_err, list):
                    nombre_err = nombre_err[0] if nombre_err else None
                if nombre_err == "is_used" and not _reintento:
                    # El nombre ya existe en la cuenta: otro intento con sufijo (la
                    # lista existente no sirve, el envío necesita su id).
                    logger.warning(f"⚠️ Lista ya existe: {nombre}; se crea con otro nombre")
                    return self.crear_lista(f"{nombre}_{uuid4().hex[:6]}", _reintento=True)
                raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
            return {"success": False, "error": result}
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    def suscribir_contactos(self, contact_ids: List[int], list_id: int) -> Dict:
        """
        Suscribe contactos a una lista.
        POST /v1/contacts/suscribe
        Si la conexión se corta (RemoteDisconnected, conexión reiniciada) o
        tarda, se repite (INTENTOS_SUSCRIBIR): no envía nada, solo agrega a la lista.
        """
        url = f"{BASE_URL}/contacts/suscribe"
        data = {"listId": list_id}

        for i, cid in enumerate(contact_ids):
            data[f"contactsIds[{i}]"] = cid

        try:
            resp = self._repetible("POST", url, INTENTOS_SUSCRIBIR, ESPERAS_SUSCRIBIR, data=data,
                                   timeout=(TIMEOUT_CONEXION, 60))
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "data": result}
            raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    # ==================================================
    # 📧 CAMPAÑAS
    # ==================================================

    def crear_campana(self, datos: Dict) -> Dict:
       
        
        url = f"{BASE_URL}/campaign/create"
        data = {}
        
        for key, value in datos.items():
            if isinstance(value, list):
                for i, v in enumerate(value):
                    data[f"{key}[{i}]"] = v
            else:
                data[key] = value
        
        try:
            resp = self.session.post(url, data=data, timeout=(TIMEOUT_CONEXION, TIMEOUT_CAMPANA))
            try:
                result = resp.json()
            except ValueError:
                result = {}

            if result.get("status") == "ok":
                logger.info(f"✅ Campaña creada: ID {result.get('data', {}).get('id')}")
                return {"success": True, "data": result.get("data", {})}
            # 01/12/2026: con una plantilla de 3,4 MB respondió HTTP 500 "Server Error"
            # (sin code) y dejó la campaña a medio crear; antes solo se veía "Error".
            motivo = _error_api(result.get("code") or result.get("message") or "Error")
            logger.error(f"❌ campaign/create respondió HTTP {resp.status_code}: {resp.text[:300]}")
            if resp.status_code >= 500:
                raise EmailClientError(f"La plataforma de email falló al crear la campaña "
                                       f"(HTTP {resp.status_code}: {motivo}).")
            raise EmailClientError(motivo)

        except requests.exceptions.RequestException as e:
            if _peticion_no_salio(e):
                raise EmailClientError(f"Error de red: {e}")
            raise EmailTimeoutError(f"La API de email no respondió a tiempo creando la campaña: {e}")

    def enviar_campana(self, campana_id: int, send_now: int = 1, send_date: Optional[str] = None) -> Dict:

        url = f"{BASE_URL}/campaign/send"
        data = {"id": campana_id, "sendNow": send_now}

        if send_now == 0 and send_date:
            data["sendDate"] = send_date

        inicio = time.monotonic()
        try:
            resp = self.session.post(url, data=data, timeout=(TIMEOUT_CONEXION, TIMEOUT_ENVIO_CAMPANA))
        except requests.exceptions.RequestException as e:
            if _peticion_no_salio(e):
                raise EmailClientError(f"Error de red: {e}")
            raise EmailTimeoutError(f"La API de email no respondió enviando la campaña {campana_id} "
                                    f"(esperó {time.monotonic() - inicio:.0f} s): {e}")
        demora = time.monotonic() - inicio
        try:
            result = resp.json()
        except ValueError:
            result = {}

        if result.get("status") == "ok":
            logger.info(f"✅ Campaña {campana_id}: la API aceptó el envío ({demora:.0f} s)")
            return {"success": True, "data": result.get("data", {})}
        logger.error(f"❌ campaign/send de la campaña {campana_id} respondió HTTP {resp.status_code} "
                     f"en {demora:.0f} s: {resp.text[:300]}")
        if resp.status_code >= 500:
            # El servidor falló a mitad: la campaña pudo arrancar igual (lo dice su estado).
            raise EmailTimeoutError(f"La plataforma de email falló enviando la campaña {campana_id} "
                                    f"(HTTP {resp.status_code}).")
        raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))

    def buscar_campana_por_nombre(self, nombre: str) -> Optional[Dict]:
        """La campaña más reciente con ese nombre exacto (o None)."""
        resultado = self.obtener_campanas(filtro=nombre, limit=20)
        campanas = [c for c in resultado.get("data", {}).get("data", []) if c.get("name") == nombre]
        return max(campanas, key=lambda c: c.get("id") or 0) if campanas else None

    def obtener_campanas(self, filtro: Optional[str] = None, status: Optional[str] = None,
                         limit: int = 100, page: int = 1) -> Dict:
        """
        Obtiene colección de campañas.
        POST /v1/campaign/getAll
        """
        url = f"{BASE_URL}/campaign/getAll"
        data = {"limit": limit, "page": page}
        
        if filtro:
            data["filter"] = filtro
        if status:
            data["status"] = status

        try:
            resp = self._leer("POST", url, data=data)
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "data": result.get("data", {})}
            raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    def detalle_campana(self, campana_id: int) -> Dict:
        """
        Obtiene detalle de una campaña.
        GET /v1/campaign/:campaign_id
        """
        url = f"{BASE_URL}/campaign/{campana_id}"

        try:
            resp = self._leer("GET", url, timeout=(TIMEOUT_CONEXION, 60))
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "data": result.get("data", {})}
            raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    def check_status(self, campana_id: int) -> Dict:
        """
        Chequea si la campaña está lista para enviar.
        POST /v1/campaign/checkstatus
        """
        url = f"{BASE_URL}/campaign/checkstatus"
        data = {"id": campana_id}

        try:
            resp = self._leer("POST", url, data=data)
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "data": result}
            raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    def preview_html(self, campana_id: int, email: Optional[str] = None) -> Dict:
    
        url = f"{BASE_URL}/campaign/preview/html"
        data = {"id": campana_id}
        
        if email:
            data["email"] = email

        try:
            resp = self._leer("POST", url, data=data)
            result = resp.json()
            
            if result.get("status") == "ok":
                return {"success": True, "html": result.get("html", "")}
            raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")

    def obtener_campos_personalizados(self) -> Dict:
        """
        Obtiene todos los campos personalizados.
        POST /v1/customfields/getall
        """
        url = f"{BASE_URL}/customfields/getall"
        data = {"limit": "100"}

        try:
            resp = self._leer("POST", url, data=data)
            result = resp.json()

            if result.get("status") == "ok":
                campos = result.get("data", {}).get("data", [])
                _guardar_campos(self.api_key, campos)
                return {"success": True, "data": campos}
            raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))

        except requests.exceptions.RequestException as e:
            # La API no respondió: los campos casi nunca cambian, se usan los últimos leídos.
            campos, fecha = _campos_guardados(self.api_key)
            if campos:
                logger.warning(f"⚠️ La API de email no entregó los campos personalizados ({type(e).__name__}): "
                               f"se usan los últimos leídos ({fecha}).")
                return {"success": True, "data": campos, "guardados": fecha}
            raise EmailClientError(f"Error de red: {e}")
    def crear_campo_personalizado(self, nombre: str, tipo: str = "Text field") -> Dict:
        """
        Crea un campo personalizado en la plataforma.
        POST /v1/customfields/create
        """
        url = f"{BASE_URL}/customfields/create"
        data = {
            "name": nombre,
            "type": tipo,
            "validation_type": "Do not Apply",
            "value_default": ""
        }
        
        try:
            resp = self.session.post(url, data=data, timeout=(TIMEOUT_CONEXION, TIMEOUT_RESPUESTA))
            result = resp.json()
            
            if result.get("status") == "ok":
                logger.info(f"✅ Campo creado: {nombre}")
                return {"success": True, "data": result.get("data", {})}
            elif result.get("status") == "error":
                if "is_used" in str(result.get("code", "")):
                    logger.warning(f"⚠️ El campo '{nombre}' ya existe")
                    return {"success": True, "ya_existe": True}
                raise EmailClientError(_error_api(result.get("code") or result.get("message") or "Error"))
            return {"success": False, "error": result}
        
        except requests.exceptions.RequestException as e:
            raise EmailClientError(f"Error de red: {e}")
    