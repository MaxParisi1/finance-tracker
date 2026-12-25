"""
Cartera de Balanz: lectura de los boletos, tenencia y valuación.

Todo determinista. Cada boleto se verifica contra sus propios totales y, si
algo no cierra, se rechaza el mail entero: una operación mal leída corre la
cartera para siempre.
"""

import html
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

import httpx

from bot.tools.mails_bbva import FormatoDesconocido, texto_plano
from bot.tools.montos import MontoInvalido, parse_fecha_ar

logger = logging.getLogger(__name__)

__all__ = ["Operacion", "Posicion", "calcular_posiciones", "parsear_boletos",
           "precios_actuales", "precios_viejos", "valuar"]


@dataclass(frozen=True)
class Operacion:
    fecha: date
    boleto: int
    tipo: str               # compra | venta
    ticker: str
    descripcion: str
    cantidad: float
    precio: float
    moneda: str             # ARS | USD (dólar MEP)
    neto: float
    liquidacion: date
    vencimiento: date | None


@dataclass(frozen=True)
class Posicion:
    ticker: str
    descripcion: str
    cantidad: float
    costo_ars: float | None
    precio_compra: float    # el último pagado en pesos, para controlar el de mercado
    vencimiento: date | None


# ──────────────────────────────────────────────
# Boletos
# ──────────────────────────────────────────────

_COLUMNAS = ["#Boleto", "Tipo", "Ticker", "Descripción", "Cant.", "Precio", "Bruto",
             "Arancel", "IVA", "Der. Mercado", "Neto", "Moneda", "Fecha Liqui."]
_MONEDAS = {"Pesos": "ARS", "Dólar MEP": "USD"}
_VENCIMIENTO_RE = re.compile(r"(?<!\d)(\d{2}/\d{2}/(?:20)?\d{2})(?!\d)")


def _numero(texto: str) -> float:
    """Número argentino con cualquier cantidad de decimales (los precios traen hasta 10)."""
    if not re.fullmatch(r"\d{1,3}(\.\d{3})*(,\d+)?|\d+(,\d+)?", texto):
        raise FormatoDesconocido(f"número inesperado: {texto!r}")
    return float(texto.replace(".", "").replace(",", "."))


def _importe(texto: str) -> tuple[str, float]:
    m = re.fullmatch(r"(\$|usd) ?(\S+)", texto)
    if not m:
        raise FormatoDesconocido(f"importe inesperado: {texto!r}")
    return ("ARS" if m[1] == "$" else "USD"), _numero(m[2])


def _vencimiento(descripcion: str) -> date | None:
    """Los bonos y letras traen la fecha en el nombre: "... CER V31/03/27 $ CG"."""
    fechas = _VENCIMIENTO_RE.findall(descripcion)
    if not fechas:
        return None
    dia, mes, anio = fechas[-1].split("/")
    return date(int(anio) if len(anio) == 4 else 2000 + int(anio), int(mes), int(dia))


def _celdas(fila: str, etiqueta: str) -> list[str]:
    return [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
            for c in re.findall(rf"(?is)<{etiqueta}\b[^>]*>(.*?)</{etiqueta}>", fila)]


def _operacion(fecha: date, celdas: list[str]) -> Operacion:
    (boleto, tipo, ticker, descripcion, cantidad, precio, bruto,
     arancel, iva, derechos, neto, moneda, liquidacion) = celdas

    if tipo not in ("COMPRA", "VENTA"):
        raise FormatoDesconocido(f"tipo de operación desconocido: {tipo!r}")
    if moneda not in _MONEDAS:
        raise FormatoDesconocido(f"moneda desconocida: {moneda!r}")

    cantidad_n = _numero(cantidad)
    (m_precio, precio_n), (m_bruto, bruto_n), (m_neto, neto_n) = map(_importe, (precio, bruto, neto))
    if {m_precio, m_bruto, m_neto} != {_MONEDAS[moneda]}:
        raise FormatoDesconocido(f"monedas mezcladas en el boleto {boleto}")

    # En dólares el IVA y los derechos se cobran aparte, en pesos: no van en el neto.
    cargos = sum(v for m, v in (_importe(c) for c in (arancel, iva, derechos) if c) if m == m_neto)
    esperado = bruto_n + cargos if tipo == "COMPRA" else bruto_n - cargos
    if abs(esperado - neto_n) > 0.05:
        raise FormatoDesconocido(f"el neto del boleto {boleto} no cierra")
    if abs(cantidad_n * precio_n / bruto_n - 1) > 0.002:
        # Algunos bonos cotizan cada 100 nominales y el boleto lo informa por unidad:
        # si algún día cambia, tiene que frenar acá y no multiplicar la cartera por 100.
        raise FormatoDesconocido(f"cantidad por precio no da el bruto en el boleto {boleto}")

    return Operacion(
        fecha=fecha, boleto=int(_numero(boleto)), tipo=tipo.lower(), ticker=ticker,
        descripcion=descripcion, cantidad=cantidad_n, precio=precio_n, moneda=m_neto,
        neto=neto_n, liquidacion=parse_fecha_ar(liquidacion), vencimiento=_vencimiento(descripcion),
    )


def parsear_boletos(cuerpo_html: str) -> list[Operacion]:
    m = re.search(r"concertadas el (\d{2}/\d{2}/\d{4})", texto_plano(cuerpo_html))
    tabla = re.search(r'(?is)<table[^>]*class="boleto".*?</table>', cuerpo_html or "")
    if not m or not tabla:
        raise FormatoDesconocido("no encontré la tabla de boletos")
    if _celdas(tabla[0], "th") != _COLUMNAS:
        raise FormatoDesconocido("cambiaron las columnas de la tabla de boletos")

    filas = [c for f in re.findall(r"(?is)<tr\b.*?</tr>", tabla[0]) if (c := _celdas(f, "td"))]
    if not filas or any(len(c) != len(_COLUMNAS) for c in filas):
        raise FormatoDesconocido("filas incompletas en la tabla de boletos")
    try:
        return [_operacion(parse_fecha_ar(m[1]), c) for c in filas]
    except (MontoInvalido, ValueError, ZeroDivisionError) as e:
        raise FormatoDesconocido(str(e)) from e


