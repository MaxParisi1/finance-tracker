"""
Cuotas en UVA: el bot calcula y registra la cuota de la hipoteca el día que vence.

La cuota es una cantidad fija de UVA. De abril a noviembre de 2026 las ocho
cuotas cargadas a mano dieron 504,1133 UVA, al centavo, tomando el valor del
día 10. Es un cálculo y no un dato del banco, así que:

  - Si el usuario corrige la última cuota, manda la corrección: la siguiente se
    calcula con las UVA que salen de ahí.
  - Si el vencimiento quedó atrás hace días (el bot estuvo caído, o es la
    primera corrida) no se registra solo: se pregunta.
  - Si en el mes hay otro gasto de importe parecido, puede ser la misma cuota
    cargada a mano con otro nombre: también se pregunta.
"""

import asyncio
import calendar
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from bot.db import queries
from bot.tools.alertas import alertar_error, escapar_md
from bot.tools.gastos import guardar_gasto
from bot.tools.montos import formatear_monto_ar
from bot.tools.recordatorios import HORA_ENVIO, ZONA
from bot.tools.uva import valor_uva

logger = logging.getLogger(__name__)

__all__ = ["Cuota", "CuotaDudosa", "calcular_cuota", "loop_hipoteca", "procesar_callback",
           "registrar_cuota", "revisar_planes"]

FUENTE = "plan_cuota_uva"
CLAVE_AVISOS = "hipoteca_avisos"

DIAS_ANTICIPO = 3
MAX_DIAS_ATRASO = 3      # más viejo que esto se pregunta en vez de registrar
DIAS_REPREGUNTA = 7
DIAS_ADELANTO = 5        # una cuota puede figurar hasta estos días antes de vencer
PARECIDO = 0.10          # cuánto puede diferir un gasto que quizás sea la cuota
TOLERANCIA_PESOS = 1.0   # el banco redondea capital e interés por separado
CAMBIO_MAXIMO = 0.5      # una "corrección" más grande que esto parece un error de tipeo
INTERVALO = 1800


class CuotaDudosa(ValueError):
    """La última cuota registrada no tiene sentido como base de cálculo."""


@dataclass(frozen=True)
class Cuota:
    monto: float
    vencimiento: date
    uva: float
    cuota_uva: float
    recalibrada: bool


