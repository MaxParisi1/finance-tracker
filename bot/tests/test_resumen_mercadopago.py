"""
Parser del resumen de la tarjeta de crédito de Mercado Pago.

Lo que se protege: que el resumen solo se acepte si cierra al centavo con sus
propios totales (cada Subtotal, el Consolidado y el total a pagar), que el año
que el resumen no imprime se deduzca bien, y que cualquier cosa que no se sepa
leer lo rechace entero.

El PDF real trae nombre, CUIL y domicilio, así que vive en `resumenes/`
(ignorada por git) y su test se saltea fuera de esta máquina. El resto arma un
resumen sintético con las mismas líneas que el real.
"""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from bot.tools.resumen_bbva import LineaPdf, Palabra, ResumenInvalido, lineas_de_pdf
from bot.tools.resumen_mercadopago import CUENTA, es_mercadopago, leer_resumen, parsear

RESUMENES = Path(__file__).resolve().parents[2] / "resumenes"


def _lineas(*textos: str) -> list[LineaPdf]:
    return [LineaPdf(1, tuple(Palabra(t, float(i)) for i, t in enumerate(texto.split()))) for texto in textos]


def _resumen(
    consumos=("26/nov MERPAGO*SCOOTER 1 de 3 984739 $ 82.546,77",
              "26/nov MERPAGO*SCOOTER 1 de 2 731553 $ 41.749,50"),
    subtotal_consumos="$ 124.296,27 US$ 0,00",
    impuestos=("1/dic Impuesto al sello Buenos Aires $ 1.491,56",),
    subtotal_impuestos="$ 1.491,56 US$ 0,00",
    pagos=(), subtotal_pagos=None,
    ajustes=(), subtotal_ajustes=None,
    saldo_anterior="$ 0,00",
    consolidado_consumos="$ 124.296,27 US$ 0,00",
    financiaciones="$ 0,00 US$ 0,00",
    consolidado_impuestos="$ 1.491,56",
    consolidado_pagos="$ 0,00 US$ 0,00",
    consolidado_ajustes="$ 0,00 US$ 0,00",
    total="$ 125.787,83 US$ 0,00",
    ciclo="Cierre actual 1 de diciembre Vencimiento actual 9 de diciembre",
) -> list[LineaPdf]:
    lineas = [
        "¡Hola, Máximo!",
        "Activá el débito automático desde la app Mercado Pago para que debitemos el total todos los meses.",
        "Consolidado",
        f"Saldo del periodo anterior {saldo_anterior}",
        f"Consumos {consolidado_consumos}",
        f"Financiaciones {financiaciones}",
        f"Impuestos e intereses {consolidado_impuestos}",
        f"Pagos anticipados {consolidado_pagos}",
        f"Ajustes y devoluciones {consolidado_ajustes}",
        f"Total a pagar {total}",
        "DETALLE DE MOVIMIENTOS",
        "Consumos",
        "Con tarjeta virtual",
        "Fecha Descripción Cuota Operación Pesos Dólares",
        *consumos,
        f"Subtotal {subtotal_consumos}",
        "Impuestos e intereses1",
        "Fecha Descripción Pesos Dólares",
        *impuestos,
        "¹ Los impuestos por consumos en moneda extranjera incluyen a todos los consumos en moneda extranjera.",
        f"Subtotal {subtotal_impuestos}",
        "Pagos anticipados",
        *(pagos or ["No realizaste pagos anticipados"]),
        *([f"Subtotal {subtotal_pagos}"] if subtotal_pagos else []),
        "Ajustes y devoluciones",
        *(ajustes or ["No tenés ajustes ni reembolsos"]),
        *([f"Subtotal {subtotal_ajustes}"] if subtotal_ajustes else []),
        f"Total a pagar {total}",
        "INFORMACIÓN ADICIONAL",
        "Ciclo de facturación",
        ciclo,
        "Cierre próximo 1 de enero Vencimiento próximo 6 de enero",
    ]
    return _lineas(*lineas)


REFERENCIA = date(2026, 12, 4)


# ──────────────────────────────────────────────
# Resumen real
# ──────────────────────────────────────────────