# ──────────────────────────────────────────────
# Tenencia
# ──────────────────────────────────────────────

def calcular_posiciones(operaciones: list[dict], hoy: date) -> list[Posicion]:
    """
    Qué queda en cartera, a costo promedio ponderado con comisiones incluidas.

    `operaciones` son filas de la base. Lo vencido no cuenta: el
    emisor ya lo pagó y no hay un boleto que lo diga.
    """
    estado: dict[str, dict] = {}
    # Dentro de un día, primero las compras: el número de boleto no garantiza el orden
    # de ejecución, y una venta antes que su compra dejaría títulos que ya no están.
    for op in sorted(operaciones, key=lambda o: (o["fecha"], o["tipo"] == "venta")):
        ticker, cantidad, neto = op["ticker"], float(op["cantidad"]), float(op["neto"])
        p = estado.setdefault(ticker, {"cantidad": 0.0, "costo": 0.0, "precio": 0.0})
        if op["tipo"] == "compra":
            p["cantidad"] += cantidad
            # Una compra en dólares deja el costo en pesos sin definir hasta vender todo.
            if op["moneda"] == "ARS" and p["costo"] is not None:
                p["costo"] += neto
            else:
                p["costo"] = None
            if op["moneda"] == "ARS":
                p["precio"] = float(op["precio"])
        else:
            if cantidad > p["cantidad"] + 1e-6:
                # Un CEDEAR que se dividió (ADBE, 2025): se vende más de lo que se compró.
                logger.warning("%s: venta de %s con %s en cartera", ticker, cantidad, p["cantidad"])
            resto = max(p["cantidad"] - cantidad, 0.0)
            if p["costo"] is not None and p["cantidad"]:
                p["costo"] *= resto / p["cantidad"]
            p["cantidad"] = resto
            if resto < 1e-6:
                p.update(cantidad=0.0, costo=0.0, precio=0.0)
        p["descripcion"] = op["descripcion"]
        p["vencimiento"] = date.fromisoformat(op["vencimiento"]) if op.get("vencimiento") else None

    return [
        Posicion(ticker, p["descripcion"], p["cantidad"],
                 None if p["costo"] is None else round(p["costo"], 2), p["precio"], p["vencimiento"])
        for ticker, p in sorted(estado.items())
        if p["cantidad"] > 0 and (p["vencimiento"] is None or p["vencimiento"] >= hoy)
    ]


# ──────────────────────────────────────────────
# Precios
# ──────────────────────────────────────────────

_URL_PRECIOS = "https://data912.com/live/"
# Bonos y letras cotizan cada 100 nominales; CEDEARs y acciones, por unidad.
_PANELES = {"arg_bonds": 100, "arg_notes": 100, "arg_corp": 100, "arg_cedears": 1, "arg_stocks": 1}

# Contra lo último que se pagó. Más lejos que esto es un error de unidad o de ticker.
FACTOR_MAXIMO = 5


def precios_actuales(tickers: set[str]) -> dict[str, float]:
    """Precio por unidad, en pesos, de los tickers que se encuentren."""
    precios: dict[str, float] = {}
    for panel, divisor in _PANELES.items():
        faltan = tickers - precios.keys()
        if not faltan:
            break
        try:
            respuesta = httpx.get(_URL_PRECIOS + panel, timeout=20)
            respuesta.raise_for_status()
            for fila in respuesta.json():
                if fila.get("symbol") in faltan and (fila.get("c") or 0) > 0:
                    precios[fila["symbol"]] = float(fila["c"]) / divisor
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            logger.exception("No pude leer los precios de %s", panel)
    return precios


def valuar(posiciones: list[Posicion], precios: dict[str, float],
           anteriores: dict[str, dict], hoy: date) -> list[dict]:
    """Filas de tenencias_diarias. Sin precio de hoy se usa el último, con su fecha."""
    filas = []
    for p in posiciones:
        precio, precio_al = precios.get(p.ticker), hoy.isoformat()
        if precio and p.precio_compra and not (
                1 / FACTOR_MAXIMO < precio / p.precio_compra < FACTOR_MAXIMO):
            logger.error("%s: precio descartado, %s contra %s de compra", p.ticker, precio, p.precio_compra)
            precio = None
        if not precio:
            previo = anteriores.get(p.ticker) or {}
            precio = float(previo["precio"]) if previo.get("precio") else None
            precio_al = previo.get("precio_al")
        filas.append({
            "fecha": hoy.isoformat(), "ticker": p.ticker, "descripcion": p.descripcion,
            "cantidad": p.cantidad, "costo_ars": p.costo_ars, "precio": precio,
            "precio_al": precio_al if precio else None,
            "valor_ars": round(p.cantidad * precio, 2) if precio else None,
            "vencimiento": p.vencimiento.isoformat() if p.vencimiento else None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
    return filas


# data912 repite el último cierre los feriados: si falta un precio, falló la fuente.
DIAS_PRECIO_VIEJO = 4


def precios_viejos(filas: list[dict], hoy: date) -> list[str]:
    """Tickers sin precio, o con uno que ya no sirve para decir cuánto valen."""
    return [f["ticker"] for f in filas if not f["precio_al"]
            or (hoy - date.fromisoformat(f["precio_al"])).days > DIAS_PRECIO_VIEJO]
