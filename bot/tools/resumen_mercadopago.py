"""
Parser del resumen de la tarjeta de crédito de Mercado Pago.

Mismo criterio que el de BBVA (`resumen_bbva`): determinista, sin LLM, y solo
devuelve algo si lo que leyó reproduce al centavo los totales del propio
resumen:

  - las líneas de cada sección del detalle suman su Subtotal,
  - cada sección suma lo mismo que su renglón del Consolidado, y
  - saldo anterior + consumos + financiaciones + impuestos + pagos + ajustes
    == total a pagar, por moneda.

Si algo no cierra, o aparece una línea con importe que no se sabe leer, se
rechaza el resumen entero (`ResumenInvalido`).

Diferencias con BBVA que el parser resuelve:

  - Cada importe lleva su moneda adelante ("$ 82.546,77", "US$ 0,00"): la
    moneda sale de ese símbolo, no de la posición.
  - No hay número de cuenta: el resumen se identifica por el emisor
    (`CUENTA`). Las compras con esta tarjeta no llegan por mail, así que no hay
    otra fuente con la que confundirlo.
  - Ninguna fecha trae año ("26/nov", "Cierre actual 1 de diciembre"). El año
    se deduce de una fecha de referencia (cuándo se subió el PDF): el cierre es
    la última fecha con ese día y mes que no es posterior a la referencia, el
    vencimiento la primera desde el cierre, y cada movimiento la última que no
    es posterior al cierre.
  - No imprime el cierre anterior: se estima un mes antes del actual. Solo
    sirve para acotar la búsqueda de gastos.
  - Las cuotas van en su propia columna ("1 de 3") y la operación es el cupón.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from bot.tools.resumen_bbva import LineaPdf, Movimiento, Palabra, Resumen, ResumenInvalido, lineas_de_pdf

# Lo que se guarda en `tarjetas.cuenta` para esta tarjeta (migración 020).
CUENTA = "mercadopago"

MESES = {
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "ago": 8, "sep": 9, "set": 9, "oct": 10, "nov": 11, "dic": 12,
}
_MESES_LARGOS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
    "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
}

_FECHA_RE = re.compile(r"^(\d{1,2})/([a-záéíóú]{3})$", re.IGNORECASE)
_NUMERO_RE = re.compile(r"^-?\d{1,3}(?:\.\d{3})*,\d{2}$")
_MONEDAS = {"$": "ARS", "US$": "USD"}
_OPERACION_RE = re.compile(r"^\d{5,}$")

# Renglones del Consolidado (portada). Todos tienen que estar.
_CONSOLIDADO = {
    "saldo del periodo anterior": "saldo_anterior",
    "consumos": "consumo",
    "financiaciones": "financiacion",
    "impuestos e intereses": "impuesto",
    "pagos anticipados": "pago",
    "ajustes y devoluciones": "ajuste",
    "total a pagar": "total",
}

# Encabezados de sección del detalle. "Impuestos e intereses" lleva pegada la
# llamada a la nota al pie ("intereses1").
_SECCIONES = (
    (re.compile(r"^consumos$"), "consumo"),
    (re.compile(r"^impuestos e intereses\W*\d?$"), "impuesto"),
    (re.compile(r"^pagos anticipados$"), "pago"),
    (re.compile(r"^ajustes y devoluciones$"), "ajuste"),
)


def es_mercadopago(lineas: list[LineaPdf]) -> bool:
    textos = [l.texto for l in lineas]
    return (
        any("Mercado Pago" in t for t in textos)
        and any(t.strip() == "DETALLE DE MOVIMIENTOS" for t in textos)
        and any(t.startswith("Cierre actual") for t in textos)
    )


# ──────────────────────────────────────────────
# Importes y fechas
# ──────────────────────────────────────────────

def _importes(linea: LineaPdf) -> tuple[list[Palabra], list[tuple[str, Decimal]]]:
    """
    Separa la línea en (palabras que no son importes, importes con su moneda).

    Un importe es un símbolo de moneda seguido de un número. Un número suelto
    (la operación, una cuota, "USD 20,00" en una descripción) no es importe.
    El signo puede ir pegado al símbolo ("-$") o al número ("-1.234,56").
    """
    palabras = linea.palabras
    resto: list[Palabra] = []
    montos: list[tuple[str, Decimal]] = []
    i = 0
    while i < len(palabras):
        simbolo = palabras[i].texto
        negativo = simbolo.startswith("-")
        moneda = _MONEDAS.get(simbolo.lstrip("-"))
        if moneda and i + 1 < len(palabras) and _NUMERO_RE.match(palabras[i + 1].texto):
            numero = palabras[i + 1].texto
            valor = Decimal(numero.replace(".", "").replace(",", "."))
            montos.append((moneda, -valor if negativo else valor))
            i += 2
            continue
        resto.append(palabras[i])
        i += 1
    return resto, montos


def _por_moneda(montos: list[tuple[str, Decimal]], linea: LineaPdf) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for moneda, valor in montos:
        if moneda in out:
            raise ResumenInvalido(f"Dos importes en {moneda}: {linea.texto!r}")
        out[moneda] = valor
    return out


def _ultima_no_posterior(dia: int, mes: int, tope: date) -> date:
    """La última fecha con ese día y mes que no es posterior a `tope`."""
    for anio in range(tope.year, tope.year - 5, -1):
        try:
            f = date(anio, mes, dia)
        except ValueError:
            continue  # 29/feb en un año no bisiesto
        if f <= tope:
            return f
    raise ResumenInvalido(f"Fecha imposible: {dia}/{mes}")


def _primera_desde(dia: int, mes: int, desde: date) -> date:
    for anio in range(desde.year, desde.year + 5):
        try:
            f = date(anio, mes, dia)
        except ValueError:
            continue
        if f >= desde:
            return f
    raise ResumenInvalido(f"Fecha imposible: {dia}/{mes}")


def _mes_anterior(f: date) -> date:
    anio, mes = (f.year, f.month - 1) if f.month > 1 else (f.year - 1, 12)
    for dia in range(f.day, 27, -1):
        try:
            return date(anio, mes, dia)
        except ValueError:
            continue
    return date(anio, mes, min(f.day, 28))


def _dia_mes_largo(texto: str, etiqueta: str) -> tuple[int, int]:
    m = re.search(rf"{etiqueta} (\d{{1,2}}) de ([a-záéíóú]+)", texto, re.IGNORECASE)
    if not m or m.group(2).lower() not in _MESES_LARGOS:
        raise ResumenInvalido(f"No pude leer la fecha de {etiqueta!r} en {texto!r}")
    return int(m.group(1)), _MESES_LARGOS[m.group(2).lower()]


# ──────────────────────────────────────────────
# Parser
# ──────────────────────────────────────────────

def parsear(lineas: list[LineaPdf], referencia: date) -> Resumen:
    """
    Arma el resumen y lo valida contra sus propios totales.

    `referencia` es una fecha no anterior al cierre (cuándo se subió el PDF):
    de ella sale el año, que el resumen no imprime.
    """
    consolidado = _consolidado(lineas)
    cierre, vencimiento = _fechas(lineas, referencia)

    movimientos: list[Movimiento] = []
    por_seccion: dict[int, str] = {}   # índice del movimiento → sección del resumen
    subtotales: dict[str, dict[str, Decimal]] = {}
    total_detalle: dict[str, Decimal] | None = None
    seccion: str | None = None
    desde_subtotal: list[int] = []     # movimientos desde el último Subtotal
    en_detalle = False

    for linea in lineas:
        texto = linea.texto.strip()
        bajo = texto.lower()
        if not en_detalle:
            en_detalle = texto == "DETALLE DE MOVIMIENTOS"
            continue
        if texto.startswith("INFORMACIÓN ADICIONAL"):
            break

        nueva = next((s for patron, s in _SECCIONES if patron.match(bajo)), None)
        if nueva == seccion:
            continue  # el encabezado repetido al pasar de página
        if nueva:
            if desde_subtotal:
                raise ResumenInvalido(f"La sección {seccion!r} no cerró con un Subtotal")
            seccion = nueva
            continue

        resto, montos = _importes(linea)
        if not montos:
            continue  # encabezados de columnas, "Con tarjeta virtual", notas al pie

        importes = _por_moneda(montos, linea)
        if bajo.startswith("subtotal"):
            if seccion is None:
                raise ResumenInvalido(f"Subtotal fuera de una sección: {texto!r}")
            _validar_subtotal(seccion, importes, [movimientos[i] for i in desde_subtotal])
            acumulado = subtotales.setdefault(seccion, {})
            for moneda, valor in importes.items():
                acumulado[moneda] = acumulado.get(moneda, Decimal(0)) + valor
            desde_subtotal = []
            continue
        if bajo.startswith("total a pagar"):
            total_detalle = importes
            continue

        fecha = _FECHA_RE.match(resto[0].texto) if resto else None
        if fecha is None or seccion is None:
            raise ResumenInvalido(f"Línea con importe que no sé leer: {texto!r}")
        if len(importes) != 1:
            raise ResumenInvalido(f"Movimiento con importe en las dos monedas: {texto!r}")
        mes = MESES.get(fecha.group(2).lower())
        if mes is None:
            raise ResumenInvalido(f"Mes desconocido en {texto!r}")

        movimientos.append(_movimiento(seccion, int(fecha.group(1)), mes, cierre, [p.texto for p in resto[1:]], importes))
        por_seccion[len(movimientos) - 1] = seccion
        desde_subtotal.append(len(movimientos) - 1)

    if not en_detalle:
        raise ResumenInvalido("No encontré el DETALLE DE MOVIMIENTOS")
    if desde_subtotal:
        raise ResumenInvalido(f"La sección {seccion!r} no cerró con un Subtotal")
    if total_detalle is None:
        raise ResumenInvalido("No encontré el Total a pagar del detalle")

    movimientos = _validar(consolidado, subtotales, total_detalle, movimientos, por_seccion)

    return Resumen(
        red="mastercard",
        producto="Tarjeta de crédito Mercado Pago",
        cuenta=CUENTA,
        cierre=cierre,
        vencimiento=vencimiento,
        cierre_anterior=_mes_anterior(cierre),
        saldo_anterior=_completo(consolidado["saldo_anterior"]),
        saldo_actual=_completo(consolidado["total"]),
        movimientos=movimientos,
    )


def leer_resumen(pdf: bytes, referencia: date) -> Resumen:
    return parsear(lineas_de_pdf(pdf), referencia)


def _movimiento(
    seccion: str, dia: int, mes: int, cierre: date, palabras: list[str], importes: dict[str, Decimal],
) -> Movimiento:
    """
    Las columnas Cuota ("1 de 3") y Operación ("984739") van al final de la
    descripción, en ese orden. Las devoluciones son consumos negativos: así se
    revisan contra el gasto que devuelven, en vez de pasar como un pago.

    Una cuota lleva la fecha de la compra original, y la cuota k se cobra k-1
    resúmenes después de la primera: la compra no puede ser posterior a k-1
    meses antes del cierre. Sin esto, la cuota 14 de 18 de una compra de hace
    14 meses quedaría fechada este año.
    """
    cupon = cuota_actual = cuotas_total = None
    if seccion in ("consumo", "ajuste"):
        if palabras and _OPERACION_RE.match(palabras[-1]):
            cupon = palabras.pop()
        if (len(palabras) >= 4 and palabras[-2].lower() == "de"
                and palabras[-3].isdigit() and palabras[-1].isdigit()):
            cuota_actual, cuotas_total = int(palabras[-3]), int(palabras[-1])
            del palabras[-3:]
    if not palabras:
        raise ResumenInvalido(f"Movimiento sin descripción del {dia}/{mes}")
    tope = cierre
    for _ in range((cuota_actual or 1) - 1):
        tope = _mes_anterior(tope)
    fecha = _ultima_no_posterior(dia, mes, tope)
    (moneda, monto), = importes.items()
    return Movimiento(
        seccion="consumo" if seccion == "ajuste" else seccion,
        fecha=fecha, descripcion=" ".join(palabras), monto=monto, moneda=moneda,
        cupon=cupon, cuota_actual=cuota_actual, cuotas_total=cuotas_total,
    )


def _consolidado(lineas: list[LineaPdf]) -> dict[str, dict[str, Decimal]]:
    datos: dict[str, dict[str, Decimal]] = {}
    en_consolidado = False
    for linea in lineas:
        texto = linea.texto.strip()
        if texto == "Consolidado":
            en_consolidado = True
            continue
        if not en_consolidado:
            continue
        if texto == "DETALLE DE MOVIMIENTOS":
            break
        resto, montos = _importes(linea)
        clave = _CONSOLIDADO.get(" ".join(p.texto for p in resto).strip().lower())
        if clave and montos:
            datos[clave] = _por_moneda(montos, linea)
    faltan = set(_CONSOLIDADO.values()) - datos.keys()
    if faltan:
        raise ResumenInvalido(f"No encontré en el Consolidado: {', '.join(sorted(faltan))}")
    return datos


def _fechas(lineas: list[LineaPdf], referencia: date) -> tuple[date, date]:
    texto = next((l.texto for l in lineas if l.texto.startswith("Cierre actual")), None)
    if texto is None:
        raise ResumenInvalido("No encontré el ciclo de facturación (Cierre actual)")
    cierre = _ultima_no_posterior(*_dia_mes_largo(texto, "Cierre actual"), referencia)
    vencimiento = _primera_desde(*_dia_mes_largo(texto, "Vencimiento actual"), cierre)
    return cierre, vencimiento


# ──────────────────────────────────────────────
# Validación
# ──────────────────────────────────────────────

def _completo(importes: dict[str, Decimal]) -> dict[str, Decimal]:
    return {"ARS": importes.get("ARS", Decimal(0)), "USD": importes.get("USD", Decimal(0))}


def _suma(movimientos) -> dict[str, Decimal]:
    out = {"ARS": Decimal(0), "USD": Decimal(0)}
    for m in movimientos:
        out[m.moneda] += m.monto
    return out


def _validar_subtotal(seccion: str, subtotal: dict[str, Decimal], movimientos: list[Movimiento]) -> None:
    leido = _suma(movimientos)
    esperado = _completo(subtotal)
    for moneda in ("ARS", "USD"):
        if leido[moneda] != esperado[moneda]:
            raise ResumenInvalido(
                f"Los movimientos de {seccion} en {moneda} suman {leido[moneda]} "
                f"y el Subtotal dice {esperado[moneda]}"
            )


def _validar(
    consolidado: dict[str, dict[str, Decimal]],
    subtotales: dict[str, dict[str, Decimal]],
    total_detalle: dict[str, Decimal],
    movimientos: list[Movimiento],
    por_seccion: dict[int, str],
) -> list[Movimiento]:
    """
    Devuelve los movimientos, con pagos y ajustes en negativo si el resumen
    los imprime en positivo.

    El único resumen visto hasta ahora no tiene pagos ni ajustes, así que no se
    sabe con qué signo los imprime Mercado Pago. No se adivina: se prueba con
    el signo impreso y con el contrario, y vale el que hace cerrar el total.
    """
    for clave in ("consumo", "impuesto", "pago", "ajuste"):
        if _completo(subtotales.get(clave, {})) != _completo(consolidado[clave]):
            raise ResumenInvalido(
                f"El detalle de {clave} suma {_completo(subtotales.get(clave, {}))} "
                f"y el Consolidado dice {_completo(consolidado[clave])}"
            )
    if any(_completo(consolidado["financiacion"]).values()):
        raise ResumenInvalido(
            "El resumen trae financiaciones y todavía no sé cómo se detallan. "
            "No se cargó nada: pasale el PDF a Claude para sumar el formato."
        )
    if _completo(total_detalle) != _completo(consolidado["total"]):
        raise ResumenInvalido("El Total a pagar del Consolidado y del detalle no coinciden")

    total = _completo(consolidado["total"])
    fijo = {
        moneda: sum(_completo(consolidado[c])[moneda] for c in ("saldo_anterior", "consumo", "financiacion", "impuesto"))
        for moneda in ("ARS", "USD")
    }
    pagos, ajustes = _completo(consolidado["pago"]), _completo(consolidado["ajuste"])
    for signo_pagos, signo_ajustes in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
        if all(fijo[m] + signo_pagos * pagos[m] + signo_ajustes * ajustes[m] == total[m] for m in ("ARS", "USD")):
            break
    else:
        raise ResumenInvalido(
            f"Saldo anterior + consumos + impuestos + pagos + ajustes no da el total a pagar {total}"
        )

    signos = {"pago": signo_pagos, "ajuste": signo_ajustes}
    corregidos = []
    for i, m in enumerate(movimientos):
        signo = signos.get(por_seccion[i], 1)
        if signo == -1:
            m = Movimiento(**{**m.__dict__, "monto": -m.monto})
        corregidos.append(m)
    return corregidos