@pytest.mark.unit
def test_resumen_real_de_diciembre_cierra_y_trae_las_cuotas_del_scooter():
    """
    Caso real: la tarjeta de Mercado Pago no avisa sus consumos por mail. El
    primer resumen (cierre 01/12/2026) trae dos compras en cuotas que no
    estaban registradas en ningún lado.
    """
    ruta = RESUMENES / "mercadopago-2026-12.pdf"
    if not ruta.exists():
        pytest.skip("falta el resumen real de Mercado Pago")
    pdf = ruta.read_bytes()
    assert es_mercadopago(lineas_de_pdf(pdf))

    r = leer_resumen(pdf, REFERENCIA)

    assert r.cuenta == CUENTA
    assert (r.cierre, r.vencimiento) == (date(2026, 12, 1), date(2026, 12, 9))
    assert r.saldo_actual == {"ARS": Decimal("125787.83"), "USD": Decimal("0")}
    consumos = [m for m in r.movimientos if m.seccion == "consumo"]
    assert [(m.cupon, m.monto, m.cuota_actual, m.cuotas_total, m.fecha) for m in consumos] == [
        ("984739", Decimal("82546.77"), 1, 3, date(2026, 11, 26)),
        ("731553", Decimal("41749.50"), 1, 2, date(2026, 11, 26)),
    ]
    assert all(m.descripcion == "MERPAGO*SCOOTER" for m in consumos)
    (sello,) = [m for m in r.movimientos if m.seccion == "impuesto"]
    assert (sello.descripcion, sello.monto) == ("Impuesto al sello Buenos Aires", Decimal("1491.56"))


@pytest.mark.unit
def test_los_resumenes_de_bbva_no_se_toman_por_mercado_pago():
    reales = [RESUMENES / n for n in ("20261024.pdf", "20261031.pdf") if (RESUMENES / n).exists()]
    if not reales:
        pytest.skip("faltan los resúmenes reales de BBVA")
    for ruta in reales:
        assert not es_mercadopago(lineas_de_pdf(ruta.read_bytes()))


# ──────────────────────────────────────────────
# Sintéticos
# ──────────────────────────────────────────────

@pytest.mark.unit
def test_el_sintetico_cierra():
    r = parsear(_resumen(), REFERENCIA)
    assert len(r.movimientos) == 3
    assert r.cierre_anterior == date(2026, 11, 1)


@pytest.mark.unit
def test_un_consumo_que_no_suma_el_subtotal_rechaza_el_resumen():
    with pytest.raises(ResumenInvalido, match="Subtotal"):
        parsear(_resumen(subtotal_consumos="$ 124.296,28 US$ 0,00"), REFERENCIA)


@pytest.mark.unit
def test_un_subtotal_que_no_coincide_con_el_consolidado_rechaza_el_resumen():
    with pytest.raises(ResumenInvalido, match="Consolidado"):
        parsear(_resumen(consolidado_consumos="$ 124.000,00 US$ 0,00"), REFERENCIA)


@pytest.mark.unit
def test_un_total_que_no_cierra_rechaza_el_resumen():
    with pytest.raises(ResumenInvalido):
        parsear(_resumen(total="$ 125.787,84 US$ 0,00"), REFERENCIA)


@pytest.mark.unit
def test_financiaciones_sin_detalle_no_se_adivinan():
    with pytest.raises(ResumenInvalido, match="financiaciones"):
        parsear(_resumen(financiaciones="$ 5.000,00 US$ 0,00", total="$ 130.787,83 US$ 0,00"), REFERENCIA)


@pytest.mark.unit
def test_una_linea_con_importe_que_no_se_sabe_leer_rechaza_el_resumen():
    consumos = ("26/nov MERPAGO*SCOOTER 1 de 3 984739 $ 82.546,77", "Cargo raro $ 41.749,50")
    with pytest.raises(ResumenInvalido, match="no sé leer"):
        parsear(_resumen(consumos=consumos), REFERENCIA)


