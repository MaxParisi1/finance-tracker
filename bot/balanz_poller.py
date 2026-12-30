"""
Boletos de Balanz → operaciones, y la foto de la cartera.

Igual que el de BBVA, no usa etiquetas ni "no leído": lo ya procesado se sabe
por la base. A diferencia de aquel, no tiene fecha de corte: la cartera sale de
sumar todas las operaciones desde el primer boleto.

Corre a pedido, con el botón Actualizar de la web (`atender_pedido`): no hace
falta más seguido, porque cada corrida se pone al día con todo lo anterior.
"""

import asyncio
import logging
import time
from dataclasses import asdict
from datetime import date, datetime

from bot.db import queries
from bot.tools import estado, inversiones
from bot.tools.alertas import alertar_error, escapar_md
from bot.tools.gmail_reader import buscar_emails
from bot.tools.inversiones import Operacion
from bot.tools.mails_bbva import FormatoDesconocido, parsear_transferencia_recibida
from bot.tools.montos import formatear_monto_ar
from bot.tools.recordatorios import ZONA

logger = logging.getLogger(__name__)

NOMBRE_POLLER = "Balanz"
CLAVE_VALUACION = "inversiones_valuacion"
CLAVE_REPETIDOS = "balanz_mails_repetidos"
CLAVE_PEDIDO = "inversiones_pedido"
CLAVE_RESULTADO = "inversiones_resultado"
DIAS_AVISO = 7      # más vieja que esto es carga histórica: no se avisa

# Los retiros no los avisa Balanz sino BBVA, cuando la plata entra a la cuenta.
_ORIGEN_RETIRO = "BALANZ CAPITAL VALORES"
_Q_RETIROS = f'from:avisos@bbva.com.ar subject:"Recibiste una transferencia" "{_ORIGEN_RETIRO}"'

_CONSULTA = 'from:boletos@balanz.com subject:"Resumen de boletos"'


def _fila(email_id: str, op: Operacion) -> dict:
    return {**{k: v.isoformat() if isinstance(v, date) else v for k, v in asdict(op).items()},
            "email_message_id": email_id}


def _texto(ops: list[Operacion]) -> str:
    lineas = [
        f"• {'Compra' if op.tipo == 'compra' else 'Venta'} {escapar_md(op.ticker)} · "
        f"{'US$ ' if op.moneda == 'USD' else '$'}{formatear_monto_ar(op.neto)}"
        for op in ops
    ]
    return f"📈 *Operaciones en Balanz del {ops[0].fecha:%d/%m}*\n" + "\n".join(lineas)


def _ya_procesados(ids: list[str]) -> set[str]:
    repetidos = (queries.leer_estado(CLAVE_REPETIDOS) or {}).get("ids", [])
    return queries.emails_de_operaciones(ids) | (set(ids) & set(repetidos))


def guardar_operaciones(email_id: str, ops: list[Operacion]) -> list[Operacion]:
    """
    Guarda los boletos que falten y los devuelve.

    Si Balanz reenvía el resumen de un día, los repetidos se saltean; si alguno
    vino distinto, no se toca nada: no hay forma de saber cuál es el bueno.
    """
    previas = {r["boleto"]: r for r in queries.operaciones_del_dia(ops[0].fecha.isoformat())}
    nuevas = []
    for op in ops:
        previa = previas.get(op.boleto)
        if previa is None:
            nuevas.append(op)
        elif (previa["tipo"], previa["ticker"], float(previa["cantidad"]), float(previa["neto"])) != (
                op.tipo, op.ticker, op.cantidad, op.neto):
            raise FormatoDesconocido(f"el boleto {op.boleto} ya está guardado con otros datos")
    if nuevas:
        queries.insertar_operaciones([_fila(email_id, op) for op in nuevas])
    else:
        ids = (queries.leer_estado(CLAVE_REPETIDOS) or {}).get("ids", [])
        queries.guardar_estado(CLAVE_REPETIDOS, {"ids": [*ids, email_id]})
    return nuevas


def actualizar_cartera(hoy: date) -> list[str]:
    """Recalcula la tenencia desde cero y guarda la foto de hoy. Devuelve los sin precio al día."""
    posiciones = inversiones.calcular_posiciones(queries.operaciones_inversion(), hoy)
    tickers = {p.ticker for p in posiciones}
    precios = inversiones.precios_actuales(tickers)
    filas = inversiones.valuar(posiciones, precios, queries.ultimos_precios(sorted(tickers)), hoy)
    queries.guardar_tenencias(hoy.isoformat(), filas)
    # La web muestra la foto de esta fecha: si la cartera quedó vacía no hay filas de
    # hoy, y sin esto seguiría mostrando la última que tuvo algo.
    queries.guardar_estado(CLAVE_VALUACION, {"epoch": int(time.time()), "fecha": hoy.isoformat()})
    return inversiones.precios_viejos(filas, hoy)


