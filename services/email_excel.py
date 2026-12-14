"""
Base de email desde Excel (como la de SMS, services/sms_excel.py).

Sin Flask, base de datos ni red: se puede probar con un archivo en memoria.

El Excel trae una fila por cliente con la columna del correo (email, correo,
mail, Correo electrónico…) y las columnas que use la plantilla ({{Nombre}},
{{Valor a pagar}}…), que se comparan como las de la consulta
(services/variables.buscar_columna). No se completa nada desde el intradía:
lo que no venga en el Excel sale vacío.

Los filtros (lista negra, enviados de hoy, correos inválidos, señuelos) y los
IDs los pone el flujo normal de email (enviar_campana_email).
"""

import io
import logging

import pandas as pd

from services.email_service import EMAIL_COLUMNS, EmailServiceError, detectar_columna_email
from services.sms_excel import _texto, _vacio
from services.variables import clave

logger = logging.getLogger(__name__)

# Igual que el máximo de filas que se leen de una consulta (bigquery.fetch_sms_query_rows).
MAX_FILAS = 50000


def leer_excel_email(archivo) -> tuple[list[dict], dict]:
    """
    Lee el Excel (archivo o ruta) y deja cada celda como texto: los números
    enteros sin decimales y las fechas como dd/mm/aaaa. Devuelve (filas, resumen).
    Lanza EmailServiceError si no se puede leer, no tiene filas, no tiene
    columna de correo o ninguna fila trae correo.
    """
    try:
        df = pd.read_excel(archivo, dtype=object)
    except Exception as exc:
        logger.warning(f"[EMAIL-EXCEL] No se pudo leer el Excel: {exc}")
        raise EmailServiceError("No se pudo leer el Excel: revisa que no esté dañado ni tenga contraseña, "
                                "ábrelo y guárdalo otra vez como .xlsx.")

    df.columns = [str(c).strip() for c in df.columns]
    # Columnas sin encabezado y sin datos (Excel deja algunas al borrar).
    sin_nombre = [c for c in df.columns if c.startswith("Unnamed:") and df[c].map(_vacio).all()]
    df = df.drop(columns=sin_nombre).dropna(how="all")
    if df.empty:
        raise EmailServiceError("El Excel no tiene filas.")
    if len(df) > MAX_FILAS:
        raise EmailServiceError(f"El Excel tiene {len(df)} filas y el máximo es {MAX_FILAS}: divídelo en varios archivos.")

    filas = [{k: _texto(v) for k, v in fila.items()} for fila in df.to_dict("records")]
    columna = detectar_columna_email(filas)
    sin_email = sum(1 for f in filas if not f[columna])
    if sin_email == len(filas):
        raise EmailServiceError(f"Ninguna de las {len(filas)} filas tiene correo en la columna '{columna}'.")

    resumen = {
        "total_filas": len(filas),
        "columna_email": columna,
        "sin_email": sin_email,
        "columnas": list(filas[0].keys()),
    }
    logger.info(f"[EMAIL-EXCEL] {len(filas)} filas · columna de correo '{columna}' · {sin_email} sin correo")
    return filas, resumen


def plantilla_excel_email(variables=()) -> bytes:
    """
    Excel vacío con la columna Email y una por cada variable de la plantilla
    (sin repetir y sin otra columna de correo), para llenarlo y subirlo.
    """
    correos = {clave(c) for c in EMAIL_COLUMNS}
    columnas, vistas = ["Email"], set()
    for variable in list(variables)[:100]:
        nombre = str(variable or "").strip()[:100]
        if nombre and clave(nombre) and clave(nombre) not in correos and clave(nombre) not in vistas:
            columnas.append(nombre)
            vistas.add(clave(nombre))
    salida = io.BytesIO()
    pd.DataFrame(columns=columnas).to_excel(salida, index=False, sheet_name="Base email")
    return salida.getvalue()
