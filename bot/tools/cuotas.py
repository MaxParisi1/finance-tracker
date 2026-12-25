"""
Registro automático de los planes de cuotas el día que vencen.

La web solo trabaja cuando está abierta: hasta ahora las cuotas fijas esperaban
a que el usuario tocara "Registrar ahora", y entraban días tarde. El botón
sigue, como respaldo.

  - Fijas: importe conocido, se registran tal cual.
  - Hipoteca: por UVA, en hipoteca.py.
  - Seguro de incendio de la hipoteca: BBVA lo debita junto con la cuota y dos
    días antes avisa el total. El seguro es lo que queda al restarle la cuota:
    en las 8 cuotas de 2026 con mail da el importe real, con hasta 6 centavos de
    diferencia. El mail no siempre llega (faltó noviembre); ahí se recuerda.
"""

import asyncio
import logging
from collections import Counter
from datetime import date, datetime, timedelta

from bot.db import queries
from bot.tools import hipoteca
from bot.tools.alertas import alertar_error, escapar_md
from bot.tools.gastos import guardar_gasto
from bot.tools.gmail_reader import buscar_emails
from bot.tools.mails_bbva import FormatoDesconocido, parsear_debito_prestamo
from bot.tools.montos import formatear_monto_ar
from bot.tools.recordatorios import HORA_ENVIO, ZONA

logger = logging.getLogger(__name__)

__all__ = ["loop_cuotas", "registrar_fija", "registrar_seguro", "revisar_vencidas"]

# La misma que usa el botón de la web: así cada uno ve lo que ya registró el otro.
FUENTE_FIJA = "plan_cuota_auto"
FUENTE_SEGURO = "plan_cuota_mail"

# Descripción exacta del plan. Si se renombra, deja de registrarse solo y se recuerda.
PLAN_SEGURO = "Seguro Incendios Hipoteca"
VARIACION_SEGURO = 0.30     # contra el mes anterior; de abril a diciembre no pasó del 6%

# Más atrasada que esto, el plan estuvo pausado: registrarla metería meses que no se pagaron.
MAX_DIAS_ATRASO = 40

CLAVE_AVISOS = "cuotas_avisos"
DIAS_REPETICION = 7
INTERVALO = 1800

_Q_PRESTAMO = "from:avisos@bbva.com.ar subject:PRESTAMOS"


def _vencimiento(plan: dict) -> date:
    return date.fromisoformat(plan["proximo_vencimiento"])


def _registrar(plan: dict, monto: float, fuente: str, notas: str | None = None) -> bool:
    """Crea el gasto y avanza el plan. False si el gasto ya estaba."""
    vto = _vencimiento(plan)
    # Mismo día y descripción: lo cargó la web, o se cortó antes de avanzar el plan.
    nuevo = not queries.gastos_de_plan(plan["descripcion"], vto.isoformat(), vto.isoformat())
    if nuevo:
        guardar_gasto(
            descripcion=plan["descripcion"], monto=monto, moneda=plan.get("moneda") or "ARS",
            categoria=plan.get("categoria") or "Otros", medio_pago=plan["medio_pago"],
            fecha=vto.isoformat(), comercio=plan.get("comercio"), fuente=fuente, notas=notas,
        )
    try:
        hipoteca.avanzar_plan(plan, vto)
    except Exception:
        if not nuevo:
            raise
        logger.exception("Registré la cuota pero no pude avanzar el plan; sigue el próximo ciclo")
    return nuevo


def registrar_fija(plan: dict) -> str | None:
    """Registra una cuota fija. Devuelve el aviso, o None si ya estaba."""
    monto = float(plan.get("monto_cuota") or 0)
    if monto <= 0:
        raise ValueError("el plan no tiene cargado el importe de la cuota")
    if not _registrar(plan, monto, FUENTE_FIJA):
        return None
    simbolo = "US$ " if (plan.get("moneda") or "ARS").upper() == "USD" else "$"
    return (f"💳 *Cuota registrada: {escapar_md(plan['descripcion'])}*\n"
            f"• {simbolo}{formatear_monto_ar(monto)} · {_vencimiento(plan):%d/%m}\n"
            f"• Cuota {plan['cuota_actual']} de {plan['cuotas_total']}")


def _debito_avisado(vto: date) -> tuple[float | None, str]:
    """El total que BBVA avisó para ese vencimiento, o por qué no está."""
    motivo = "BBVA no mandó el mail con el total."
    desde = vto - timedelta(days=15)
    for email in buscar_emails(f"{_Q_PRESTAMO} after:{desde:%Y/%m/%d}", lambda _ids: set()):
        try:
            debito = parsear_debito_prestamo(email["html"] or email["body"])
        except FormatoDesconocido:
            logger.warning("No pude leer el aviso de préstamo del %s", email.get("date"))
            motivo = "Llegó el mail de BBVA, pero no pude leer el total."
            continue
        if debito.vencimiento == vto:
            return debito.monto, ""
    return None, motivo


def _cuota_hipoteca(vto: date) -> float | None:
    """La cuota de la hipoteca ya registrada para ese vencimiento."""
    planes = queries.planes_en_uva()
    if len(planes) != 1:
        return None
    gastos = hipoteca.cuotas_cargadas(planes[0]["planes_cuota"], vto)
    return float(gastos[0]["monto_original"]) if len(gastos) == 1 else None


