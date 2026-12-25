"""Qué se registra con cada transferencia, y los botones de las que se preguntan."""

from datetime import date, time
from unittest.mock import patch

import pytest

from bot.tools import transferencias
from bot.tools.mails_bbva import Transferencia

COCHERA = {"id": "rec-1", "descripcion": "Cochera", "monto_original": 175000.0, "categoria": "Hogar",
           "frecuencia": "mensual", "activo": True, "proximo_vencimiento": "2027-01-01"}
REGLA_COCHERA = {"cuil": "27000000006", "accion": "recurrente", "recurrente_id": "rec-1"}
T = Transferencia("Perez Juana", "27000000006", 160000.0, date(2026, 12, 1), time(20, 59),
                  "123", "VARIOS", None)


def gasto(**campos):
    return {"id": "g-viejo", "fecha": "2026-12-02", "monto_original": 160000.0, "moneda": "ARS",
            "comercio": "Cochera", "medio_pago": "transferencia", "recurrente_id": "rec-1", **campos}


class Entorno:
    """Patchea la base. Los mocks quedan como atributos con el nombre de la función."""

    def __init__(self, regla=None, gastos=(), ocupados=(), propio=None, vinculados=0,
                 recurrente=COCHERA, fila=None, anterior=None):
        q = "bot.tools.transferencias.queries."
        m = "bot.tools.transferencias."
        self._p = {
            "regla": patch(q + "obtener_regla_transferencia", return_value=regla),
            "rec": patch(q + "obtener_recurrente_por_id", return_value=recurrente),
            "entre": patch(q + "gastos_entre", return_value=list(gastos)),
            "ocupados": patch(q + "gastos_con_transferencia", return_value=set(ocupados)),
            "por_email": patch(q + "gasto_por_email", return_value={"id": propio["id"]} if propio else None),
            "por_id": patch(q + "obtener_gasto_por_id", return_value=propio),
            "contar": patch(q + "contar_gastos_vinculados_entre", return_value=vinculados),
            "insertar": patch(q + "insertar_transferencia"),
            "obtener": patch(q + "obtener_transferencia", return_value=fila),
            "actualizar": patch(q + "actualizar_transferencia"),
            "guardar_regla": patch(q + "guardar_regla_transferencia"),
            "anterior": patch(q + "ultimo_gasto_a_cuil", return_value=anterior),
            "guardar": patch(m + "guardar_gasto", return_value={"id": "g-nuevo"}),
            "vincular": patch(m + "matcher.confirmar_vinculacion"),
        }

    def __enter__(self):
        for nombre, p in self._p.items():
            setattr(self, nombre, p.start())
        return self

    def __exit__(self, *a):
        for p in self._p.values():
            p.stop()

    @property
    def fila(self):
        return self.insertar.call_args[0][0]


@pytest.mark.unit
def test_la_cochera_registra_el_gasto_del_fijo_y_lo_vincula():
    with Entorno(regla=REGLA_COCHERA) as env:
        aviso = transferencias.registrar("mail-1", T)
    kw = env.guardar.call_args.kwargs
    assert (kw["descripcion"], kw["monto"], kw["fecha"]) == ("Cochera", 160000.0, "2026-12-01")
    assert (kw["medio_pago"], kw["email_message_id"]) == ("transferencia", "mail-1")
    env.vincular.assert_called_once()
    assert (env.fila["estado"], env.fila["gasto_id"]) == ("gasto", "g-nuevo")
    assert "160.000,00" in aviso


@pytest.mark.unit
def test_no_pisa_el_importe_esperado_del_fijo():
    """El usuario ya cargó $175.000 para enero: pagar diciembre a $160.000 no lo cambia."""
    with Entorno(regla=REGLA_COCHERA) as env:
        transferencias.registrar("mail-1", T)
    assert env.vincular.call_args.kwargs.get("nuevo_monto") is None


@pytest.mark.unit
def test_si_ya_se_cargo_a_mano_no_crea_otro_gasto():
    with Entorno(regla=REGLA_COCHERA, gastos=[gasto()]) as env:
        aviso = transferencias.registrar("mail-1", T)
    env.guardar.assert_not_called()
    assert (env.fila["estado"], env.fila["gasto_id"]) == ("gasto", "g-viejo")
    assert "No creé otro" in aviso


@pytest.mark.unit
def test_la_cochera_cargada_a_mano_sin_vincular_se_vincula_y_no_se_duplica():
    with Entorno(regla=REGLA_COCHERA, gastos=[gasto(recurrente_id=None)]) as env:
        transferencias.registrar("mail-1", T)
    env.guardar.assert_not_called()
    assert env.vincular.call_args[0][0] == "g-viejo"


@pytest.mark.unit
def test_boton_gasto_no_duplica_lo_cargado_despues_de_la_pregunta():
    """La pregunta puede quedar horas sin contestar, y mientras tanto llega el comprobante."""
    with Entorno(fila=FILA, gastos=[gasto()]) as env:
        texto = transferencias.procesar_callback("tr:g:t-1")
    env.guardar.assert_not_called()
    env.actualizar.assert_called_once_with("t-1", {"estado": "gasto", "gasto_id": "g-viejo"})
    assert "No creé otro" in texto