def _fin_de_mes(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _vencimiento_en_mes(d: date, dia_del_mes: int) -> date:
    return d.replace(day=min(dia_del_mes, _fin_de_mes(d).day))


def _siguiente_vencimiento(vto: date, dia_del_mes: int) -> date:
    return _vencimiento_en_mes(_fin_de_mes(vto) + timedelta(days=1), dia_del_mes)


def _vencimiento_pagado(fecha: date, dia_del_mes: int) -> date:
    """
    A qué vencimiento corresponde una cuota cargada en esa fecha: el último ya
    cumplido. La de noviembre cargada el 2 de diciembre sigue siendo noviembre.
    """
    limite = fecha + timedelta(days=DIAS_ADELANTO)
    vto = _vencimiento_en_mes(limite, dia_del_mes)
    if vto > limite:
        vto = _vencimiento_en_mes(limite.replace(day=1) - timedelta(days=1), dia_del_mes)
    return vto


def _cuota_cargada(plan: dict, vto: date) -> bool:
    return bool(queries.gastos_de_plan(
        plan["descripcion"], (vto - timedelta(days=DIAS_ADELANTO)).isoformat(),
        _fin_de_mes(vto).isoformat(),
    ))


def _gasto_parecido(cuota: "Cuota") -> dict | None:
    """Un gasto del mes que podría ser esta cuota, cargada con otro nombre o fecha."""
    vto = cuota.vencimiento
    return next(
        (g for g in queries.gastos_entre(vto.replace(day=1).isoformat(), _fin_de_mes(vto).isoformat())
         if g.get("moneda") == "ARS"
         and abs(float(g["monto_original"]) / cuota.monto - 1) <= PARECIDO),
        None,
    )


def calcular_cuota(fila: dict, hoy: date) -> Cuota:
    """La cuota del próximo vencimiento de un plan en UVA."""
    plan = fila["planes_cuota"]
    vto = date.fromisoformat(plan["proximo_vencimiento"])
    cuota_uva, recalibrada = float(fila["cuota_uva"]), False

    hasta = vto - timedelta(days=DIAS_ADELANTO + 1)
    previas = queries.gastos_de_plan(
        plan["descripcion"], (vto - timedelta(days=70)).isoformat(), hasta.isoformat()
    )
    if previas:
        ultima = previas[0]
        dia = _vencimiento_pagado(date.fromisoformat(ultima["fecha"]), plan["dia_del_mes"])
        uva_ultima = valor_uva(dia, hoy)
        pagado = float(ultima["monto_original"])
        if abs(pagado - cuota_uva * uva_ultima) > TOLERANCIA_PESOS:
            nueva = pagado / uva_ultima
            if abs(nueva / cuota_uva - 1) > CAMBIO_MAXIMO:
                raise CuotaDudosa(
                    f"la cuota del {dia:%d/%m} está cargada en ${formatear_monto_ar(pagado)}, "
                    f"muy lejos de lo esperado"
                )
            cuota_uva, recalibrada = round(nueva, 6), True

    uva = valor_uva(vto, hoy)
    return Cuota(round(cuota_uva * uva, 2), vto, uva, cuota_uva, recalibrada)


def registrar_cuota(fila: dict, hoy: date) -> Cuota | None:
    """
    Registra la cuota que vence y avanza el plan, igual que el botón de la web.

    Si la cuota ya está cargada solo avanza el plan y devuelve None: cubre un
    corte entre las dos escrituras y una carga a mano como gasto común.
    """
    plan = fila["planes_cuota"]
    vto = date.fromisoformat(plan["proximo_vencimiento"])
    cuota = None

    if not _cuota_cargada(plan, vto):
        cuota = calcular_cuota(fila, hoy)
        if cuota.recalibrada:
            queries.actualizar_cuota_uva(fila["plan_id"], cuota.cuota_uva)
        guardar_gasto(
            descripcion=plan["descripcion"], monto=cuota.monto, moneda="ARS",
            categoria=plan.get("categoria") or "Hogar", medio_pago=plan["medio_pago"],
            fecha=vto.isoformat(), comercio=plan.get("comercio"), fuente=FUENTE,
            notas=f"Calculada: {_uvas(cuota.cuota_uva)} UVA × ${formatear_monto_ar(cuota.uva)}",
        )

    try:
        _avanzar_plan(plan, vto)
    except Exception:
        if cuota is None:
            raise
        # El gasto ya está: el próximo ciclo lo encuentra y avanza el plan.
        logger.exception("Registré la cuota pero no pude avanzar el plan")
    return cuota


def _avanzar_plan(plan: dict, vto: date) -> None:
    siguiente = plan["cuota_actual"] + 1
    if siguiente > plan["cuotas_total"]:
        queries.actualizar_plan_cuota(plan["id"], {"activo": False})
    else:
        queries.actualizar_plan_cuota(plan["id"], {
            "cuota_actual": siguiente,
            "proximo_vencimiento": _siguiente_vencimiento(vto, plan["dia_del_mes"]).isoformat(),
        })


# ──────────────────────────────────────────────
# Mensajes
# ──────────────────────────────────────────────

def _uvas(cantidad: float) -> str:
    return f"{cantidad:.4f}".replace(".", ",")


def _detalle(cuota: Cuota) -> str:
    texto = (f"• *${formatear_monto_ar(cuota.monto)}* · {cuota.vencimiento:%d/%m}\n"
             f"• {_uvas(cuota.cuota_uva)} UVA × ${formatear_monto_ar(cuota.uva)}")
    if cuota.recalibrada:
        texto += "\n• La cantidad de UVA sale de la última cuota, que no coincidía con el cálculo"
    return texto


def _texto_registrada(plan: dict, cuota: Cuota) -> str:
    return (f"🏠 *{escapar_md(plan['descripcion'])} registrado*\n{_detalle(cuota)}\n"
            f"Es un cálculo: si el banco debitó otra cosa, corregilo en la web.")


def _teclado(plan_id: str, vto: date, parecido: bool):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    clave = f"{plan_id}:{vto:%Y%m%d}"
    filas = [[
        InlineKeyboardButton("✅ Registrar", callback_data=f"hi:r:{clave}"),
        InlineKeyboardButton("La cargo yo", callback_data=f"hi:n:{clave}"),
    ]]
    if parecido:
        filas.append([InlineKeyboardButton("Es ese gasto, ya está", callback_data=f"hi:y:{clave}")])
    return InlineKeyboardMarkup(filas)


# ──────────────────────────────────────────────
# Ciclo
# ──────────────────────────────────────────────

async def _revisar_plan(bot, chat_id: int, fila: dict, hoy: date) -> None:
    plan = fila["planes_cuota"]
    vto = date.fromisoformat(plan["proximo_vencimiento"])
    faltan = (vto - hoy).days
    if faltan > DIAS_ANTICIPO:
        return

    if faltan <= 0 and await asyncio.to_thread(_cuota_cargada, plan, vto):
        await asyncio.to_thread(registrar_cuota, fila, hoy)  # solo avanza el plan
        return

    # Anticipo o pregunta: cada uno sale una vez, y la marca vive en la base.
    avisos: dict = await asyncio.to_thread(queries.leer_estado, CLAVE_AVISOS) or {}
    previo = avisos.get(plan["id"]) or {}
    tipo = "anticipo" if faltan > 0 else "pregunta"
    if previo.get("vencimiento") == vto.isoformat() and previo.get("tipo") == tipo:
        dias = (hoy - date.fromisoformat(previo["fecha"])).days
        if tipo == "anticipo" or previo.get("cerrada") or dias < DIAS_REPREGUNTA:
            return

    cuota = await asyncio.to_thread(calcular_cuota, fila, hoy)
    parecido = await asyncio.to_thread(_gasto_parecido, cuota) if faltan <= 0 else None
    if -MAX_DIAS_ATRASO <= faltan <= 0 and parecido is None:
        cuota = await asyncio.to_thread(registrar_cuota, fila, hoy)
        if cuota:
            try:
                await bot.send_message(chat_id=chat_id, text=_texto_registrada(plan, cuota),
                                       parse_mode="Markdown")
            except Exception:
                # Ya está guardada: una alerta de "nada se guardó" sería mentira.
                logger.exception("Registré la cuota pero no pude avisarlo")
        return

    nombre = escapar_md(plan["descripcion"])
    if tipo == "anticipo":
        await bot.send_message(
            chat_id=chat_id, parse_mode="Markdown",
            text=f"🏠 *{nombre}: vence en {faltan} día{'s' if faltan > 1 else ''}*\n{_detalle(cuota)}",
        )
    else:
        aclaracion = ""
        if parecido:
            otro = escapar_md(parecido.get("comercio") or parecido.get("descripcion") or "?")
            aclaracion = (f"⚠️ Ya hay un gasto parecido: {otro}, "
                          f"${formatear_monto_ar(float(parecido['monto_original']))} del "
                          f"{date.fromisoformat(parecido['fecha']):%d/%m}. ¿Es esta cuota?\n")
        await bot.send_message(
            chat_id=chat_id, parse_mode="Markdown",
            reply_markup=_teclado(plan["id"], vto, bool(parecido)),
            text=(f"🏠 *{nombre}: falta registrar la cuota del {vto:%d/%m}*\n{_detalle(cuota)}\n{aclaracion}"
                  f"Fijate en BBVA que sea ese importe antes de registrarla."),
        )
    avisos[plan["id"]] = {"vencimiento": vto.isoformat(), "tipo": tipo, "fecha": hoy.isoformat()}
    await asyncio.to_thread(queries.guardar_estado, CLAVE_AVISOS, avisos)


async def revisar_planes(bot, chat_id: int, hoy: date) -> None:
    for fila in await asyncio.to_thread(queries.planes_en_uva):
        try:
            await _revisar_plan(bot, chat_id, fila, hoy)
        except Exception as exc:
            nombre = fila["planes_cuota"]["descripcion"]
            await alertar_error(bot, chat_id, titulo=f"No pude calcular la cuota de {nombre}",
                                exc=exc, clave=f"hipoteca:{fila['plan_id']}")


async def loop_hipoteca(bot, chat_id: int) -> None:
    """Revisa cada media hora, desde las 9. Lo que ya se hizo no se repite."""
    while True:
        try:
            ahora = datetime.now(ZONA)
            if ahora.hour >= HORA_ENVIO:
                await revisar_planes(bot, chat_id, ahora.date())
        except Exception:
            logger.exception("Error en el loop de la hipoteca")
        await asyncio.sleep(INTERVALO)


def procesar_callback(data: str, hoy: date | None = None) -> str:
    """Resuelve un botón "hi:{accion}:{plan_id}:{AAAAMMDD}"."""
    partes = data.split(":")
    if len(partes) != 4 or partes[1] not in ("r", "n", "y"):
        return "Acción desconocida."
    _, accion, plan_id, dia = partes
    vto = datetime.strptime(dia, "%Y%m%d").date()
    hoy = hoy or datetime.now(ZONA).date()

    fila = next((f for f in queries.planes_en_uva() if f["plan_id"] == plan_id), None)
    if fila is None or fila["planes_cuota"]["proximo_vencimiento"] != vto.isoformat():
        return f"La cuota del {vto:%d/%m} ya estaba registrada. No cambié nada."

    if accion == "n":
        avisos = queries.leer_estado(CLAVE_AVISOS) or {}
        avisos[plan_id] = {"vencimiento": vto.isoformat(), "tipo": "pregunta",
                           "fecha": hoy.isoformat(), "cerrada": True}
        queries.guardar_estado(CLAVE_AVISOS, avisos)
        return (f"Dale, la cuota del {vto:%d/%m} la cargás vos en la web, en Cuotas. "
                f"Hasta entonces no calculo las siguientes.")

    if accion == "y":
        _avanzar_plan(fila["planes_cuota"], vto)
        return f"Listo, la cuota del {vto:%d/%m} queda como cargada. No creé otro gasto."

    cuota = registrar_cuota(fila, hoy)
    if cuota is None:
        return f"La cuota del {vto:%d/%m} ya estaba cargada. No creé otra."
    return _texto_registrada(fila["planes_cuota"], cuota)
