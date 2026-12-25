"""Lectura de los avisos de BBVA. Misma estructura que los reales, con datos inventados."""

from datetime import date, time

import pytest

from bot.tools.mails_bbva import (
    FormatoDesconocido, parsear_resumen_disponible, parsear_transferencia,
)


def mail_transferencia(monto="160.000,00", destinatario="Perez Juana", concepto=None):
    extra_escritorio = "<td>Concepto</td>" if concepto else ""
    extra = f"<td>Concepto</td><td>{concepto}</td>" if concepto else ""
    return f"""
    <style>.a {{ color: #004481; }} /* Importe $ 9.999,99 */</style>
    <p>Te informamos que realizaste la siguiente transferencia:</p>
    <table><tr><td>Destinatario</td><td>Fecha y hora</td></tr>
      <tr><td>{destinatario}</td><td>01/12/2026 - 20:59</td></tr>
      <tr><td>CBU</td><td>Número de referencia</td></tr>
      <tr><td>0170000000000000000000</td><td>123456789</td></tr>
      <tr><td>CUIL</td><td>Motivo</td></tr><tr><td>27000000006</td><td>VARIOS</td></tr>
      <tr><td>Importe</td>{extra_escritorio}</tr><tr><td>$ {monto}</td></tr></table>
    <table><tr><td>Destinatario</td><td>{destinatario}</td></tr>
      <tr><td>CUIL</td><td>27000000006</td></tr><tr><td>Importe</td><td>$&nbsp;{monto}</td></tr>
      <tr><td>Fecha y hora</td><td>01/12/2026 - 20:59</td></tr>
      <tr><td>Número de referencia</td><td>123456789</td></tr>
      <tr><td>Motivo</td><td>VARIOS</td></tr><tr>{extra}</tr></table>
    <p>Si no fuiste vos, te pedimos que completes el formulario</p>"""


def mail_resumen(ars="82.894,74", usd="20,00"):
    return f"""<p>El resumen de tu tarjeta ya está disponible.</p>
    <td>Número de cuenta</td><td>****6479</td><td>Fecha de vencimiento</td><td>09-12-2026</td>
    <td>Saldo en pesos</td><td>{ars}</td><td>Saldo en dólares</td><td>{usd}</td>
    <td>Pago mínimo</td><td>0,00</td><p>Sigamos en contacto</p>"""


@pytest.mark.unit
def test_lee_todos_los_datos_de_la_transferencia():
    t = parsear_transferencia(mail_transferencia())
    assert (t.destinatario, t.cuil, t.monto) == ("Perez Juana", "27000000006", 160000.0)
    assert (t.fecha, t.hora) == (date(2026, 12, 1), time(20, 59))
    assert (t.referencia, t.motivo, t.concepto) == ("123456789", "VARIOS", None)


@pytest.mark.unit
def test_el_concepto_es_opcional_y_no_se_mezcla_con_el_motivo():
    t = parsear_transferencia(mail_transferencia(concepto="Expensas 3D"))
    assert (t.motivo, t.concepto) == ("VARIOS", "Expensas 3D")


@pytest.mark.unit
@pytest.mark.parametrize("html", ["", "<p>Hola</p>", mail_transferencia(monto="0,00"),
                                  mail_transferencia().replace("CUIL", "Documento")])
def test_un_formato_distinto_se_rechaza_en_vez_de_adivinar(html):
    with pytest.raises(FormatoDesconocido):
        parsear_transferencia(html)


@pytest.mark.unit
def test_lee_el_resumen_disponible():
    r = parsear_resumen_disponible(mail_resumen())
    assert (r.cuenta_final, r.vencimiento) == ("6479", date(2026, 12, 9))
    assert (r.saldo_ars, r.saldo_usd, r.pago_minimo) == (82894.74, 20.0, 0.0)


@pytest.mark.unit
def test_un_saldo_a_favor_es_negativo():
    assert parsear_resumen_disponible(mail_resumen(ars="-1.500,00")).saldo_ars == -1500.0


@pytest.mark.unit
def test_un_resumen_sin_saldo_se_rechaza():
    with pytest.raises(FormatoDesconocido):
        parsear_resumen_disponible("<p>El resumen ya está disponible</p>")