@pytest.mark.unit
def test_el_anio_se_deduce_aunque_el_periodo_cruce_el_fin_de_anio():
    """El resumen no imprime años: un consumo de diciembre en el resumen que cierra en enero es del año anterior."""
    r = parsear(_resumen(
        consumos=("28/dic STEAM 112233 $ 124.296,27",),
        impuestos=("1/ene Impuesto al sello Buenos Aires $ 1.491,56",),
        ciclo="Cierre actual 1 de enero Vencimiento actual 9 de enero",
    ), date(2027, 1, 3))
    assert r.cierre == date(2027, 1, 1)
    assert r.vencimiento == date(2027, 1, 9)
    assert r.cierre_anterior == date(2026, 12, 1)
    assert r.movimientos[0].fecha == date(2026, 12, 28)
    assert r.movimientos[1].fecha == date(2027, 1, 1)


@pytest.mark.unit
def test_un_consumo_en_dolares_toma_la_moneda_del_simbolo_y_no_el_numero_de_la_descripcion():
    consumos = ("20/nov ANTHROPIC* CLAUDE SUB USD 20,00 445566 US$ 20,00",
                "26/nov MERPAGO*SCOOTER 1 de 3 984739 $ 124.296,27")
    r = parsear(_resumen(
        consumos=consumos, subtotal_consumos="$ 124.296,27 US$ 20,00",
        consolidado_consumos="$ 124.296,27 US$ 20,00", total="$ 125.787,83 US$ 20,00",
    ), REFERENCIA)
    claude = r.movimientos[0]
    assert (claude.moneda, claude.monto, claude.cupon) == ("USD", Decimal("20.00"), "445566")
    assert claude.descripcion == "ANTHROPIC* CLAUDE SUB USD 20,00"
    assert claude.cuota_actual is None


@pytest.mark.unit
@pytest.mark.parametrize("pago, subtotal, consolidado", [
    ("20/nov Pago anticipado -$ 50.000,00", "-$ 50.000,00 US$ 0,00", "-$ 50.000,00 US$ 0,00"),
    ("20/nov Pago anticipado $ 50.000,00", "$ 50.000,00 US$ 0,00", "$ 50.000,00 US$ 0,00"),
])
def test_un_pago_queda_en_negativo_lo_imprima_con_el_signo_que_lo_imprima(pago, subtotal, consolidado):
    """
    Todavía no se vio un resumen con pagos: el signo con el que se imprimen no
    se adivina, lo decide el total a pagar.
    """
    r = parsear(_resumen(
        pagos=(pago,), subtotal_pagos=subtotal, consolidado_pagos=consolidado,
        total="$ 75.787,83 US$ 0,00",
    ), REFERENCIA)
    (p,) = [m for m in r.movimientos if m.seccion == "pago"]
    assert p.monto == Decimal("-50000.00")


@pytest.mark.unit
def test_una_devolucion_es_un_consumo_negativo_para_revisar():
    r = parsear(_resumen(
        ajustes=("27/nov Devolución MERPAGO*SCOOTER 731553 -$ 41.749,50",),
        subtotal_ajustes="-$ 41.749,50 US$ 0,00", consolidado_ajustes="-$ 41.749,50 US$ 0,00",
        total="$ 84.038,33 US$ 0,00",
    ), REFERENCIA)
    devolucion = r.movimientos[-1]
    assert (devolucion.seccion, devolucion.monto, devolucion.cupon) == ("consumo", Decimal("-41749.50"), "731553")


@pytest.mark.unit
def test_una_cuota_vieja_queda_con_el_anio_de_la_compra():
    """La cuota 14 de 18 se imprime con la fecha de una compra de hace más de un año."""
    r = parsear(_resumen(consumos=("15/oct NOTEBOOK 14 de 18 556677 $ 124.296,27",)), REFERENCIA)
    assert r.movimientos[0].fecha == date(2025, 10, 15)
    assert (r.movimientos[0].cuota_actual, r.movimientos[0].cuotas_total) == (14, 18)


@pytest.mark.unit
def test_el_encabezado_repetido_al_cambiar_de_pagina_no_rechaza_el_resumen():
    consumos = ("26/nov MERPAGO*SCOOTER 1 de 3 984739 $ 82.546,77",
                "Consumos",
                "Fecha Descripción Cuota Operación Pesos Dólares",
                "26/nov MERPAGO*SCOOTER 1 de 2 731553 $ 41.749,50")
    r = parsear(_resumen(consumos=consumos), REFERENCIA)
    assert len([m for m in r.movimientos if m.seccion == "consumo"]) == 2