async def _revisar_retiros(bot, chat_id: int, hoy: date) -> None:
    for email in await asyncio.to_thread(buscar_emails, _Q_RETIROS, queries.emails_de_retiros):
        try:
            t = parsear_transferencia_recibida(email["html"])
            if not t.origen.upper().startswith(_ORIGEN_RETIRO):
                raise FormatoDesconocido("la transferencia no viene de Balanz")
            await asyncio.to_thread(queries.insertar_retiro, {
                "email_message_id": email["id"], "fecha": t.fecha.isoformat(), "monto": t.monto})
        except Exception as exc:
            estado.anotar_atascado(NOMBRE_POLLER, email, "No pude leer el retiro")
            await alertar_error(bot, chat_id, titulo="No pude leer un retiro de Balanz",
                                contexto={"Fecha": email.get("date")}, exc=exc,
                                clave=f"balanz:{email['id']}")
            continue
        if (hoy - t.fecha).days <= DIAS_AVISO:
            try:
                await bot.send_message(
                    chat_id=chat_id, parse_mode="Markdown",
                    text=f"💸 *Retiro de Balanz*\n• ${formatear_monto_ar(t.monto)} · {t.fecha:%d/%m}")
            except Exception:
                logger.exception("Guardé el retiro pero no pude avisarlo")


async def poll_balanz_once(bot, chat_id: int) -> bool:
    """Un ciclo. False si no se pudo consultar Gmail o la base."""
    hoy = datetime.now(ZONA).date()
    try:
        emails = await asyncio.to_thread(buscar_emails, _CONSULTA, _ya_procesados)
    except Exception:
        logger.exception("No pude buscar los boletos de Balanz")
        return False

    for email in emails:
        try:
            ops = inversiones.parsear_boletos(email["html"])
            nuevas = await asyncio.to_thread(guardar_operaciones, email["id"], ops)
        except Exception as exc:
            estado.anotar_atascado(NOMBRE_POLLER, email, "No pude leer los boletos")
            await alertar_error(bot, chat_id, titulo="No pude leer un mail de boletos de Balanz",
                                contexto={"Fecha": email.get("date")}, exc=exc,
                                clave=f"balanz:{email['id']}")
            continue
        if not nuevas:
            continue
        if (hoy - ops[0].fecha).days <= DIAS_AVISO:
            try:
                await bot.send_message(chat_id=chat_id, text=_texto(nuevas), parse_mode="Markdown")
            except Exception:
                logger.exception("Guardé las operaciones pero no pude avisarlo")

    try:
        viejos = await asyncio.to_thread(actualizar_cartera, hoy)
        if viejos:
            await alertar_error(
                bot, chat_id, titulo="Sin precio al día para tus inversiones",
                contexto={"Títulos": ", ".join(viejos), "Fuente": "data912"},
                clave="balanz:precios")
    except Exception:
        logger.exception("No pude actualizar la cartera")
        return False

    try:
        await _revisar_retiros(bot, chat_id, hoy)
    except Exception:
        logger.exception("No pude buscar los retiros de Balanz")
        return False
    return True


async def atender_pedido(bot, chat_id: int) -> bool:
    """
    Actualiza las inversiones si la web lo pidió y todavía no se hizo.

    Devuelve False: si falla no se reintenta solo, porque la web lo muestra y el
    botón sigue ahí.
    """
    pedido = await asyncio.to_thread(queries.leer_estado, CLAVE_PEDIDO)
    if not pedido:
        return False
    resultado = await asyncio.to_thread(queries.leer_estado, CLAVE_RESULTADO) or {}
    if resultado.get("id") == pedido["id"]:
        return False

    estado.empezar_ciclo(NOMBRE_POLLER)
    try:
        ok = await poll_balanz_once(bot, chat_id)
    except Exception:
        logger.exception("Error inesperado al actualizar las inversiones")
        ok = False
    await asyncio.to_thread(queries.guardar_estado, CLAVE_RESULTADO, {
        "id": pedido["id"], "ok": ok, "sin_leer": len(estado.atascados(NOMBRE_POLLER))})
    return False
