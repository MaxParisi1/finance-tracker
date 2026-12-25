"""
Avisos de la cuenta de BBVA: transferencias que salen y resumen disponible.

No usa etiquetas ni "no leído": son mails de la bandeja del usuario, que puede
abrirlos antes que el bot. Se buscan por remitente y asunto, y lo ya procesado
se sabe por la base (una fila por transferencia; los resúmenes, en bot_estado).

Solo mira mails posteriores a la primera corrida: lo viejo no se registra solo.
"""

import asyncio
import logging
import time
from datetime import date, datetime, timedelta

from bot.db import queries
from bot.tools import estado, transferencias
from bot.tools.alertas import alertar_error, escapar_md
from bot.tools.gmail_reader import buscar_emails
from bot.tools.mails_bbva import (
    ResumenDisponible, parsear_resumen_disponible, parsear_transferencia,
)
from bot.tools.montos import formatear_monto_ar
from bot.tools.recordatorios import ZONA

logger = logging.getLogger(__name__)

NOMBRE_POLLER = "BBVA"
CLAVE_DESDE = "bbva_desde"
CLAVE_RESUMENES = "bbva_resumenes"

_REMITENTE = "from:avisos@bbva.com.ar"
_Q_TRANSFERENCIAS = f'{_REMITENTE} subject:"Realizaste una transferencia"'
_Q_RESUMENES = f'{_REMITENTE} subject:"descargar tu resumen"'

# Hasta cuándo se mira para atrás si el bot estuvo caído.
VENTANA = timedelta(days=30)

DIAS_RECORDATORIO = 5
HORAS_RECORDATORIO = range(9, 22)
DIAS_MEMORIA_RESUMENES = 90


def _desde() -> int:
    """
    Segundos desde los que se miran mails. La primera vez queda fijado en ahora.

    Lee la base sin tragarse el error: confundir "no respondió" con "primera
    corrida" movería el corte y se perderían transferencias.
    """
    guardado = queries.leer_estado(CLAVE_DESDE)
    if guardado is None:
        guardado = {"epoch": int(time.time())}
        queries.guardar_estado(CLAVE_DESDE, guardado)
    return max(int(guardado["epoch"]), int(time.time() - VENTANA.total_seconds()))


async def _avisar(bot, chat_id: int, texto: str) -> None:
    """Aviso de algo ya guardado: si Telegram falla no hay nada que reintentar."""
    try:
        await bot.send_message(chat_id=chat_id, text=texto, parse_mode="Markdown")
    except Exception:
        logger.exception("No pude enviar un aviso de BBVA")


async def _mail_fallido(bot, chat_id: int, email: dict, exc: Exception) -> None:
    estado.anotar_atascado(NOMBRE_POLLER, email, "No pude leer el aviso de BBVA")
    await alertar_error(bot, chat_id, titulo="No pude procesar un mail de BBVA",
                        contexto={"Asunto": email.get("subject"), "Fecha": email.get("date")},
                        exc=exc, clave=f"bbva:{email['id']}")


async def _revisar_transferencias(bot, chat_id: int, desde: int) -> None:
    emails = await asyncio.to_thread(
        buscar_emails, f"{_Q_TRANSFERENCIAS} after:{desde}", queries.emails_de_transferencias
    )
    for email in emails:
        try:
            t = parsear_transferencia(email["html"])
            aviso = await asyncio.to_thread(transferencias.registrar, email["id"], t)
        except Exception as exc:
            await _mail_fallido(bot, chat_id, email, exc)
            continue
        if aviso:
            await _avisar(bot, chat_id, aviso)

    # Aparte del alta: si Telegram falla, la pregunta sale en el ciclo siguiente.
    for fila in await asyncio.to_thread(queries.transferencias_sin_preguntar):
        await bot.send_message(
            chat_id=chat_id, text=transferencias.texto_pregunta(fila), parse_mode="Markdown",
            reply_markup=transferencias.teclado_pregunta(fila["id"]),
        )
        await asyncio.to_thread(transferencias.marcar_preguntada, fila["id"])


