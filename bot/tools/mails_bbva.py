"""
Lectura de los avisos de avisos@bbva.com.ar: transferencias, resumen disponible
y débito del préstamo.

Solo texto → datos, sin base ni Telegram. Son mails de plantilla fija, así que
van por regex y sin LLM: si BBVA cambia el formato se rechaza el mail y se
avisa, no se adivina un importe.
"""

import html
import re
from dataclasses import dataclass
from datetime import date, time

from bot.tools.montos import MontoInvalido, parse_fecha_ar, parse_monto_ar

__all__ = ["DebitoPrestamo", "FormatoDesconocido", "ResumenDisponible", "Transferencia",
           "TransferenciaRecibida", "parsear_debito_prestamo", "parsear_resumen_disponible",
           "parsear_transferencia", "parsear_transferencia_recibida", "texto_plano"]


class FormatoDesconocido(ValueError):
    """El mail no tiene la forma esperada. No se guarda nada."""


@dataclass(frozen=True)
class Transferencia:
    destinatario: str
    cuil: str
    monto: float
    fecha: date
    hora: time
    referencia: str
    motivo: str | None
    concepto: str | None


@dataclass(frozen=True)
class ResumenDisponible:
    cuenta_final: str   # últimos 4 dígitos del número de cuenta
    vencimiento: date
    saldo_ars: float
    saldo_usd: float
    pago_minimo: float


@dataclass(frozen=True)
class DebitoPrestamo:
    monto: float        # cuota del crédito + seguro de incendio, todo junto
    vencimiento: date


@dataclass(frozen=True)
class TransferenciaRecibida:
    origen: str
    monto: float
    fecha: date


def texto_plano(cuerpo_html: str) -> str:
    """HTML → texto en una línea. Saca <style>, que en estos mails es casi todo."""
    sin_estilos = re.sub(r"(?is)<(style|head|script)\b.*?</\1>", " ", cuerpo_html or "")
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", sin_estilos))).strip()


# El mail trae los datos dos veces: una tabla para escritorio, con las etiquetas
# de a pares ("Destinatario Fecha y hora ..."), y otra para celular con cada
# etiqueta seguida de su valor. Se lee la segunda.
_TRANSFERENCIA_RE = re.compile(
    r"Destinatario (?!Fecha y hora)(?P<destinatario>.{1,120}?) "
    r"CUI[LT] (?P<cuil>\d{2}-?\d{8}-?\d) "
    r"Importe \$ ?(?P<monto>[\d.]+,\d{2}) "
    r"Fecha y hora (?P<fecha>\d{2}/\d{2}/\d{4}) ?- ?(?P<hora>\d{2}):(?P<minuto>\d{2}) "
    r"N[úu]mero de referencia (?P<referencia>\d+)"
    r"(?: Motivo (?P<motivo>.{1,80}?))?"
    r"(?: Concepto (?P<concepto>.{1,120}?))?"
    r" Si no fuiste vos"
)

_RESUMEN_RE = re.compile(
    r"N[úu]mero de cuenta \*+ ?(?P<cuenta>\d{4}) "
    r"Fecha de vencimiento (?P<vencimiento>\d{2}-\d{2}-\d{4}) "
    r"Saldo en pesos (?P<ars>-?[\d.]+,\d{2}) "
    r"Saldo en d[óo]lares (?P<usd>-?[\d.]+,\d{2}) "
    r"Pago m[íi]nimo (?P<minimo>-?[\d.]+,\d{2})"
)


_PRESTAMO_RE = re.compile(
    r"La cuota \d+ de su pr[ée]stamo hipotecario \S+, por ars (?P<monto>[\d.]+,\d{2}), "
    r"vence el (?P<vencimiento>\d{2}/\d{2}/\d{4})"
)


def parsear_debito_prestamo(cuerpo: str) -> DebitoPrestamo:
    m = _PRESTAMO_RE.search(texto_plano(cuerpo))
    if not m:
        raise FormatoDesconocido("no encontré la cuota del préstamo en el mail")
    try:
        return DebitoPrestamo(parse_monto_ar(m["monto"]), parse_fecha_ar(m["vencimiento"]))
    except (MontoInvalido, ValueError) as e:
        raise FormatoDesconocido(str(e)) from e


def parsear_transferencia(cuerpo_html: str) -> Transferencia:
    texto = texto_plano(cuerpo_html)
    m = _TRANSFERENCIA_RE.search(texto)
    if not m:
        raise FormatoDesconocido("no encontré los datos de la transferencia en el mail")
    try:
        monto = parse_monto_ar(m["monto"])
        fecha = parse_fecha_ar(m["fecha"])
        hora = time(int(m["hora"]), int(m["minuto"]))
    except (MontoInvalido, ValueError) as e:
        raise FormatoDesconocido(str(e)) from e
    if monto <= 0:
        raise FormatoDesconocido(f"importe inesperado: {m['monto']}")
    return Transferencia(
        destinatario=m["destinatario"].strip(), cuil=m["cuil"].replace("-", ""),
        monto=monto, fecha=fecha, hora=hora, referencia=m["referencia"],
        motivo=m["motivo"], concepto=m["concepto"],
    )


_RECIBIDA_RE = re.compile(
    r"Titular de la cuenta (?P<origen>.{1,120}?) "
    r"Importe \$ ?(?P<monto>[\d.]+,\d{2}) "
    r"Cuenta de origen \d+ "
    r"Fecha (?P<fecha>\d{2}/\d{2}/\d{4})"
)


def parsear_transferencia_recibida(cuerpo_html: str) -> TransferenciaRecibida:
    m = _RECIBIDA_RE.search(texto_plano(cuerpo_html))
    if not m:
        raise FormatoDesconocido("no encontré los datos de la transferencia recibida")
    try:
        monto, fecha = parse_monto_ar(m["monto"]), parse_fecha_ar(m["fecha"])
    except (MontoInvalido, ValueError) as e:
        raise FormatoDesconocido(str(e)) from e
    if monto <= 0:
        raise FormatoDesconocido(f"importe inesperado: {m['monto']}")
    return TransferenciaRecibida(origen=m["origen"].strip(), monto=monto, fecha=fecha)


def parsear_resumen_disponible(cuerpo_html: str) -> ResumenDisponible:
    m = _RESUMEN_RE.search(texto_plano(cuerpo_html))
    if not m:
        raise FormatoDesconocido("no encontré saldo y vencimiento en el mail")
    try:
        return ResumenDisponible(
            cuenta_final=m["cuenta"],
            vencimiento=parse_fecha_ar(m["vencimiento"]),
            saldo_ars=parse_monto_ar(m["ars"]),
            saldo_usd=parse_monto_ar(m["usd"]),
            pago_minimo=parse_monto_ar(m["minimo"]),
        )
    except (MontoInvalido, ValueError) as e:
        raise FormatoDesconocido(str(e)) from e
