"""
Qué hacer con cada transferencia que sale de la cuenta de BBVA.

Una regla por CUIL decide: la cochera registra el gasto de su fijo, el consorcio
se deja para el comprobante (que ya registra el gasto), Balanz es una inversión
y las propias no son nada. A un CUIL sin regla se le pregunta al usuario.

El CUIL identifica, nunca el nombre: BBVA lo escribe como quiere.
"""

import logging
from datetime import date, datetime, timedelta, timezone

from bot.db import queries
from bot.tools import recurrentes_matcher as matcher
from bot.tools.gastos import guardar_gasto
from bot.tools.mails_bbva import Transferencia
from bot.tools.montos import formatear_monto_ar

logger = logging.getLogger(__name__)

__all__ = ["FUENTE", "marcar_preguntada", "procesar_callback", "registrar", "teclado_pregunta",
           "texto_pregunta"]

FUENTE = "transferencia_bbva"
CATEGORIA_DEFAULT = "Otros"

# Cuántos días puede haber entre la transferencia y el mismo gasto cargado a mano.
DIAS_DUPLICADO = 5

# Un importe más lejos que esto del esperado no es el pago del fijo: se pregunta.
TOLERANCIA_FIJO = 0.35


def _gasto_ya_registrado(monto: float, dia: date, recurrente_id: str | None = None) -> dict | None:
    """
    El gasto que ya representa a esta transferencia, si se cargó por otro lado.

    Mismo importe al centavo, pocos días de diferencia y pagado por
    transferencia, o vinculado al mismo fijo. Pedir una de las dos evita el
    falso positivo real del 05/06/2026: $150.000 a Balanz el mismo día que la
    cochera, también de $150.000, pagada en efectivo.
    """
    margen = timedelta(days=DIAS_DUPLICADO)
    candidatos = [
        g for g in queries.gastos_entre((dia - margen).isoformat(), (dia + margen).isoformat())
        if g.get("moneda") == "ARS" and abs(float(g["monto_original"]) - monto) < 0.01
        and (g["recurrente_id"] == recurrente_id if recurrente_id and g["recurrente_id"]
             else g.get("medio_pago") == "transferencia")
    ]
    ocupados = queries.gastos_con_transferencia([g["id"] for g in candidatos])
    libres = [g for g in candidatos if g["id"] not in ocupados]
    return min(
        libres, default=None,
        key=lambda g: (bool(recurrente_id) and g["recurrente_id"] != recurrente_id,
                       abs((date.fromisoformat(g["fecha"]) - dia).days)),
    )


def _crear_gasto(email_id: str, **campos) -> dict:
    """Crea el gasto una sola vez por mail, aunque el proceso muera a mitad de camino."""
    previo = queries.gasto_por_email(email_id)
    if previo:
        return queries.obtener_gasto_por_id(previo["id"]) or previo
    return guardar_gasto(moneda="ARS", medio_pago="transferencia", fuente=FUENTE,
                         email_message_id=email_id, **campos)


def _es_el_pago_del_fijo(t: Transferencia, rec: dict) -> bool:
    """Importe parecido al esperado y un período libre, igual que en el matcher."""
    esperado = float(rec.get("monto_original") or 0)
    if esperado > 0 and abs(t.monto - esperado) / esperado > TOLERANCIA_FIJO:
        return False
    fecha, frecuencia = t.fecha.isoformat(), rec.get("frecuencia")
    desde, _ = matcher._periodo_anterior(fecha, frecuencia)
    _, hasta = matcher._periodo(fecha, frecuencia)
    return queries.contar_gastos_vinculados_entre(rec["id"], desde, hasta) < 2


def _registrar_fijo(email_id: str, t: Transferencia, rec: dict) -> dict:
    gasto = _crear_gasto(
        email_id, descripcion=rec["descripcion"], comercio=rec["descripcion"],
        monto=t.monto, categoria=rec.get("categoria") or CATEGORIA_DEFAULT,
        fecha=t.fecha.isoformat(),
    )
    _vincular_si_falta(gasto, rec, t.fecha.isoformat())
    return gasto


def _vincular_si_falta(gasto: dict, rec: dict, fecha: str) -> None:
    if not gasto.get("recurrente_id"):
        # Sin nuevo_monto: el importe esperado lo maneja el usuario desde la web.
        matcher.confirmar_vinculacion(gasto["id"], rec, comercio="", guardar_alias=False,
                                      fecha_pago=fecha)