def registrar_seguro(plan: dict) -> tuple[bool, str | None]:
    """
    Registra el seguro como resto del débito. Devuelve (resuelto, mensaje).

    Un resto lejos del seguro anterior significa que alguno de los dos números
    está mal, y el sospechoso más grande es la hipoteca: no se registra.
    """
    vto = _vencimiento(plan)
    if queries.gastos_de_plan(plan["descripcion"], vto.isoformat(), vto.isoformat()):
        hipoteca.avanzar_plan(plan, vto)
        return True, None

    total, motivo = _debito_avisado(vto)
    if total is None:
        return False, motivo
    cuota = _cuota_hipoteca(vto)
    if cuota is None:
        return False, "La cuota de la hipoteca de ese día todavía no está registrada."

    seguro = round(total - cuota, 2)
    previos = queries.gastos_de_plan(plan["descripcion"], (vto - timedelta(days=70)).isoformat(),
                                     (vto - timedelta(days=1)).isoformat())
    if not previos:
        return False, (f"No tengo un seguro reciente para comparar. Por el mail de BBVA serían "
                       f"${formatear_monto_ar(seguro)}.")
    anterior = float(previos[0]["monto_original"])
    if anterior <= 0 or abs(seguro / anterior - 1) > VARIACION_SEGURO:
        return False, (f"BBVA avisó un débito de ${formatear_monto_ar(total)} y la hipoteca está en "
                       f"${formatear_monto_ar(cuota)}: la diferencia no parece el seguro. "
                       f"Revisá los dos importes.")

    detalle = f"${formatear_monto_ar(total)} avisados por BBVA − ${formatear_monto_ar(cuota)} de hipoteca"
    if not _registrar(plan, seguro, FUENTE_SEGURO, notas=f"Calculado: {detalle}"):
        return True, None
    return True, (f"🏠 *{escapar_md(plan['descripcion'])} registrado*\n"
                  f"• ${formatear_monto_ar(seguro)} · {vto:%d/%m}\n• {detalle}")


# ──────────────────────────────────────────────
# Ciclo
# ──────────────────────────────────────────────

async def _enviar(bot, chat_id: int, texto: str) -> None:
    """Aviso de algo ya guardado: si Telegram falla no hay nada que reintentar."""
    try:
        await bot.send_message(chat_id=chat_id, text=texto, parse_mode="Markdown")
    except Exception:
        logger.exception("Registré una cuota pero no pude avisarlo")


async def _recordar(bot, chat_id: int, plan: dict, motivo: str, hoy: date) -> None:
    """Cuota que no se pudo registrar sola: se avisa al vencer y después por semana."""
    avisos: dict = await asyncio.to_thread(queries.leer_estado, CLAVE_AVISOS) or {}
    previo = avisos.get(plan["id"]) or {}
    if (previo.get("vencimiento") == plan["proximo_vencimiento"]
            and (hoy - date.fromisoformat(previo["fecha"])).days < DIAS_REPETICION):
        return
    await bot.send_message(
        chat_id=chat_id, parse_mode="Markdown",
        text=(f"📝 *Falta cargar {escapar_md(plan['descripcion'])}* · {_vencimiento(plan):%d/%m}\n"
              f"{motivo}\nCargala en la web, en Cuotas.").replace("\n\n", "\n"),
    )
    avisos[plan["id"]] = {"vencimiento": plan["proximo_vencimiento"], "fecha": hoy.isoformat()}
    await asyncio.to_thread(queries.guardar_estado, CLAVE_AVISOS, avisos)


async def revisar_vencidas(bot, chat_id: int, hoy: date) -> None:
    """Un vencimiento por plan y por ciclo: los atrasados se ponen al día de a uno."""
    planes = await asyncio.to_thread(queries.planes_cuota_vencidos, hoy.isoformat())
    if not planes:
        return
    en_uva = {f["plan_id"] for f in await asyncio.to_thread(queries.planes_en_uva)}

    # El gasto no guarda de qué plan es: con dos iguales, el segundo parecería ya cargado.
    iguales = Counter((p["descripcion"], p["proximo_vencimiento"]) for p in planes)

    for plan in planes:
        if plan["id"] in en_uva:
            continue
        try:
            if (hoy - _vencimiento(plan)).days > MAX_DIAS_ATRASO:
                resuelto, texto = False, "Está muy atrasada. ¿El plan estuvo pausado?"
            elif iguales[(plan["descripcion"], plan["proximo_vencimiento"])] > 1:
                resuelto, texto = False, ("Hay dos planes con el mismo nombre y vencimiento. "
                                          "Cambiale el nombre a uno y los registro solo.")
            elif plan["tipo"] == "fijo":
                resuelto, texto = True, await asyncio.to_thread(registrar_fija, plan)
            elif plan["descripcion"] == PLAN_SEGURO:
                resuelto, texto = await asyncio.to_thread(registrar_seguro, plan)
            else:
                resuelto, texto = False, ""
            if not resuelto:
                await _recordar(bot, chat_id, plan, texto or "", hoy)
            elif texto:
                await _enviar(bot, chat_id, texto)
        except Exception as exc:
            await alertar_error(bot, chat_id, exc=exc, clave=f"cuota:{plan['id']}",
                                titulo=f"No pude registrar la cuota de {plan['descripcion']}")


async def loop_cuotas(bot, chat_id: int) -> None:
    """Revisa cada media hora, desde las 9. La hipoteca va primero: el seguro sale de ella."""
    while True:
        ahora = datetime.now(ZONA)
        if ahora.hour >= HORA_ENVIO:
            for revisar in (hipoteca.revisar_planes, revisar_vencidas):
                try:
                    await revisar(bot, chat_id, ahora.date())
                except Exception:
                    logger.exception("Falló la revisión de cuotas")
        await asyncio.sleep(INTERVALO)
