"""Cuota de la hipoteca por UVA. Los importes y las UVA son los reales de 2026."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.tools import hipoteca, uva
from bot.tools.alertas import resetear_dedup

UVAS = {"2026-10-10": 2150.53, "2026-11-10": 2185.48, "2026-12-10": 2237.4}
PLAN_ID = "fb904245-5e36-41ce-9235-b20f3069e34b"
NOVIEMBRE = {"id": "g-11", "fecha": "2026-11-10", "monto_original": 1101729.52}
Q = "bot.tools.hipoteca.queries."


def fila(**plan):
    return {"plan_id": PLAN_ID, "cuota_uva": 504.113291, "planes_cuota": {
        "id": PLAN_ID, "descripcion": "Crédito Hipotecario", "comercio": "BBVA", "categoria": "Hogar",
        "medio_pago": "debito", "cuota_actual": 19, "cuotas_total": 178, "dia_del_mes": 10,
        "proximo_vencimiento": "2026-12-10", "activo": True, **plan}}


class Entorno:
    def __init__(self, plan=None, previas=(NOVIEMBRE,), del_mes=(), avisos=None,
                 otros=()):
        self.plan = plan or fila()

        def gastos(_desc, desde, _hasta):
            return list(del_mes if desde == "2026-12-05" else previas)

        self._p = {
            "gastos": patch(Q + "gastos_de_plan", side_effect=gastos),
            "entre": patch(Q + "gastos_entre", return_value=list(otros)),
            "planes": patch(Q + "planes_en_uva", return_value=[self.plan]),
            "avanzar": patch(Q + "actualizar_plan_cuota"),
            "recalibrar": patch(Q + "actualizar_cuota_uva"),
            "leer": patch(Q + "leer_estado", return_value=avisos),
            "estado": patch(Q + "guardar_estado"),
            "guardar": patch("bot.tools.hipoteca.guardar_gasto", return_value={"id": "g"}),
            "uva": patch("bot.tools.hipoteca.valor_uva", side_effect=lambda f, _h: UVAS[f.isoformat()]),
        }

    def __enter__(self):
        resetear_dedup()
        for nombre, p in self._p.items():
            setattr(self, nombre, p.start())
        return self

    def __exit__(self, *a):
        for p in self._p.values():
            p.stop()

    def revisar(self, hoy):
        bot = AsyncMock()
        asyncio.run(hipoteca.revisar_planes(bot, 1, hoy))
        return bot


@pytest.mark.unit
@pytest.mark.parametrize("dia, pagado", [
    ("2026-10-10", 1084110.75), ("2026-11-10", 1101729.52),
])
def test_reproduce_las_cuotas_que_debito_el_banco(dia, pagado):
    with Entorno(previas=()):
        cuota = hipoteca.calcular_cuota(fila(proximo_vencimiento=dia), date(2026, 12, 25))
    assert cuota.monto == pytest.approx(pagado, abs=0.02)


@pytest.mark.unit
def test_el_dia_del_vencimiento_registra_y_avanza_el_plan():
    with Entorno() as env:
        bot = env.revisar(date(2026, 12, 10))
    kw = env.guardar.call_args.kwargs
    assert (kw["monto"], kw["fecha"], kw["medio_pago"]) == (1127903.08, "2026-12-10", "debito")
    env.avanzar.assert_called_once_with(
        PLAN_ID, {"cuota_actual": 20, "proximo_vencimiento": "2027-01-10"})
    env.recalibrar.assert_not_called()
    assert "1.127.903,08" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
def test_si_corregiste_la_ultima_cuota_manda_tu_correccion():
    """Un adelanto de capital baja la cuota: no se puede seguir con el valor viejo."""
    with Entorno(previas=[{**NOVIEMBRE, "monto_original": 900000.0}]) as env:
        env.revisar(date(2026, 12, 10))
    esperado = 900000.0 / 2185.48
    assert env.recalibrar.call_args[0][1] == pytest.approx(esperado, abs=1e-6)
    assert env.guardar.call_args.kwargs["monto"] == pytest.approx(esperado * 2237.4, abs=0.02)


@pytest.mark.unit
def test_una_cuota_absurda_no_se_usa_de_base():
    with Entorno(previas=[{**NOVIEMBRE, "monto_original": 110172.95}]) as env:
        bot = env.revisar(date(2026, 12, 10))
    env.guardar.assert_not_called()
    env.avanzar.assert_not_called()
    assert "No pude calcular" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
def test_si_la_cuota_del_mes_ya_esta_solo_avanza_el_plan():
    with Entorno(del_mes=[{"id": "g-12"}]) as env:
        bot = env.revisar(date(2026, 12, 10))
    env.guardar.assert_not_called()
    env.avanzar.assert_called_once()
    bot.send_message.assert_not_called()


PARECIDO = {"id": "g-x", "fecha": "2026-12-02", "monto_original": 1127900, "moneda": "ARS",
            "descripcion": "Hipoteca diciembre", "comercio": None}


@pytest.mark.unit
def test_un_gasto_parecido_del_mes_se_pregunta_antes_de_registrar():
    with Entorno(otros=[PARECIDO]) as env:
        bot = env.revisar(date(2026, 12, 10))
        env.guardar.assert_not_called()
        env.avanzar.assert_not_called()
        kw = bot.send_message.call_args.kwargs
        assert "Hipoteca diciembre" in kw["text"]
        hipoteca.procesar_callback(kw["reply_markup"].inline_keyboard[1][0].callback_data)
    env.guardar.assert_not_called()
    env.avanzar.assert_called_once()


@pytest.mark.unit
def test_la_cuota_cargada_tarde_se_compara_con_la_uva_de_su_vencimiento():
    """Noviembre cargada el 2/12 contra la UVA de diciembre daba una cantidad de UVA falsa."""
    with Entorno(previas=[{**NOVIEMBRE, "fecha": "2026-12-02"}]):
        cuota = hipoteca.calcular_cuota(fila(), date(2026, 12, 10))
    assert (cuota.monto, cuota.recalibrada) == (1127903.08, False)


@pytest.mark.unit
@pytest.mark.parametrize("falla", ["telegram", "plan"])
def test_una_falla_despues_de_guardar_no_dice_que_no_se_guardo(falla):
    with Entorno() as env, patch("bot.tools.hipoteca.alertar_error") as alerta:
        bot = AsyncMock()
        if falla == "telegram":
            bot.send_message.side_effect = RuntimeError("caído")
        else:
            env.avanzar.side_effect = RuntimeError("caída")
        asyncio.run(hipoteca.revisar_planes(bot, 1, date(2026, 12, 10)))
    env.guardar.assert_called_once()
    alerta.assert_not_called()


@pytest.mark.unit
def test_un_vencimiento_viejo_se_pregunta_en_vez_de_registrarse():
    with Entorno() as env:
        bot = env.revisar(date(2026, 12, 25))
    env.guardar.assert_not_called()
    botones = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0]
    assert botones[0].callback_data == f"hi:r:{PLAN_ID}:20261210"
    assert all(len(b.callback_data.encode()) <= 64 for b in botones)


@pytest.mark.unit
@pytest.mark.parametrize("hoy, extra, manda", [
    (date(2026, 12, 26), {}, False),
    (date(2027, 1, 1), {}, True),
    (date(2027, 1, 1), {"cerrada": True}, False),
])
def test_repregunta_una_vez_por_semana_salvo_que_la_cargue_el_usuario(hoy, extra, manda):
    avisos = {PLAN_ID: {"vencimiento": "2026-12-10", "tipo": "pregunta", "fecha": "2026-12-25", **extra}}
    with Entorno(avisos=avisos) as env:
        assert env.revisar(hoy).send_message.called is manda


@pytest.mark.unit
@pytest.mark.parametrize("hoy, avisos, manda", [
    (date(2026, 12, 6), None, False),
    (date(2026, 12, 7), None, True),
    (date(2026, 12, 8), {PLAN_ID: {"vencimiento": "2026-12-10", "tipo": "anticipo",
                                   "fecha": "2026-12-07"}}, False),
])
def test_el_anticipo_sale_una_sola_vez(hoy, avisos, manda):
    with Entorno(avisos=avisos) as env:
        assert env.revisar(hoy).send_message.called is manda
    env.guardar.assert_not_called()


@pytest.mark.unit
def test_boton_registrar_y_doble_toque():
    with Entorno() as env:
        texto = hipoteca.procesar_callback(f"hi:r:{PLAN_ID}:20261210", date(2026, 12, 25))
    assert "registrado" in texto
    env.guardar.assert_called_once()
    with Entorno(plan=fila(proximo_vencimiento="2027-01-10")) as env:
        texto = hipoteca.procesar_callback(f"hi:r:{PLAN_ID}:20261210", date(2026, 12, 25))
    assert "ya estaba registrada" in texto
    env.guardar.assert_not_called()


@pytest.mark.unit
def test_boton_la_cargo_yo_cierra_la_pregunta():
    with Entorno() as env:
        hipoteca.procesar_callback(f"hi:n:{PLAN_ID}:20261210", date(2026, 12, 25))
    assert env.estado.call_args[0][1][PLAN_ID]["cerrada"] is True
    env.guardar.assert_not_called()


@pytest.mark.unit
def test_la_ultima_cuota_cierra_el_plan():
    with Entorno(plan=fila(cuota_actual=178)) as env:
        env.revisar(date(2026, 12, 10))
    env.avanzar.assert_called_once_with(PLAN_ID, {"activo": False})


@pytest.mark.unit
def test_un_vencimiento_el_31_se_ajusta_al_largo_del_mes():
    assert hipoteca._siguiente_vencimiento(date(2027, 1, 31), 31) == date(2027, 2, 28)
    assert hipoteca._siguiente_vencimiento(date(2027, 2, 28), 31) == date(2027, 3, 31)


# ── API del BCRA ──

def _respuesta(detalle):
    r = MagicMock()
    r.json.return_value = {"results": [{"idVariable": 31, "detalle": detalle}]}
    return r


@pytest.mark.unit
def test_pide_una_fecha_futura_sin_un_desde_futuro():
    """La API contesta 400 si "desde" es posterior a hoy, aunque el dato exista."""
    with patch("bot.tools.uva.httpx.get",
               return_value=_respuesta([{"fecha": "2027-01-10", "valor": 2273.21}])) as get:
        assert uva.valor_uva(date(2027, 1, 10), date(2026, 12, 25)) == 2273.21
    assert get.call_args.kwargs["params"]["desde"] == "2026-12-25"


@pytest.mark.unit
def test_sin_uva_publicada_no_devuelve_la_de_otro_dia():
    with patch("bot.tools.uva.httpx.get",
               return_value=_respuesta([{"fecha": "2027-01-15", "valor": 2280.0}])):
        with pytest.raises(uva.UvaNoPublicada):
            uva.valor_uva(date(2027, 1, 20), date(2026, 12, 25))