def _texto_resumen(nombre: str, r: ResumenDisponible) -> str:
    dolares = f" + US$ {formatear_monto_ar(r.saldo_usd)}" if r.saldo_usd else ""
    return (
        f"💳 *Resumen de {escapar_md(nombre)} disponible*\n"
        f"• ${formatear_monto_ar(r.saldo_ars)}{dolares}\n"
        f"• Vence el {r.vencimiento:%d/%m}\n"
        f"• Pago mínimo: ${formatear_monto_ar(r.pago_minimo)}\n"
        f"Bajá el PDF de BBVA y subilo en la web para conciliarlo."
    )


async def _revisar_resumenes(bot, chat_id: int, desde: int, ahora: datetime) -> None:
    avisados: dict = await asyncio.to_thread(queries.leer_estado, CLAVE_RESUMENES) or {}
    emails = await asyncio.to_thread(
        buscar_emails, f"{_Q_RESUMENES} after:{desde}", lambda ids: set(ids) & set(avisados)
    )
    tarjetas = await asyncio.to_thread(queries.cuentas_de_tarjetas) if emails else []

    for email in emails:
        try:
            r = parsear_resumen_disponible(email["html"])
            tarjeta = next((t for t in tarjetas if t["cuenta"].endswith(r.cuenta_final)), None)
            if tarjeta is None:
                raise LookupError(f"ninguna tarjeta tiene una cuenta terminada en {r.cuenta_final}")
        except Exception as exc:
            await _mail_fallido(bot, chat_id, email, exc)
            continue
        await bot.send_message(chat_id=chat_id, text=_texto_resumen(tarjeta["nombre"], r),
                               parse_mode="Markdown")
        avisados[email["id"]] = {
            "tarjeta": tarjeta["nombre"], "cuenta": tarjeta["cuenta"],
            "vencimiento": r.vencimiento.isoformat(), "avisado": ahora.date().isoformat(),
            "cerrado": False,
        }
        await asyncio.to_thread(queries.guardar_estado, CLAVE_RESUMENES, avisados)

    if ahora.hour in HORAS_RECORDATORIO:
        await _recordar_resumenes(bot, chat_id, avisados, ahora.date())


async def _recordar_resumenes(bot, chat_id: int, avisados: dict, hoy: date) -> None:
    """Un único recordatorio por resumen, y solo si el PDF no se subió."""
    for email_id, a in list(avisados.items()):
        dias = (hoy - date.fromisoformat(a["avisado"])).days
        if dias > DIAS_MEMORIA_RESUMENES:
            del avisados[email_id]
            continue
        if a["cerrado"] or dias < DIAS_RECORDATORIO:
            continue
        if not await asyncio.to_thread(queries.resumen_subido, a["cuenta"], a["vencimiento"]):
            vence = date.fromisoformat(a["vencimiento"])
            await bot.send_message(
                chat_id=chat_id, parse_mode="Markdown",
                text=(f"💳 Todavía no subiste el resumen de *{escapar_md(a['tarjeta'])}* "
                      f"que vence el {vence:%d/%m}. Sin eso no puedo ver qué gastos faltan."),
            )
        a["cerrado"] = True
        await asyncio.to_thread(queries.guardar_estado, CLAVE_RESUMENES, avisados)


async def poll_bbva_once(bot, chat_id: int) -> bool:
    """Un ciclo. False si no se pudo consultar (señal de salud del poller)."""
    ok = True
    try:
        desde = await asyncio.to_thread(_desde)
    except Exception:
        logger.exception("No pude leer desde cuándo mirar los mails de BBVA")
        return False
    # Por separado: una falla en los resúmenes no puede frenar las transferencias.
    for revisar in (
        lambda: _revisar_transferencias(bot, chat_id, desde),
        lambda: _revisar_resumenes(bot, chat_id, desde, datetime.now(ZONA)),
    ):
        try:
            await revisar()
        except Exception:
            logger.exception("Falló una revisión de mails de BBVA")
            ok = False
    return ok
