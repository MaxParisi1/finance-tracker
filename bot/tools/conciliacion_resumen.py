"""
Concilia un resumen de tarjeta contra los gastos ya registrados.

Es una función pura: recibe el resumen parseado y los gastos candidatos, y
devuelve qué pasó con cada movimiento. No escribe nada; lo que se carga lo
decide el usuario en la pantalla de conciliación.

Un movimiento del resumen coincide con un gasto si tienen la misma moneda, el
monto exacto al centavo y una fecha cercana. El nombre del comercio solo
desempata: el aviso y el resumen lo escriben distinto ("Mapfre Seguros Sa"
contra "MAPFRE SEGUROS0411417538070-004-000"). Cada gasto se usa una sola vez.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from rapidfuzz import fuzz

from bot.tools.resumen_bbva import Movimiento, Resumen

# Ventana de fechas entre el consumo del resumen y el gasto registrado. El aviso
# lleva la fecha de autorización, que puede quedar unos días antes o después de
# la que imprime el resumen.
DIAS_ANTES = 3
DIAS_DESPUES = 5
# Una cuota se imprime con la fecha de la compra original; el gasto de la cuota
# se registra en el mes en curso. Se la busca dentro del período del resumen.
MARGEN_PERIODO = 7

# Estados de cada movimiento
COINCIDE = "coincide"
FALTA = "falta"
IMPUESTO = "impuesto"
PERCEPCION = "percepcion"          # DB.RG 5617: se reintegra si el saldo en USD se paga en USD
REINTEGRO = "reintegro"            # CR.RG 5617 y otros créditos que no son pagos
PAGO = "pago"                      # pagos del resumen anterior: no son gastos
CUOTA_REGISTRADA = "cuota_registrada"  # cuota de una compra que se registró por el total
BONIFICACION = "bonificacion"      # descuento sobre un consumo del mismo resumen (mismo cupón)
OTRA_MONEDA = "otra_moneda"        # registrado en pesos, el resumen lo cobra en dólares

# Un consumo en dólares registrado en pesos: el cambio implícito tiene que
# quedar cerca del oficial, y el nombre tiene que parecerse (el monto no es
# exacto, así que no alcanza solo con la fecha).
TOLERANCIA_CAMBIO = Decimal("0.15")
NOMBRE_OTRA_MONEDA = 80

_PERCEPCION_RE = re.compile(r"^DB\.?RG\s*5617", re.IGNORECASE)
_REINTEGRO_RE = re.compile(r"^CR\.?RG\s*5617", re.IGNORECASE)


@dataclass(frozen=True)
class Resultado:
    movimiento: Movimiento
    estado: str
    # Para una bonificación: el gasto del consumo al que se descuenta (None si
    # ese consumo todavía no está registrado).
    gasto_id: str | None = None
    # Para una bonificación: el índice del consumo que la generó.
    aplica_a: int | None = None


@dataclass(frozen=True)
class Conciliacion:
    resultados: list[Resultado]
    # Gastos de la tarjeta con fecha dentro del período que no aparecen en el
    # resumen: un reverso, o algo que entra en el resumen siguiente.
    sin_movimiento: list[dict]


def es_de_la_tarjeta(g: dict, sufijo: str) -> bool:
    """
    El campo `tarjeta` se escribió de varias formas a lo largo del tiempo
    ("BBVA Visa 1670", "Visa Credito 1670", "Visa Crédito 1670"); lo estable
    son los últimos cuatro dígitos.
    """
    return re.search(rf"\b{re.escape(sufijo)}$", (g.get("tarjeta") or "").strip()) is not None


def es_candidato(g: dict, sufijo: str) -> bool:
    """De esta tarjeta, o de crédito sin tarjeta asignada (planes de cuotas)."""
    if es_de_la_tarjeta(g, sufijo):
        return True
    return not g.get("tarjeta") and (g.get("medio_pago") or "").startswith("credito")


def _clasificar(m: Movimiento) -> str | None:
    """Estado de los movimientos que no se buscan entre los gastos."""
    if m.seccion == "pago":
        return REINTEGRO if _REINTEGRO_RE.match(m.descripcion) else PAGO
    if m.seccion == "impuesto":
        return PERCEPCION if _PERCEPCION_RE.match(m.descripcion) else IMPUESTO
    return None


def es_bonificacion(m: Movimiento) -> bool:
    return m.seccion == "consumo" and m.monto < 0 and m.descripcion.upper().startswith("BONIF")


def _monto(g: dict) -> Decimal:
    return Decimal(str(g.get("monto_original") or 0)).quantize(Decimal("0.01"))


def _fecha(g: dict) -> date:
    return date.fromisoformat(str(g["fecha"])[:10])


def limpiar_descripcion(texto: str) -> str:
    """
    La descripción del resumen sin lo que cambia de un mes a otro: códigos de
    orden, números de cliente y el monto en dólares que algunos comercios
    agregan al final.

    Caso real: YouTube se cobra como "GOOGLE *YouTubeP P1p8Hdgx USD 3,00" un
    mes y "GOOGLE *YouTubeP P1pXIVvW USD 2,94" el siguiente; el alias que se
    aprendió con el primero no servía para el segundo.
    """
    texto = re.sub(r"\s+USD\s*[\d.,]+\s*$", "", texto, flags=re.IGNORECASE)
    palabras = [
        p for p in texto.split()
        if not (len(p) >= 5 and re.search(r"\d", p)) and not re.fullmatch(r"[-/.]?\d{1,2}", p)
    ]
    return " ".join(palabras) or texto.strip()


def _normalizar(texto: str) -> str:
    texto = re.sub(r"\bC\.\d{2}/\d{2}\b", " ", texto.lower())
    texto = re.sub(r"[^a-z0-9 ]", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


def _ventana(m: Movimiento, r: Resumen) -> tuple[date, date]:
    if m.cuota_actual:
        return r.cierre_anterior - timedelta(days=MARGEN_PERIODO), r.cierre + timedelta(days=MARGEN_PERIODO)
    return m.fecha - timedelta(days=DIAS_ANTES), m.fecha + timedelta(days=DIAS_DESPUES)


def _candidatos(m: Movimiento, r: Resumen, gastos: list[dict], usados: set[str]) -> list[dict]:
    desde, hasta = _ventana(m, r)
    return [
        g for g in gastos
        if g["id"] not in usados
        and (g.get("moneda") or "ARS").upper() == m.moneda
        and _monto(g) == m.monto
        and desde <= _fecha(g) <= hasta
    ]


def _compra_en_cuotas(m: Movimiento, gastos: list[dict]) -> dict | None:
    """
    El gasto registrado por el TOTAL de la compra de la que esta línea es una cuota.

    Caso real: el aviso de "MODOQRI*ANTONIO LU" llegó por $60.997,99 y el
    resumen lo cobra en 3 cuotas de $20.332,67 (la primera) y $20.332,66. El
    redondeo de cada cuota deja unos centavos de diferencia contra el total.
    La cuota lleva la fecha de la compra original, así que esa fecha es la que
    se busca.
    """
    if not m.cuota_actual or not m.cuotas_total or m.cuotas_total < 2:
        return None
    total = m.monto * m.cuotas_total
    tolerancia = Decimal("0.01") * m.cuotas_total
    desde, hasta = m.fecha - timedelta(days=DIAS_ANTES), m.fecha + timedelta(days=DIAS_DESPUES)
    opciones = [
        g for g in gastos
        if (g.get("moneda") or "ARS").upper() == m.moneda
        and abs(_monto(g) - total) <= tolerancia
        and desde <= _fecha(g) <= hasta
    ]
    return max(opciones, key=lambda g: _puntaje(m, g)) if opciones else None


def _puntaje(m: Movimiento, g: dict) -> tuple:
    """Mayor es mejor: primero el nombre, después la cercanía de la fecha."""
    nombre = fuzz.token_set_ratio(_normalizar(m.descripcion), _normalizar(g.get("comercio") or g.get("descripcion") or ""))
    return (nombre, -abs((_fecha(g) - m.fecha).days))


def _registrado_en_pesos(
    m: Movimiento, gastos: list[dict], usados: set[str], sufijo: str, dolar: Decimal,
) -> dict | None:
    """
    El gasto en pesos que registró este consumo en dólares.

    Caso real: el aviso de Visa del 14/11 trajo YouTube Premium por $4.499 y el
    resumen lo cobra como US$ 2,94 (un cambio implícito de $1.530, cerca del
    oficial). Sin esto quedaba "falta" en dólares y "registrado que no aparece"
    en pesos: el mismo cobro dos veces.
    """
    if m.moneda != "USD" or m.monto <= 0:
        return None
    desde, hasta = m.fecha - timedelta(days=DIAS_ANTES), m.fecha + timedelta(days=DIAS_DESPUES)
    nombre = _normalizar(limpiar_descripcion(m.descripcion))
    opciones = []
    for g in gastos:
        if (g["id"] in usados or (g.get("moneda") or "ARS").upper() != "ARS"
                or not es_de_la_tarjeta(g, sufijo) or not desde <= _fecha(g) <= hasta):
            continue
        cambio = _monto(g) / m.monto
        if abs(cambio - dolar) > dolar * TOLERANCIA_CAMBIO:
            continue
        comercio = _normalizar(g.get("comercio") or g.get("descripcion") or "")
        if min(fuzz.token_set_ratio(nombre, comercio), fuzz.partial_ratio(nombre, comercio)) < NOMBRE_OTRA_MONEDA:
            continue
        opciones.append(g)
    # Ante dos candidatos no se elige: queda para que lo decida el usuario.
    return opciones[0] if len(opciones) == 1 else None


def conciliar(
    resumen: Resumen, gastos: list[dict], sufijo: str, dolar: Decimal | None = None,
) -> Conciliacion:
    """
    `gastos` son los candidatos: los de esta tarjeta y los de crédito sin
    tarjeta asignada (los planes de cuotas se registran así).

    `dolar` es el oficial del día. Sin él no se buscan consumos en dólares
    registrados en pesos.

    Se asigna primero a los movimientos con menos candidatos, para que uno
    ambiguo no le robe el gasto a uno que solo tiene esa opción.
    """
    estados: dict[int, Resultado] = {}
    pendientes: list[int] = []
    bonificaciones: list[int] = []
    for i, m in enumerate(resumen.movimientos):
        fijo = _clasificar(m)
        if fijo:
            estados[i] = Resultado(m, fijo)
        elif es_bonificacion(m):
            bonificaciones.append(i)
        else:
            pendientes.append(i)

    usados: set[str] = set()
    opciones = {i: _candidatos(resumen.movimientos[i], resumen, gastos, usados) for i in pendientes}
    for i in sorted(pendientes, key=lambda i: (len(opciones[i]), i)):
        m = resumen.movimientos[i]
        libres = [g for g in opciones[i] if g["id"] not in usados]
        if not libres:
            compra = _compra_en_cuotas(m, [g for g in gastos if g["id"] not in usados])
            if compra:
                usados.add(compra["id"])
                estados[i] = Resultado(m, CUOTA_REGISTRADA, gasto_id=compra["id"])
            else:
                estados[i] = Resultado(m, FALTA)
            continue
        elegido = max(libres, key=lambda g: _puntaje(m, g))
        usados.add(elegido["id"])
        estados[i] = Resultado(m, COINCIDE, gasto_id=elegido["id"])

    if dolar:
        for i in pendientes:
            if estados[i].estado != FALTA:
                continue
            m = resumen.movimientos[i]
            gasto = _registrado_en_pesos(m, gastos, usados, sufijo, Decimal(str(dolar)))
            if gasto:
                usados.add(gasto["id"])
                estados[i] = Resultado(m, OTRA_MONEDA, gasto_id=gasto["id"])

    # Una bonificación lleva el mismo cupón que el consumo que descuenta
    # ("BONIF. CONSUMO OPENPAY*MILAGRANJAS 001015" contra "OPENPAY*MILAGRANJAS
    # 001015"). Se resta de ese gasto en vez de cargarse como un gasto negativo.
    for i in bonificaciones:
        m = resumen.movimientos[i]
        origen = next(
            (j for j in pendientes
             if m.cupon and resumen.movimientos[j].cupon == m.cupon and resumen.movimientos[j].monto > 0),
            None,
        )
        gasto = estados[origen].gasto_id if origen is not None and estados[origen].estado == COINCIDE else None
        estados[i] = Resultado(m, BONIFICACION if origen is not None else FALTA, gasto_id=gasto, aplica_a=origen)

    # Solo los que son de ESTA tarjeta: un gasto sin tarjeta asignada no se
    # puede atribuir a ningún resumen, y aparecería sobrando en todos.
    desde, hasta = resumen.cierre_anterior + timedelta(days=1), resumen.cierre
    sin_movimiento = [
        g for g in gastos
        if g["id"] not in usados and desde <= _fecha(g) <= hasta
        and es_de_la_tarjeta(g, sufijo)
    ]
    return Conciliacion([estados[i] for i in range(len(resumen.movimientos))], sin_movimiento)


def ventana_de_busqueda(resumen: Resumen) -> tuple[date, date]:
    """Rango de fechas de gastos que hay que traer para conciliar este resumen."""
    fechas = [m.fecha for m in resumen.movimientos] + [resumen.cierre_anterior]
    return min(fechas) - timedelta(days=MARGEN_PERIODO), resumen.cierre + timedelta(days=MARGEN_PERIODO)