@pytest.mark.unit
def test_un_reintento_tras_un_corte_completa_lo_que_falto_sin_duplicar():
    """El proceso murió entre crear el gasto y vincularlo: el mail se reprocesa."""
    propio = gasto(id="g-propio", recurrente_id=None)
    with Entorno(regla=REGLA_COCHERA, propio=propio, gastos=[propio], vinculados=2) as env:
        transferencias.registrar("mail-1", T)
    env.guardar.assert_not_called()
    env.vincular.assert_called_once()
    assert env.fila["gasto_id"] == "g-propio"


@pytest.mark.unit
@pytest.mark.parametrize("accion", ["documento", "inversion", "propia", "ignorar"])
def test_lo_que_no_es_gasto_se_guarda_en_silencio(accion):
    with Entorno(regla={"accion": accion}) as env:
        assert transferencias.registrar("mail-1", T) is None
    env.guardar.assert_not_called()
    assert env.fila["estado"] == accion


@pytest.mark.unit
@pytest.mark.parametrize("entorno, monto", [
    (dict(regla=None), 160000.0),                                 # CUIL desconocido
    (dict(regla=REGLA_COCHERA), 900000.0),                        # importe que no es el del fijo
    (dict(regla=REGLA_COCHERA, vinculados=2), 160000.0),          # el fijo ya está pago
    (dict(regla=REGLA_COCHERA, recurrente={**COCHERA, "activo": False}), 160000.0),
])
def test_ante_la_duda_queda_pendiente_de_preguntar(entorno, monto):
    with Entorno(**entorno) as env:
        transferencias.registrar("mail-1", Transferencia(**{**T.__dict__, "monto": monto}))
    env.guardar.assert_not_called()
    assert (env.fila["estado"], env.fila["gasto_id"]) == ("pendiente", None)


@pytest.mark.unit
@pytest.mark.parametrize("otro, ocupados", [
    (gasto(medio_pago="efectivo_ars"), ()),       # caso real del 05/06/2026
    (gasto(monto_original=160000.5), ()),
    (gasto(moneda="USD"), ()),
    (gasto(), ("g-viejo",)),                      # ya es de otra transferencia
])
def test_un_gasto_parecido_no_cuenta_como_duplicado(otro, ocupados):
    with Entorno(gastos=[otro], ocupados=ocupados) as env:
        transferencias.registrar("mail-1", T)
    assert env.fila["estado"] == "pendiente"


# ── Botones ──

FILA = {"id": "t-1", "estado": "pendiente", "destinatario": "Perez_Juana", "cuil": "27000000006",
        "monto": 160000, "fecha": "2026-12-01", "email_message_id": "mail-1",
        "motivo": "VARIOS", "concepto": None}


@pytest.mark.unit
@pytest.mark.parametrize("anterior, categoria", [(None, "Otros"), ({"categoria": "Salud"}, "Salud")])
def test_boton_gasto_usa_la_categoria_de_la_vez_anterior(anterior, categoria):
    with Entorno(fila=FILA, anterior=anterior) as env:
        transferencias.procesar_callback("tr:g:t-1")
    assert env.guardar.call_args.kwargs["categoria"] == categoria
    env.actualizar.assert_called_once_with("t-1", {"estado": "gasto", "gasto_id": "g-nuevo"})


@pytest.mark.unit
def test_boton_no_es_gasto():
    with Entorno(fila=FILA) as env:
        transferencias.procesar_callback("tr:n:t-1")
    env.guardar.assert_not_called()
    env.actualizar.assert_called_once_with("t-1", {"estado": "no_gasto"})


@pytest.mark.unit
def test_boton_ignorar_guarda_la_regla_por_cuil():
    with Entorno(fila=FILA) as env:
        transferencias.procesar_callback("tr:i:t-1")
    assert env.guardar_regla.call_args[0][0] == {
        "cuil": "27000000006", "nombre": "Perez_Juana", "accion": "ignorar"}


@pytest.mark.unit
def test_tocar_el_boton_dos_veces_no_duplica():
    with Entorno(fila={**FILA, "estado": "gasto"}) as env:
        assert "No cambié nada" in transferencias.procesar_callback("tr:g:t-1")
    env.guardar.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("data", ["tr:x:t-1", "tr:g", "tr:g:a:b"])
def test_un_boton_mal_formado_no_hace_nada(data):
    with Entorno(fila=FILA) as env:
        assert transferencias.procesar_callback(data) == "Acción desconocida."
    env.actualizar.assert_not_called()


@pytest.mark.unit
def test_los_botones_entran_en_el_limite_de_telegram():
    teclado = transferencias.teclado_pregunta("63572e70-58b8-4539-8b98-269d38b603da")
    assert all(len(b.callback_data.encode()) <= 64 for f in teclado.inline_keyboard for b in f)
    assert "Perez\\_Juana" in transferencias.texto_pregunta(FILA)
