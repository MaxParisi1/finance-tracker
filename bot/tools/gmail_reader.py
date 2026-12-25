"""
Cliente Gmail API.
Se autentica con un refresh token guardado en variables de entorno (sin archivos locales).
"""

import base64
import logging
import os
import re
from collections.abc import Callable

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
LABEL_NAME = "Consumos"
LABEL_NAME_VISA = "Consumos_visa"


def _get_credentials() -> Credentials:
    creds = Credentials(
        token=None,
        refresh_token=os.environ["GMAIL_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GMAIL_CLIENT_ID"],
        client_secret=os.environ["GMAIL_CLIENT_SECRET"],
        scopes=SCOPES,
    )
    creds.refresh(Request())
    return creds


def get_unread_bank_emails(label_name: str = LABEL_NAME) -> list[dict]:
    """Devuelve los emails no leídos de la etiqueta indicada."""
    creds = _get_credentials()
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)

    labels_result = service.users().labels().list(userId="me").execute()
    label_id = next(
        (l["id"] for l in labels_result.get("labels", []) if l["name"].lower() == label_name.lower()),
        None,
    )

    if not label_id:
        logger.warning(f"Etiqueta '{label_name}' no encontrada en Gmail")
        return []

    result = service.users().messages().list(
        userId="me",
        labelIds=[label_id, "UNREAD"],
        maxResults=10,
    ).execute()

    return [_leer_mensaje(service, ref["id"]) for ref in result.get("messages", [])]


def buscar_emails(consulta: str, excluir: Callable[[list[str]], set[str]]) -> list[dict]:
    """
    Mails que cumplen una búsqueda de Gmail, del más viejo al más nuevo.

    A diferencia de las etiquetas de consumos, no usa "no leído" como cola ni
    marca nada: son mails de la bandeja del usuario, que puede abrirlos antes
    que el bot. Quien llama sabe cuáles ya procesó: `excluir` recibe los ids
    encontrados y devuelve los que no hace falta bajar.
    """
    service = build("gmail", "v1", credentials=_get_credentials(), cache_discovery=False)

    ids: list[str] = []
    pagina = None
    while True:
        res = service.users().messages().list(
            userId="me", q=consulta, maxResults=100, pageToken=pagina,
        ).execute()
        ids += [m["id"] for m in res.get("messages", [])]
        pagina = res.get("nextPageToken")
        if not pagina:
            break

    if not ids:
        return []
    vistos = excluir(ids)
    return [_leer_mensaje(service, i) for i in reversed(ids) if i not in vistos]


def _leer_mensaje(service, message_id: str) -> dict:
    """Baja un mensaje y arma el dict que consumen los pollers."""
    msg = service.users().messages().get(
        userId="me", id=message_id, format="full"
    ).execute()

    # Si vino reenviado como adjunto, se trabaja sobre el mensaje original.
    payload = desanidar_reenvio(msg["payload"])
    externos = {h["name"]: h["value"] for h in msg["payload"].get("headers", [])}
    headers = {h["name"]: h["value"] for h in payload.get("headers", [])} or externos

    return {
        "id": msg["id"],
        "from": headers.get("From", "") or externos.get("From", ""),
        "subject": headers.get("Subject", "") or externos.get("Subject", ""),
        "date": headers.get("Date", "") or externos.get("Date", ""),
        "body": _extract_body(payload),
        # HTML crudo: los mails de expensas traen los links a los PDFs en
        # atributos href que se pierden al convertir a texto.
        "html": _find_part(payload, "text/html"),
        # Cabeceras del mensaje y del sobre externo: con reenvío el emisor
        # real puede quedar solo en una de ellas.
        "remitentes_alternativos": [
            v for v in (
                {**externos, **headers}.get(h, "")
                for h in ("Reply-To", "X-Forwarded-For", "X-Original-From",
                          "Return-Path", "Sender", "X-Original-Sender", "From")
            ) if v
        ],
    }


def mark_as_read(message_id: str) -> None:
    """Marca un mensaje de Gmail como leído."""
    creds = _get_credentials()
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    service.users().messages().modify(
        userId="me",
        id=message_id,
        body={"removeLabelIds": ["UNREAD"]},
    ).execute()


def desanidar_reenvio(payload: dict) -> dict:
    """
    Si el mensaje es un reenvío "como adjunto", devuelve el payload del mensaje
    ORIGINAL embebido; si no, devuelve el mismo payload.

    Outlook ofrece tres modos de reenvío y solo "Redirigir" preserva el From:.
    "Reenviar como adjunto" mete el mail entero en una parte message/rfc822, y
    sin desanidarlo no se vería ni el remitente ni el cuerpo real.
    """
    for parte in payload.get("parts", []):
        if parte.get("mimeType") == "message/rfc822":
            # El original puede venir envuelto en otra capa de parts.
            interno = parte.get("parts") or []
            candidato = interno[0] if len(interno) == 1 and not parte.get("headers") else parte
            return desanidar_reenvio(candidato)
    return payload


def _extract_body(payload: dict) -> str:
    """Extrae el texto del cuerpo de un mensaje Gmail (prefiere text/plain, fallback HTML)."""
    plain = _find_part(payload, "text/plain")
    if plain:
        return plain

    html = _find_part(payload, "text/html")
    if html:
        # Reemplaza elementos de bloque con saltos de línea antes de quitar tags
        html = re.sub(r"</?(tr|td|br|p|div|table|span)[^>]*>", "\n", html, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", html)
        text = re.sub(r"\n[ \t]*\n+", "\n", text)
        text = re.sub(r"[ \t]+", " ", text)
        return text.strip()

    return ""


def _find_part(payload: dict, mime_type: str) -> str:
    """Busca recursivamente una parte con el MIME type dado y devuelve su texto decodificado."""
    if payload.get("mimeType") == mime_type:
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")

    for part in payload.get("parts", []):
        result = _find_part(part, mime_type)
        if result:
            return result

    return ""
