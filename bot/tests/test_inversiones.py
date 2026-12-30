"""Cartera de Balanz. La tabla copia la del mail real; las cantidades son inventadas."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from bot import balanz_poller
from bot.tools import inversiones as inv
from bot.tools.alertas import resetear_dedup
from bot.tools.mails_bbva import FormatoDesconocido

HOY = date(2026, 12, 25)
LETRA = ["12.702.592", "COMPRA", "X29E7",
         "LETRA DEL TESORO NACIONAL EN PESOS AJUSTADA POR CER A DTO CON VTO. 29/01/2027",
         "100.000", "$ 1,0529823939", "$ 105.298,24", "$ 105,30", "", "$ 1,05",
         "$ 105.404,59", "Pesos", "11/11/2026"]
CEDEAR_USD = ["6.877.515", "COMPRA", "MSFT", "CEDEAR MICROSOFT CORP. ESCRIT.", "12", "usd 12,50",
              "usd 150,00", "usd 0,90", "$ 173,06", "$ 96,95", "usd 150,90", "Dólar MEP", "03/01/2024"]
VENTA = ["11.358.437", "VENTA", "TZX28", "BONO REP ARG AJ CER V30/06/28 $ CG", "1.000", "$ 3,6055",
         "$ 3.605,50", "$ 18,03", "", "$ 0,09", "$ 3.587,38", "Pesos", "07/10/2026"]


def mail(*filas, columnas=None, fecha="06/11/2026"):
    th = "".join(f"<th><p>{c}</p></th>" for c in (columnas or [
        "#Boleto", "Tipo", "Ticker", "Descripción", "Cant.", "Precio", "Bruto", "Arancel", "IVA",
        "Der. <br/>Mercado", "Neto", "Moneda", "Fecha <br/>Liqui."]))
    trs = "".join("<tr>" + "".join(f"<td><p>{c}</p></td>" for c in f) + "</tr>" for f in filas)
    return (f"<p>Operaciones concertadas el <strong>{fecha}</strong></p>"
            f'<table class="boleto"><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table>')


def con(fila, **cambios):
    indices = {"tipo": 1, "cantidad": 4, "neto": 10, "moneda": 11}
    nueva = list(fila)
    for k, v in cambios.items():
        nueva[indices[k]] = v
    return nueva


@pytest.mark.unit
def test_lee_una_letra_con_su_vencimiento():
    [op] = inv.parsear_boletos(mail(LETRA))
    assert (op.boleto, op.tipo, op.ticker, op.cantidad) == (12702592, "compra", "X29E7", 100000.0)
    assert (op.neto, op.moneda, op.fecha) == (105404.59, "ARS", date(2026, 11, 6))
    assert op.vencimiento == date(2027, 1, 29)


@pytest.mark.unit
def test_en_dolares_los_impuestos_en_pesos_no_entran_en_el_neto():
    [op, venta] = inv.parsear_boletos(mail(CEDEAR_USD, VENTA))
    assert (op.neto, op.moneda, op.vencimiento) == (150.90, "USD", None)
    assert (venta.tipo, venta.neto, venta.vencimiento) == ("venta", 3587.38, date(2028, 6, 30))


@pytest.mark.unit
@pytest.mark.parametrize("html", [
    "", mail(), mail(LETRA[:-1]), mail(LETRA, columnas=["#Boleto", "Tipo"]),
    mail(con(LETRA, tipo="CAUCION")), mail(con(LETRA, neto="$ 205.404,59")),
    mail(con(LETRA, cantidad="10.000.000")), mail(con(LETRA, moneda="Euros")),
    mail(VENTA, con(LETRA, neto="$ 1,00")),       # una mala tira abajo todo el mail
])
def test_un_mail_que_no_cierra_se_rechaza_entero(html):
    with pytest.raises(FormatoDesconocido):
        inv.parsear_boletos(html)


# ── Tenencia ──

def op(tipo, cantidad, neto, ticker="TZXM7", moneda="ARS", vencimiento="2027-03-31", fecha="2026-01-01"):
    return {"fecha": fecha, "tipo": tipo, "ticker": ticker, "cantidad": cantidad, "neto": neto, "moneda": moneda,
            "precio": neto / cantidad, "descripcion": ticker, "vencimiento": vencimiento}


@pytest.mark.unit
def test_varias_compras_suman_y_una_venta_parcial_baja_el_costo_en_proporcion():
    [p] = inv.calcular_posiciones([op("compra", 100, 1000), op("compra", 100, 2000),
                                   op("venta", 50, 5000)], HOY)
    assert (p.cantidad, p.costo_ars) == (150, 2250.0)


@pytest.mark.unit
def test_vender_todo_y_recomprar_arranca_de_cero():
    [p] = inv.calcular_posiciones([op("compra", 100, 9999, moneda="USD"), op("venta", 100, 1),
                                   op("compra", 10, 70, fecha="2026-02-01")], HOY)
    assert (p.cantidad, p.costo_ars) == (10, 70.0)


@pytest.mark.unit
def test_vender_mas_de_lo_comprado_no_deja_cantidad_negativa():
    """Caso real: ADBE se dividió 2 a 1. Se compraron 6 y se vendieron 12."""
    assert inv.calcular_posiciones([op("compra", 6, 100), op("venta", 12, 100)], HOY) == []


@pytest.mark.unit
def test_lo_comprado_en_dolares_no_tiene_costo_en_pesos():
    [p] = inv.calcular_posiciones([op("compra", 10, 100, moneda="USD"), op("compra", 10, 100)], HOY)
    assert p.costo_ars is None


@pytest.mark.unit
@pytest.mark.parametrize("vencimiento, queda", [("2026-12-25", 1), ("2026-12-24", 0)])
def test_lo_vencido_sale_de_la_cartera(vencimiento, queda):
    ops = [op("compra", 10, 100, vencimiento=vencimiento)]
    assert len(inv.calcular_posiciones(ops, HOY)) == queda


# ── Precios ──

def _panel(url, timeout):
    filas = {"arg_bonds": [{"symbol": "TZXM7", "c": 242.05}, {"symbol": "TZX27", "c": 0}],
             "arg_cedears": [{"symbol": "NVDA", "c": 10370.0}]}
    if url.endswith("arg_notes"):
        raise httpx.ConnectTimeout("caído")
    return MagicMock(json=lambda: filas.get(url.rsplit("/", 1)[1], []))


@pytest.mark.unit
def test_los_bonos_cotizan_cada_100_y_los_cedears_por_unidad():
    with patch("bot.tools.inversiones.httpx.get", side_effect=_panel):
        precios = inv.precios_actuales({"TZXM7", "TZX27", "NVDA"})
    assert precios == {"TZXM7": pytest.approx(2.4205), "NVDA": 10370.0}


def posicion(**c):
    return inv.Posicion(**{"ticker": "TZXM7", "descripcion": "x", "cantidad": 1000, "costo_ars": 2200.0,
                           "precio_compra": 2.2, "vencimiento": date(2027, 3, 31), **c})


@pytest.mark.unit
@pytest.mark.parametrize("precios", [{}, {"TZXM7": 242.05}])   # sin dato, o mal por 100
def test_sin_un_precio_creible_usa_el_ultimo_y_dice_de_cuando_es(precios):
    anteriores = {"TZXM7": {"precio": 2.4, "precio_al": "2026-12-23"}}
    [f] = inv.valuar([posicion()], precios, anteriores, HOY)
    assert (f["valor_ars"], f["precio_al"]) == (2400.0, "2026-12-23")


@pytest.mark.unit
def test_sin_ningun_precio_no_inventa_un_valor():
    [f] = inv.valuar([posicion()], {}, {}, HOY)
    assert (f["precio"], f["precio_al"], f["valor_ars"]) == (None, None, None)


# ── Poller ──

class Entorno:
    def __init__(self, mails=(), retiros=(), guardadas=(), viejos=()):
        q, m = "bot.balanz_poller.queries.", "bot.balanz_poller."
        self._p = {
            "buscar": patch(
                m + "buscar_emails",
                side_effect=lambda q, _: list(retiros if "Recibiste" in q else mails)),
            "insertar": patch(q + "insertar_operaciones"),
            "leer": patch(q + "leer_estado", return_value={"epoch": 10_000}),
            "retiro": patch(q + "insertar_retiro"),
            "del_dia": patch(q + "operaciones_del_dia", return_value=list(guardadas)),
            "guardar": patch(q + "guardar_estado"),
            "alerta": patch(m + "alertar_error", new=AsyncMock()),
            "cartera": patch(m + "actualizar_cartera", return_value=list(viejos)),
            "atascado": patch(m + "estado.anotar_atascado"),
            "time": patch(m + "time.time", return_value=10_000),
            "ahora": patch(m + "datetime"),
        }

    def __enter__(self):
        resetear_dedup()
        for nombre, p in self._p.items():
            setattr(self, nombre, p.start())
        self.ahora.now.return_value.date.return_value = date(2026, 11, 7)
        return self

    def __exit__(self, *a):
        for p in self._p.values():
            p.stop()


def _email(id, html):
    return {"id": id, "date": "hoy", "html": html}


@pytest.mark.unit
def test_un_mail_ilegible_avisa_y_no_frena_a_los_demas():
    bot = AsyncMock()
    with Entorno([_email("malo", "<p>?</p>"), _email("bueno", mail(LETRA))]) as env:
        assert asyncio.run(balanz_poller.poll_balanz_once(bot, 1)) is True
    env.atascado.assert_called_once()
    [fila] = env.insertar.call_args[0][0]
    assert (fila["email_message_id"], fila["vencimiento"], fila["fecha"]) == (
        "bueno", "2027-01-29", "2026-11-06")
    env.cartera.assert_called_once()
    assert "X29E7" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
def test_la_carga_historica_no_manda_avisos():
    bot = AsyncMock()
    with Entorno([_email("viejo", mail(VENTA, fecha="06/10/2026"))]) as env:
        asyncio.run(balanz_poller.poll_balanz_once(bot, 1))
    env.insertar.assert_called_once()
    bot.send_message.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("pedido, resultado, corre", [
    (None, None, False),
    ({"id": "p2"}, None, True),
    ({"id": "p2"}, {"id": "p1", "ok": True}, True),
    ({"id": "p2"}, {"id": "p2", "ok": False}, False),   # falló: espera otro toque del botón
])
def test_cada_pedido_se_atiende_una_sola_vez(pedido, resultado, corre):
    guardado = {balanz_poller.CLAVE_PEDIDO: pedido, balanz_poller.CLAVE_RESULTADO: resultado}
    with patch("bot.balanz_poller.queries.leer_estado", side_effect=guardado.get), \
         patch("bot.balanz_poller.queries.guardar_estado") as guardar, \
         patch("bot.balanz_poller.poll_balanz_once", new=AsyncMock(return_value=True)) as poll:
        assert asyncio.run(balanz_poller.atender_pedido(AsyncMock(), 1)) is False
    assert poll.called is corre
    if corre:
        guardar.assert_called_once_with(
            balanz_poller.CLAVE_RESULTADO, {"id": "p2", "ok": True, "sin_leer": 0})
    else:
        guardar.assert_not_called()


@pytest.mark.unit
def test_un_pedido_que_explota_queda_respondido_con_error():
    """Si no, la web se quedaría esperando y el bot reintentando para siempre."""
    with patch("bot.balanz_poller.queries.leer_estado",
               side_effect={balanz_poller.CLAVE_PEDIDO: {"id": "p1"}}.get), \
         patch("bot.balanz_poller.queries.guardar_estado") as guardar, \
         patch("bot.balanz_poller.poll_balanz_once", new=AsyncMock(side_effect=RuntimeError("x"))):
        asyncio.run(balanz_poller.atender_pedido(AsyncMock(), 1))
    assert guardar.call_args.args[1] == {"id": "p1", "ok": False, "sin_leer": 0}


@pytest.mark.unit
def test_el_pedido_informa_los_mails_que_no_se_pudieron_leer():
    async def poll(bot, chat_id):
        balanz_poller.estado.anotar_atascado(balanz_poller.NOMBRE_POLLER, {"id": "m1"}, "x")
        return True

    with patch("bot.balanz_poller.queries.leer_estado",
               side_effect={balanz_poller.CLAVE_PEDIDO: {"id": "p1"}}.get), \
         patch("bot.balanz_poller.queries.guardar_estado") as guardar, \
         patch("bot.balanz_poller.poll_balanz_once", side_effect=poll):
        asyncio.run(balanz_poller.atender_pedido(AsyncMock(), 1))
    assert guardar.call_args.args[1]["sin_leer"] == 1


@pytest.mark.unit
def test_sin_operaciones_nuevas_igual_actualiza_los_precios():
    with Entorno() as env:
        asyncio.run(balanz_poller.poll_balanz_once(AsyncMock(), 1))
    env.cartera.assert_called_once()


@pytest.mark.unit
def test_una_venta_con_boleto_menor_que_su_compra_no_deja_titulos_fantasma():
    assert inv.calcular_posiciones([op("venta", 100, 1100), op("compra", 100, 1000)], HOY) == []


@pytest.mark.unit
@pytest.mark.parametrize("precio_al, viejo", [("2026-12-21", False), ("2026-12-20", True), (None, True)])
def test_precios_viejos(precio_al, viejo):
    filas = [{"ticker": "TZXM7", "precio_al": precio_al}]
    assert inv.precios_viejos(filas, HOY) == (["TZXM7"] if viejo else [])


@pytest.mark.unit
def test_si_faltan_precios_avisa():
    with Entorno(viejos=["TZXM7"]) as env:
        asyncio.run(balanz_poller.poll_balanz_once(AsyncMock(), 1))
    assert env.alerta.call_args.kwargs["contexto"]["Títulos"] == "TZXM7"


def _guardada(fila):
    [o] = inv.parsear_boletos(mail(fila))
    return balanz_poller._fila("original", o)


@pytest.mark.unit
def test_un_resumen_reenviado_solo_agrega_lo_que_falta():
    bot = AsyncMock()
    with Entorno([_email("reenvio", mail(LETRA, VENTA))], guardadas=[_guardada(LETRA)]) as env:
        asyncio.run(balanz_poller.poll_balanz_once(bot, 1))
    assert [f["ticker"] for f in env.insertar.call_args[0][0]] == ["TZX28"]
    assert "X29E7" not in bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
def test_un_resumen_repetido_entero_se_recuerda_y_no_avisa():
    bot = AsyncMock()
    with Entorno([_email("reenvio", mail(LETRA))], guardadas=[_guardada(LETRA)]) as env:
        asyncio.run(balanz_poller.poll_balanz_once(bot, 1))
    env.insertar.assert_not_called()
    env.guardar.assert_called_once_with(balanz_poller.CLAVE_REPETIDOS, {"ids": ["reenvio"]})
    bot.send_message.assert_not_called()


@pytest.mark.unit
def test_un_boleto_reenviado_con_otros_datos_no_pisa_el_guardado():
    otra = {**_guardada(LETRA), "neto": 1.0}
    with Entorno([_email("reenvio", mail(LETRA))], guardadas=[otra]) as env:
        asyncio.run(balanz_poller.poll_balanz_once(AsyncMock(), 1))
    env.insertar.assert_not_called()
    env.alerta.assert_called_once()


# ── Retiros ──

def mail_recibida(origen="BALANZ CAPITAL VALORES S.", monto="100.000,39", fecha="05/11/2026"):
    return (f"<p>Te informamos que recibiste una transferencia en tu cuenta CA $ ***000/0 de:</p>"
            f"<td>Titular de la cuenta</td><td>{origen}</td><td>Importe</td><td>$ {monto}</td>"
            f"<td>Cuenta de origen</td><td>200000000000</td><td>Fecha</td><td>{fecha}</td><a>Ir a Banca</a>")


@pytest.mark.unit
def test_un_retiro_se_guarda_y_se_avisa():
    """Bug real: los aportes sumaban lo transferido a Balanz sin restar lo que volvió."""
    bot = AsyncMock()
    with Entorno(retiros=[_email("r1", mail_recibida())]) as env:
        assert asyncio.run(balanz_poller.poll_balanz_once(bot, 1)) is True
    env.retiro.assert_called_once_with(
        {"email_message_id": "r1", "fecha": "2026-11-05", "monto": 100000.39})
    assert "Retiro" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
@pytest.mark.parametrize("html", [
    mail_recibida(origen="OTRA PERSONA"), mail_recibida(monto="0,00"), "<p>otra cosa</p>"])
def test_un_retiro_dudoso_no_se_guarda(html):
    with Entorno(retiros=[_email("r1", html)]) as env:
        asyncio.run(balanz_poller.poll_balanz_once(AsyncMock(), 1))
    env.retiro.assert_not_called()
    env.atascado.assert_called_once()
