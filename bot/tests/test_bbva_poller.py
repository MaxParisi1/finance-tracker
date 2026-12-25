"""Ciclo del poller de BBVA: qué se consulta, qué se avisa y qué se reintenta."""

import asyncio
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest

from bot import bbva_poller as poller
from bot.tests.test_mails_bbva import mail_resumen, mail_transferencia
from bot.tools.alertas import resetear_dedup
from bot.tools.recordatorios import ZONA

Q = "bot.bbva_poller.queries."
AHORA = datetime(2026, 11, 29, 12, 0, tzinfo=ZONA)
TARJETAS = [{"nombre": "BBVA Mastercard", "cuenta": "0000006479"}]
AVISADO = {"tarjeta": "BBVA Mastercard", "cuenta": "0000006479", "vencimiento": "2026-12-09",
           "avisado": "2026-11-29", "cerrado": False}


def mail(html, id="m-1"):
    return {"id": id, "subject": "asunto", "date": "hoy", "html": html}


@pytest.fixture(autouse=True)
def _sin_dedup():
    resetear_dedup()


@pytest.mark.unit
def test_la_primera_corrida_fija_el_corte_en_ahora():
    """Lo viejo no se registra solo: el usuario elige qué cargar."""
    with patch(Q + "leer_estado", return_value=None), patch(Q + "guardar_estado") as guardar, \
         patch("bot.bbva_poller.time.time", return_value=1_800_000_000):
        assert poller._desde() == 1_800_000_000
    guardar.assert_called_once_with("bbva_desde", {"epoch": 1_800_000_000})


@pytest.mark.unit
def test_si_la_base_no_responde_no_mueve_el_corte():
    with patch(Q + "leer_estado", side_effect=RuntimeError), patch(Q + "guardar_estado") as guardar:
        assert asyncio.run(poller.poll_bbva_once(AsyncMock(), 1)) is False
    guardar.assert_not_called()


@pytest.mark.unit
def test_un_mail_ilegible_avisa_y_no_frena_a_los_demas():
    bot = AsyncMock()
    mails = [mail("<p>otro formato</p>", "malo"), mail(mail_transferencia(), "bueno")]
    with patch("bot.bbva_poller.buscar_emails", return_value=mails), \
         patch("bot.bbva_poller.transferencias.registrar", return_value=None) as registrar, \
         patch("bot.bbva_poller.estado.anotar_atascado") as atascado, \
         patch(Q + "transferencias_sin_preguntar", return_value=[]):
        asyncio.run(poller._revisar_transferencias(bot, 1, 0))
    assert [c.args[0] for c in registrar.call_args_list] == ["bueno"]
    atascado.assert_called_once()
    assert "No pude procesar" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
def test_si_telegram_falla_la_pregunta_no_se_da_por_hecha():
    fila = {"id": "t-1", "destinatario": "X", "monto": 1, "fecha": "2026-12-01"}
    bot = AsyncMock()
    bot.send_message.side_effect = RuntimeError("Telegram caído")
    with patch("bot.bbva_poller.buscar_emails", return_value=[]), \
         patch(Q + "transferencias_sin_preguntar", return_value=[fila]), \
         patch("bot.bbva_poller.transferencias.marcar_preguntada") as marcar:
        with pytest.raises(RuntimeError):
            asyncio.run(poller._revisar_transferencias(bot, 1, 0))
    marcar.assert_not_called()


def _resumenes(ahora, avisados, mails=(), subido=False):
    bot = AsyncMock()
    with patch("bot.bbva_poller.buscar_emails", return_value=list(mails)), \
         patch(Q + "leer_estado", return_value=avisados), \
         patch(Q + "cuentas_de_tarjetas", return_value=TARJETAS), \
         patch(Q + "resumen_subido", return_value=subido), \
         patch(Q + "guardar_estado") as guardar:
        asyncio.run(poller._revisar_resumenes(bot, 1, 0, ahora))
    return bot, guardar


@pytest.mark.unit
def test_avisa_el_resumen_disponible_y_lo_recuerda():
    bot, guardar = _resumenes(AHORA, None, [mail(mail_resumen())])
    texto = bot.send_message.call_args.kwargs["text"]
    assert "82.894,74" in texto and "US$ 20,00" in texto and "09/12" in texto
    assert guardar.call_args[0][1] == {"m-1": AVISADO}


@pytest.mark.unit
@pytest.mark.parametrize("ahora, avisado, subido, manda", [
    (datetime(2026, 12, 3, 12, tzinfo=ZONA), AVISADO, False, False),                        # día 4
    (datetime(2026, 12, 4, 12, tzinfo=ZONA), AVISADO, False, True),                         # día 5
    (datetime(2026, 12, 4, 12, tzinfo=ZONA), AVISADO, True, False),                         # ya subido
    (datetime(2026, 12, 4, 3, tzinfo=ZONA), AVISADO, False, False),                         # madrugada
    (datetime(2026, 12, 5, 12, tzinfo=ZONA), {**AVISADO, "cerrado": True}, False, False),   # ya recordado
])
def test_recuerda_una_sola_vez_y_solo_si_falta_subirlo(ahora, avisado, subido, manda):
    bot, _ = _resumenes(ahora, {"m-1": dict(avisado)}, subido=subido)
    assert bot.send_message.called is manda


@pytest.mark.unit
def test_una_cuenta_desconocida_avisa_en_vez_de_adivinar_la_tarjeta():
    with patch("bot.bbva_poller.estado.anotar_atascado") as atascado:
        _, guardar = _resumenes(AHORA, None, [mail(mail_resumen().replace("6479", "1111"))])
    atascado.assert_called_once()
    guardar.assert_not_called()


@pytest.mark.unit
def test_una_falla_en_transferencias_no_frena_los_resumenes():
    with patch("bot.bbva_poller._desde", return_value=0), \
         patch("bot.bbva_poller._revisar_transferencias", side_effect=RuntimeError), \
         patch("bot.bbva_poller._revisar_resumenes") as resumenes:
        assert asyncio.run(poller.poll_bbva_once(AsyncMock(), 1)) is False
    resumenes.assert_called_once()
