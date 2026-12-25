"""Registro automático de cuotas fijas y del seguro de la hipoteca."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from bot.tools import cuotas
from bot.tools.alertas import resetear_dedup
from bot.tools.mails_bbva import FormatoDesconocido, parsear_debito_prestamo

HOY = date(2026, 12, 10)
FIJA = {"id": "p-1", "descripcion": "Mancuernas 24kg", "tipo": "fijo", "monto_cuota": 37856.72,
        "moneda": "ARS", "categoria": "Salud", "medio_pago": "credito_ars", "comercio": None,
        "cuota_actual": 11, "cuotas_total": 18, "dia_del_mes": 3, "proximo_vencimiento": "2026-12-03"}
SEGURO = {**FIJA, "id": "p-2", "descripcion": "Seguro Incendios Hipoteca", "tipo": "variable",
          "monto_cuota": None, "medio_pago": "debito", "dia_del_mes": 10,
          "proximo_vencimiento": "2026-12-10"}
HIPOTECA = {"plan_id": "p-3", "planes_cuota": {"descripcion": "Crédito Hipotecario"}}


def aviso(monto="1136712,16", vence="10/12/2026"):
    return {"date": "hoy", "html": None, "body": (
        f"08/12/2026 09:03 Perez Juana La cuota 19 de su préstamo hipotecario 000/0, "
        f"por ars {monto}, vence el {vence}. Nunca te vamos a pedir tus claves")}


class Entorno:
    def __init__(self, planes, mails=(), cuota=1127903.08, anterior=8925.28, cargada=False, avisos=None):
        def gastos(desc, desde, hasta):
            if desc == "Crédito Hipotecario":
                return [{"monto_original": cuota}] if cuota else []
            if desde == hasta:
                return [{"id": "ya"}] if cargada else []
            return [{"monto_original": anterior}] if anterior else []

        q, m = "bot.tools.cuotas.queries.", "bot.tools.cuotas."
        self._p = {
            "planes": patch(q + "planes_cuota_vencidos", return_value=list(planes)),
            "uva": patch(q + "planes_en_uva", return_value=[HIPOTECA]),
            "gastos": patch(q + "gastos_de_plan", side_effect=gastos),
            "avanzar": patch(q + "actualizar_plan_cuota"),
            "leer": patch(q + "leer_estado", return_value=avisos),
            "estado": patch(q + "guardar_estado"),
            "guardar": patch(m + "guardar_gasto"),
            "mails": patch(m + "buscar_emails", return_value=list(mails)),
        }

    def __enter__(self):
        resetear_dedup()
        for nombre, p in self._p.items():
            setattr(self, nombre, p.start())
        return self

    def __exit__(self, *a):
        for p in self._p.values():
            p.stop()

    def revisar(self, hoy=HOY, bot=None):
        bot = bot or AsyncMock()
        asyncio.run(cuotas.revisar_vencidas(bot, 1, hoy))
        return bot


def texto(bot):
    return bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
def test_una_cuota_fija_se_registra_sola_con_la_fecha_en_que_vencio():
    """Bug real: la del 3/12 entró recién el 25/12, cuando el usuario abrió la web."""
    with Entorno([FIJA]) as env:
        bot = env.revisar()
    kw = env.guardar.call_args.kwargs
    assert (kw["monto"], kw["fecha"], kw["fuente"]) == (37856.72, "2026-12-03", "plan_cuota_auto")
    env.avanzar.assert_called_once_with(
        "p-1", {"cuota_actual": 12, "proximo_vencimiento": "2027-01-03"})
    assert "Cuota 11 de 18" in texto(bot)


@pytest.mark.unit
@pytest.mark.parametrize("plan", [FIJA, SEGURO])
def test_si_ya_estaba_cargada_solo_avanza_el_plan(plan):
    with Entorno([plan], cargada=True) as env:
        bot = env.revisar()
    env.guardar.assert_not_called()
    env.avanzar.assert_called_once()
    bot.send_message.assert_not_called()


@pytest.mark.unit
def test_la_ultima_cuota_cierra_el_plan():
    with Entorno([{**FIJA, "cuota_actual": 18}]) as env:
        env.revisar()
    env.avanzar.assert_called_once_with("p-1", {"activo": False})


@pytest.mark.unit
def test_un_plan_roto_avisa_y_no_frena_a_los_demas():
    with Entorno([{**FIJA, "id": "roto", "descripcion": "Otro", "monto_cuota": None}, FIJA]) as env:
        bot = env.revisar()
    env.guardar.assert_called_once()
    assert "No pude registrar" in bot.send_message.call_args_list[0].kwargs["text"]


@pytest.mark.unit
def test_la_hipoteca_no_se_toca_desde_aca():
    with Entorno([{**SEGURO, "id": "p-3", "descripcion": "Crédito Hipotecario"}]) as env:
        assert not env.revisar().send_message.called
    env.guardar.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("falla", ["telegram", "plan"])
def test_una_falla_despues_de_guardar_no_dice_que_no_se_guardo(falla):
    bot = AsyncMock()
    with Entorno([FIJA]) as env, patch("bot.tools.cuotas.alertar_error") as alerta:
        if falla == "telegram":
            bot.send_message.side_effect = RuntimeError
        else:
            env.avanzar.side_effect = RuntimeError
        env.revisar(bot=bot)
    env.guardar.assert_called_once()
    alerta.assert_not_called()


@pytest.mark.unit
def test_dos_planes_iguales_no_se_pisan():
    """El gasto no dice de qué plan es: el segundo avanzaba sin registrarse nunca."""
    with Entorno([FIJA, {**FIJA, "id": "p-9", "monto_cuota": 5000}]) as env:
        bot = env.revisar()
    env.guardar.assert_not_called()
    env.avanzar.assert_not_called()
    assert "mismo nombre" in texto(bot)


@pytest.mark.unit
def test_un_plan_reactivado_no_registra_los_meses_que_estuvo_pausado():
    with Entorno([{**FIJA, "proximo_vencimiento": "2026-08-03"}]) as env:
        bot = env.revisar()
    env.guardar.assert_not_called()
    assert "pausado" in texto(bot)


# ── Seguro ──

@pytest.mark.unit
def test_el_seguro_es_el_debito_avisado_menos_la_hipoteca():
    """Números reales de diciembre de 2026: el usuario había cargado $8.809,04."""
    with Entorno([SEGURO], mails=[aviso("1", "10/11/2026"), aviso()]) as env:
        env.revisar()
    assert env.guardar.call_args.kwargs["monto"] == pytest.approx(8809.04, abs=0.06)
    env.avanzar.assert_called_once()


@pytest.mark.unit
@pytest.mark.parametrize("entorno, motivo", [
    (dict(mails=[]), "no mandó el mail"),                                     # noviembre de 2026
    (dict(mails=[aviso(vence="10/11/2026")]), "no mandó el mail"),
    (dict(mails=[aviso()], cuota=None), "todavía no está registrada"),
    (dict(mails=[aviso("491919,79")]), "Revisá los dos importes"),             # como febrero de 2026
    (dict(mails=[aviso()], anterior=None), "No tengo un seguro reciente"),
    (dict(mails=[{"date": "hoy", "html": "<p>Formato nuevo</p>", "body": ""}]), "no pude leer el total"),
])
def test_si_no_cierra_se_recuerda_en_vez_de_registrar(entorno, motivo):
    with Entorno([SEGURO], **entorno) as env:
        bot = env.revisar()
    env.guardar.assert_not_called()
    env.avanzar.assert_not_called()
    assert motivo in texto(bot)


@pytest.mark.unit
@pytest.mark.parametrize("hoy, manda", [(date(2026, 12, 11), False), (date(2026, 12, 17), True)])
def test_el_recordatorio_se_repite_una_vez_por_semana(hoy, manda):
    avisos = {"p-2": {"vencimiento": "2026-12-10", "fecha": "2026-12-10"}}
    with Entorno([SEGURO], avisos=avisos) as env:
        assert env.revisar(hoy).send_message.called is manda


@pytest.mark.unit
def test_un_aviso_de_prestamo_con_otro_formato_se_rechaza():
    with pytest.raises(FormatoDesconocido):
        parsear_debito_prestamo("Hola, la cuota de tu Préstamo Hipotecario está por vencer.")