def registrar(email_id: str, t: Transferencia) -> str | None:
    """
    Guarda la transferencia y, si la regla lo dice, su gasto. Devuelve el aviso
    para Telegram, o None si no hay nada que contar.

    La fila se inserta al final: si algo falla antes, el mail se vuelve a
    procesar entero en el próximo ciclo.
    """
    regla = queries.obtener_regla_transferencia(t.cuil)
    accion = regla["accion"] if regla else None
    estado, gasto, aviso = "pendiente", None, None
    linea = f"${formatear_monto_ar(t.monto)} · {t.fecha:%d/%m}"

    if accion in ("documento", "inversion", "propia", "ignorar"):
        estado = accion
    else:
        rec = None
        if accion == "recurrente":
            rec = queries.obtener_recurrente_por_id(regla["recurrente_id"])
            if rec and not rec.get("activo"):
                rec = None
        # Un reintento después de un corte encuentra su propio gasto: no es un duplicado.
        propio = queries.gasto_por_email(email_id)
        previo = None if propio else _gasto_ya_registrado(t.monto, t.fecha, rec and rec["id"])
        if previo:
            estado, gasto = "gasto", previo
            if rec:
                _vincular_si_falta(previo, rec, previo["fecha"])
            nombre = previo.get("comercio") or previo.get("descripcion")
            aviso = (f"🔁 *Transferencia ya registrada*\n• {_md(t.destinatario)}\n• {linea}\n"
                     f"• Es el gasto {_md(nombre)} del {_dia(previo['fecha'])}. No creé otro.")
        elif rec and (propio or _es_el_pago_del_fijo(t, rec)):
            estado, gasto = "gasto", _registrar_fijo(email_id, t, rec)
            aviso = f"🏦 *{_md(rec['descripcion'])} registrada*\n• {linea}\n• Leída del mail de BBVA"

    queries.insertar_transferencia({
        "email_message_id": email_id, "fecha": t.fecha.isoformat(), "hora": t.hora.isoformat(),
        "destinatario": t.destinatario, "cuil": t.cuil, "monto": t.monto,
        "referencia": t.referencia, "motivo": t.motivo, "concepto": t.concepto,
        "estado": estado, "gasto_id": gasto["id"] if gasto else None,
    })
    logger.info("Transferencia del %s guardada como '%s'", t.fecha, estado)
    return aviso


# ──────────────────────────────────────────────
# Pregunta por Telegram
# ──────────────────────────────────────────────

def _md(texto: str | None) -> str:
    from bot.tools.alertas import escapar_md
    return escapar_md(texto or "?")


def _dia(fecha_iso: str) -> str:
    return date.fromisoformat(str(fecha_iso)).strftime("%d/%m")


def texto_pregunta(fila: dict) -> str:
    detalle = " · ".join(x for x in (fila.get("motivo"), fila.get("concepto")) if x)
    return (
        f"🏦 *¿Esta transferencia es un gasto?*\n"
        f"• *{_md(fila['destinatario'])}*\n"
        f"• ${formatear_monto_ar(float(fila['monto']))} · {_dia(fila['fecha'])}"
        + (f"\n• {_md(detalle)}" if detalle else "")
    )


def teclado_pregunta(transferencia_id: str):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Gasto", callback_data=f"tr:g:{transferencia_id}"),
         InlineKeyboardButton("❌ No es gasto", callback_data=f"tr:n:{transferencia_id}")],
        [InlineKeyboardButton("🔕 Siempre ignorar a este destinatario",
                              callback_data=f"tr:i:{transferencia_id}")],
    ])


def marcar_preguntada(transferencia_id: str) -> None:
    queries.actualizar_transferencia(
        transferencia_id, {"preguntada_at": datetime.now(timezone.utc).isoformat()}
    )


def procesar_callback(data: str) -> str:
    """Resuelve un botón "tr:{accion}:{id}". Devuelve el texto que lo reemplaza."""
    partes = data.split(":")
    if len(partes) != 3 or partes[1] not in ("g", "n", "i"):
        return "Acción desconocida."
    _, accion, transferencia_id = partes

    fila = queries.obtener_transferencia(transferencia_id)
    if fila is None:
        return "No encontré esa transferencia. No hice nada."
    resumen = f"*{_md(fila['destinatario'])}* · ${formatear_monto_ar(float(fila['monto']))}"
    if fila["estado"] != "pendiente":
        return f"{resumen}\nYa la habías resuelto. No cambié nada."

    if accion == "n":
        queries.actualizar_transferencia(transferencia_id, {"estado": "no_gasto"})
        return f"{resumen}\nAnotada como *no es gasto*."

    if accion == "i":
        queries.guardar_regla_transferencia(
            {"cuil": fila["cuil"], "nombre": fila["destinatario"], "accion": "ignorar"}
        )
        queries.actualizar_transferencia(transferencia_id, {"estado": "ignorar"})
        return f"{resumen}\n🔕 No te pregunto más por este destinatario."

    # Pudo cargarse por otro lado entre la pregunta y el toque.
    propio = queries.gasto_por_email(fila["email_message_id"])
    previo = None if propio else _gasto_ya_registrado(
        float(fila["monto"]), date.fromisoformat(fila["fecha"]))
    if previo:
        queries.actualizar_transferencia(
            transferencia_id, {"estado": "gasto", "gasto_id": previo["id"]})
        nombre = previo.get("comercio") or previo.get("descripcion")
        return (f"{resumen}\n🔁 Ya estaba cargada: es el gasto {_md(nombre)} "
                f"del {_dia(previo['fecha'])}. No creé otro.")

    anterior = queries.ultimo_gasto_a_cuil(fila["cuil"])
    categoria = (anterior or {}).get("categoria") or CATEGORIA_DEFAULT
    gasto = _crear_gasto(
        fila["email_message_id"],
        descripcion=fila.get("concepto") or f"Transferencia a {fila['destinatario']}",
        comercio=fila["destinatario"], monto=float(fila["monto"]),
        categoria=categoria, fecha=fila["fecha"],
    )
    queries.actualizar_transferencia(transferencia_id, {"estado": "gasto", "gasto_id": gasto["id"]})
    return (f"{resumen}\n✅ Gasto registrado en {_md(categoria)}. "
            f"Si va en otra categoría, cambiala desde la web.")
