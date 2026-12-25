"""
Tests de los parsers de facturas contra los mails REALES de julio-agosto 2026.

Los .eml de bot/tests/fixtures/emails/ son los mensajes tal cual llegaron. Si un
proveedor cambia el template, estos tests se caen antes de que se cargue un dato
mal en la base.
"""

import email as email_lib
import html as html_lib
import json
import re
from datetime import date
from email import policy
from pathlib import Path

import pytest

from bot.tools.expensas_pdf import (
    ExpensasNoParseable, parsear_fila_unidad, unir_tokens_partidos,
)
from bot.tools.facturas import (
    FacturaIncompleta, FacturaIrrelevante, FacturaNoParseable, parsear_email,
    parsear_facturas, servicio_de_remitente,
)

FIXTURES = Path(__file__).parent / "fixtures"


# ──────────────────────────────────────────────
# Carga de fixtures (replica lo que hace gmail_reader con un mensaje real)
# ──────────────────────────────────────────────

def _a_texto(html: str) -> str:
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.I | re.S)
    html = re.sub(r"</?(tr|td|br|p|div|table|span|li|h\d)[^>]*>", "\n", html, flags=re.I)
    texto = html_lib.unescape(re.sub(r"<[^>]+>", " ", html))
    texto = re.sub(r"[ \t\xa0]+", " ", texto)
    return re.sub(r"\n\s*\n+", "\n", texto).strip()


def cargar(nombre: str) -> dict:
    ruta = FIXTURES / "emails" / f"{nombre}.eml"
    msg = email_lib.message_from_string(ruta.read_text(encoding="utf-8", errors="replace"),
                                        policy=policy.default)
    html = plano = ""
    for parte in msg.walk():
        cargatxt = parte.get_payload(decode=True)
        if not cargatxt:
            continue
        texto = cargatxt.decode(parte.get_content_charset() or "utf-8", errors="replace")
        if parte.get_content_type() == "text/html" and not html:
            html = texto
        elif parte.get_content_type() == "text/plain" and not plano:
            plano = texto
    return {
        "from": msg.get("From", ""),
        "subject": msg.get("Subject", ""),
        "html": html,
        "texto": _a_texto(html) if html else plano,
        "plano": plano,
    }


# ──────────────────────────────────────────────
# Ruteo por remitente
# ──────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("remitente, esperado", [
    ("Edenor <facturadigital@edenor.com>", "edenor"),
    ("MetroGAS Factura Digital <facturadigital@metrogas.com.ar>", "metrogas"),
    ("AySA Digital <avisos@aysadigital.com.ar>", "aysa"),
    ('"Tu Factura Personal" <facturacion@email.personal.com.ar>', "personal"),
    ("Torre Lublin <notificacion@simplesolutions.com.ar>", "consorcio_gallo"),
    ("Alguien <spam@otracosa.com>", None),
    ("", None),
])
def test_servicio_de_remitente(remitente, esperado):
    assert servicio_de_remitente(remitente) == esperado


@pytest.mark.unit
def test_dominio_parecido_no_matchea():
    """'edenor.com.falso.com' no debe rutear a Edenor."""
    assert servicio_de_remitente("x@edenor.com.falso.com") is None


# ──────────────────────────────────────────────
# Parseo de cada factura, contra el mail real
# ──────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("fixture, servicio, identificador, monto, vencimiento", [
    ("edenor",   "edenor",   "5255064586",       13405.84, date(2026, 8, 5)),
    ("metrogas", "metrogas", "40000507673",       5266.75, date(2026, 8, 14)),
    ("aysa",     "aysa",     "1929557",          30562.17, date(2026, 8, 13)),
    ("personal", "personal", "8100682932410002", 67894.40, date(2026, 8, 4)),
])
def test_parsear_factura(fixture, servicio, identificador, monto, vencimiento):
    f = parsear_email(cargar(fixture))
    assert f.servicio == servicio
    assert f.identificador == identificador
    assert f.monto == pytest.approx(monto)
    assert f.vencimiento == vencimiento


@pytest.mark.unit
def test_edenor_toma_el_primer_vencimiento_no_el_recargado():
    """El mail lista 05/08 a $13.405,84 y un 2° vencimiento a $13.460,24."""
    f = parsear_email(cargar("edenor"))
    assert f.monto == pytest.approx(13405.84)
    assert f.monto != pytest.approx(13460.24)


@pytest.mark.unit
def test_metrogas_extrae_periodo_de_liquidacion():
    f = parsear_email(cargar("metrogas"))
    assert f.periodo_desde == date(2026, 6, 4)
    assert f.periodo_hasta == date(2026, 7, 3)


@pytest.mark.unit
def test_aysa_extrae_numero_de_factura():
    """El N° de LSP aparece igual en el mail y en el PDF: es el join exacto."""
    assert parsear_email(cargar("aysa")).nro_factura == "0111B20261385"


@pytest.mark.unit
def test_aysa_normaliza_ceros_a_la_izquierda():
    """El mail dice 000001929557 y el PDF 1929557: deben normalizar al mismo id."""
    assert parsear_email(cargar("aysa")).identificador == "1929557"


# ──────────────────────────────────────────────
# AySA con varias cuentas en el mismo aviso
# ──────────────────────────────────────────────

@pytest.mark.unit
def test_aysa_con_dos_cuentas_devuelve_una_factura_por_fila():
    """
    Bug real: el aviso del 20/10/2026 trajo el depto (cuenta 1929557) y la
    baulera (cuenta 1932903, facturada aparte y por semestre) en la misma
    tabla. El parser leía solo la primera fila y la baulera se perdía sin
    aviso, con el mail marcado leído.
    """
    depto, baulera = parsear_facturas(cargar("aysa_dos_cuentas"))

    assert (depto.identificador, depto.nro_factura) == ("1929557", "0111B31630809")
    assert depto.monto == pytest.approx(32832.59)
    assert depto.vencimiento == date(2026, 11, 12)

    assert (baulera.identificador, baulera.nro_factura) == ("1932903", "0111B31161881")
    assert baulera.monto == pytest.approx(19120.69)
    assert baulera.vencimiento == date(2026, 11, 10)


@pytest.mark.unit
def test_cada_factura_de_aysa_lleva_todos_los_botones_y_ninguno_de_baja():
    """
    El PDF se empareja con su factura por contenido al bajarlo, no por el orden
    de los botones: por eso cada factura lleva los dos links candidatos.
    """
    email = cargar("aysa_dos_cuentas")
    depto, baulera = parsear_facturas(email)

    assert len(depto.pdf_urls) == 2
    assert depto.pdf_urls == baulera.pdf_urls
    assert _href_de(email["html"], "link de baja") not in depto.pdf_urls


@pytest.mark.unit
def test_un_mail_de_una_sola_cuenta_sigue_dando_una_factura():
    assert len(parsear_facturas(cargar("aysa"))) == 1


@pytest.mark.unit
def test_parsear_email_no_se_queda_con_la_primera_si_hay_varias():
    """Quien espera una sola factura no puede recibir la primera y perder el resto."""
    with pytest.raises(FacturaNoParseable, match="2 facturas"):
        parsear_email(cargar("aysa_dos_cuentas"))


@pytest.mark.unit
def test_expensas_devuelve_los_links_al_pdf():
    """El mail de expensas no trae monto: señaliza que hay que bajar el PDF."""
    with pytest.raises(FacturaIncompleta) as exc:
        parsear_email(cargar("consorcio_gallo"))
    urls = exc.value.pdf_urls
    assert len(urls) == 2
    assert all(u.startswith("https://simplesolutionscloud.s3.") for u in urls)


@pytest.mark.unit
def test_remitente_desconocido_falla_ruidosamente():
    """Nunca adivinar: un remitente no registrado es un error explícito."""
    with pytest.raises(FacturaNoParseable):
        parsear_email({"from": "x@desconocido.com", "subject": "", "texto": "", "html": ""})


@pytest.mark.unit
def test_formato_cambiado_falla_en_vez_de_inventar():
    """Si Edenor rediseña el mail, el parser tiene que romper, no devolver basura."""
    roto = cargar("edenor")
    roto["texto"] = "Hola, tu factura ya está disponible. Saludos."
    with pytest.raises(FacturaNoParseable):
        parsear_email(roto)


# ──────────────────────────────────────────────
# Expensas: fila de la unidad funcional
# ──────────────────────────────────────────────

@pytest.mark.unit
def test_unir_tokens_partidos():
    """El PDF parte '258.198,55' en '2' + '58.198,55' con ~3pt de separación."""
    palabras = [
        {"text": "2",         "x0": 955.2, "x1": 958.2},
        {"text": "58.198,55", "x0": 958.5, "x1": 1000.0},
    ]
    assert unir_tokens_partidos(palabras) == ["258.198,55"]


@pytest.mark.unit
def test_tokens_separados_no_se_unen():
    """Dos columnas distintas están a más de 20pt: no deben fusionarse."""
    palabras = [
        {"text": "9.200,00", "x0": 847.9, "x1": 890.0},
        {"text": "0,01",     "x0": 925.4, "x1": 940.0},
    ]
    assert unir_tokens_partidos(palabras) == ["9.200,00", "0,01"]


@pytest.mark.unit
def test_fila_uf255_da_el_total_correcto():
    """Verificado contra el comprobante de transferencia al consorcio."""
    fila = json.loads((FIXTURES / "expensas_uf255_fila.json").read_text(encoding="utf-8"))
    assert parsear_fila_unidad(fila, "255") == pytest.approx(258198.55)


@pytest.mark.unit
def test_fila_de_otra_unidad_es_rechazada():
    fila = json.loads((FIXTURES / "expensas_uf255_fila.json").read_text(encoding="utf-8"))
    with pytest.raises(ExpensasNoParseable):
        parsear_fila_unidad(fila, "306")


@pytest.mark.unit
def test_total_que_no_cierra_es_rechazado():
    """Si la aritmética no da, el parser no debe devolver un número dudoso."""
    fila = [
        {"text": "255",       "x0": 16.3,  "x1": 30.0},
        {"text": "100,00",    "x0": 100.0, "x1": 140.0},
        {"text": "200,00",    "x0": 200.0, "x1": 240.0},
        {"text": "999.999,99", "x0": 300.0, "x1": 360.0},
    ]
    with pytest.raises(ExpensasNoParseable):
        parsear_fila_unidad(fila, "255")


# ──────────────────────────────────────────────
# Mails reenviados desde otra casilla
# ──────────────────────────────────────────────

@pytest.mark.unit
def test_reenvio_automatico_de_gmail_preserva_el_ruteo():
    """El reenvío automático mantiene el From: original: no cambia nada."""
    email = cargar("edenor")
    assert parsear_email(email).servicio == "edenor"


@pytest.mark.unit
def test_remitente_alternativo_rescata_el_ruteo():
    """Si el From: quedó reescrito, se busca el emisor en Reply-To y afines."""
    email = cargar("edenor")
    email["from"] = "Mi Otra Casilla <yo@gmail.com>"
    email["remitentes_alternativos"] = ["facturadigital@edenor.com"]
    assert parsear_email(email).servicio == "edenor"


@pytest.mark.unit
def test_sin_ningun_remitente_conocido_falla_con_ese_mensaje():
    """El mensaje exacto importa: el poller lo usa para decidir el fallback."""
    email = cargar("edenor")
    email["from"] = "yo@gmail.com"
    with pytest.raises(FacturaNoParseable, match="remitente no registrado"):
        parsear_email(email)


@pytest.mark.unit
def test_slug_explicito_saltea_el_ruteo_por_remitente():
    """Vía que usa el poller cuando identifica el servicio por número de cuenta."""
    email = cargar("edenor")
    email["from"] = "desconocido@gmail.com"
    assert parsear_email(email, slug="edenor").monto == pytest.approx(13405.84)


@pytest.mark.unit
def test_slug_inexistente_falla_claro():
    with pytest.raises(FacturaNoParseable, match="no hay parser"):
        parsear_email(cargar("edenor"), slug="inventado")


@pytest.mark.unit
def test_personal_trae_el_link_de_descarga_del_pdf():
    """
    Su mail permite bajar el PDF sin login (AySA es el otro).
    Se lo lleva en pdf_urls para que el poller lo archive solo.
    """
    urls = parsear_email(cargar("personal")).pdf_urls
    assert len(urls) == 1
    assert urls[0].startswith("https://tufactura.personal.com.ar/facdigital-web/Consulta?q=")


@pytest.mark.unit
def test_el_link_de_personal_vive_solo_en_el_text_plain():
    """
    En el HTML el botón apunta al redirector de tracking, así que si el parser
    mirara `texto` (derivado del HTML) se quedaría sin link y en silencio.
    """
    email = cargar("personal")
    assert "tufactura.personal.com.ar" not in email["html"]
    assert "tufactura.personal.com.ar" in email["plano"]


@pytest.mark.unit
def test_sin_link_la_factura_se_registra_igual():
    """El PDF es un extra: su ausencia no puede costar el registro del importe."""
    f = parsear_email(cargar("personal") | {"plano": ""})
    assert f.pdf_urls == ()
    assert f.monto == pytest.approx(67894.40)
    assert f.vencimiento == date(2026, 8, 4)


# ──────────────────────────────────────────────
# El link de descarga de Edenor
# ──────────────────────────────────────────────

@pytest.mark.unit
def test_edenor_trae_el_link_de_descarga_del_pdf():
    """Se guarda el destino ya decodificado, no el link del tracker."""
    urls = parsear_email(cargar("edenor")).pdf_urls
    assert len(urls) == 1
    assert urls[0].startswith("https://edenordigital.com/descarga_de_factura?token=")


@pytest.mark.unit
def test_el_link_de_edenor_no_esta_escrito_en_el_mail():
    """
    Está en base64 adentro del link de tracking: si el parser buscara la URL de
    descarga como texto no encontraría nada, y en silencio.
    """
    email = cargar("edenor")
    assert "descarga_de_factura" not in email["html"]
    assert parsear_email(email).pdf_urls


@pytest.mark.unit
def test_de_todos_los_links_del_mail_de_edenor_solo_uno_es_la_factura():
    """
    El mail trae una docena de links del mismo tracker —el portal, el login, las
    redes, los términos— indistinguibles entre sí salvo por su destino.
    """
    email = cargar("edenor")
    tracking = re.findall(r'href="(https://relaytrk\.edenor\.com[^"]+)"', email["html"])
    assert len(set(tracking)) > 5
    assert len(parsear_email(email).pdf_urls) == 1


@pytest.mark.unit
def test_edenor_sin_boton_la_factura_se_registra_igual():
    """El PDF es un extra: su ausencia no puede costar el registro del importe."""
    f = parsear_email(cargar("edenor") | {"html": ""})
    assert f.pdf_urls == ()
    assert f.monto == pytest.approx(13405.84)


@pytest.mark.unit
def test_un_tracking_que_no_decodifica_no_rompe_el_parseo():
    """Si Edenor cambia el formato del link, se pierde el PDF, no la factura."""
    from bot.tools.facturas import _urls_factura_edenor
    roto = '<a href="https://relaytrk.edenor.com/Click/Track?p=@@@">x</a>'
    assert _urls_factura_edenor({"html": roto}) == ()


@pytest.mark.unit
def test_metrogas_no_trae_pdf_descargable():
    """Su mail solo enlaza el portal con login: ese PDF sigue entrando a mano."""
    assert parsear_email(cargar("metrogas")).pdf_urls == ()


# ──────────────────────────────────────────────
# El botón de descarga de AySA
# ──────────────────────────────────────────────

def _href_de(html: str, texto_del_link: str) -> str:
    """El href del <a> cuyo texto contiene `texto_del_link`."""
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", html, re.I | re.S):
        if texto_del_link.lower() in re.sub(r"<[^>]+>", " ", m.group(2)).lower():
            return html_lib.unescape(re.search(r'href="([^"]+)"', m.group(1)).group(1))
    raise AssertionError(f"el fixture no tiene un link {texto_del_link!r}")


@pytest.mark.unit
def test_aysa_trae_el_link_de_descarga_del_pdf():
    """El botón "Descargar" sirve el PDF sin login, en dos redirecciones."""
    urls = parsear_email(cargar("aysa")).pdf_urls
    assert len(urls) == 1
    assert urls[0] == _href_de(cargar("aysa")["html"], "Descargar")


@pytest.mark.unit
def test_el_link_de_baja_de_aysa_nunca_se_toma_por_el_de_descarga():
    """
    El de baja y el de descarga son URLs del mismo redirector de tracking:
    indistinguibles salvo por lo que dice el link. Seguir el equivocado nos daría
    de baja de la factura digital —dejarían de llegar los mails— y no habría
    ningún error que lo delate.
    """
    urls = parsear_email(cargar("aysa")).pdf_urls
    assert _href_de(cargar("aysa")["html"], "link de baja") not in urls


@pytest.mark.unit
def test_los_demas_links_del_mail_de_aysa_quedan_afuera():
    """Términos y condiciones, Oficina Virtual, redes: ninguno es el PDF."""
    email = cargar("aysa")
    urls = parsear_email(email).pdf_urls
    for otro in ("aquí", "Oficina Virtual", "www.aysa.com.ar"):
        assert _href_de(email["html"], otro) not in urls


@pytest.mark.unit
def test_aysa_sin_boton_la_factura_se_registra_igual():
    """El PDF es un extra: su ausencia no puede costar el registro del importe."""
    f = parsear_email(cargar("aysa") | {"html": ""})
    assert f.pdf_urls == ()
    assert f.monto == pytest.approx(30562.17)
    assert f.nro_factura == "0111B20261385"


@pytest.mark.unit
@pytest.mark.parametrize("html, motivo", [
    ('<a href="https://x.com/a" title="Descarga tu factura">Bajar</a>', "por el title"),
    ('<a href="https://x.com/a">Descargá tu factura</a>', "por el texto"),
])
def test_el_boton_se_reconoce_por_cualquiera_de_las_dos_señales(html, motivo):
    """Si AySA cambia el texto del botón o le saca el title, sigue habiendo una."""
    from bot.tools.facturas import _urls_factura_aysa
    assert _urls_factura_aysa({"html": html}) == ("https://x.com/a",), motivo


@pytest.mark.unit
@pytest.mark.parametrize("html", [
    '<a href="https://x.com/baja">Descargar la baja del servicio</a>',
    '<a href="https://x.com/u" title="Descargar">unsubscribe</a>',
    '<a href="http://x.com/a">Descargar</a>',          # sin https
    '<a title="Descarga tu factura">Descargar</a>',    # sin href
])
def test_lo_que_no_es_un_boton_de_descarga_se_descarta(html):
    from bot.tools.facturas import _urls_factura_aysa
    assert _urls_factura_aysa({"html": html}) == ()


@pytest.mark.unit
def test_personal_acepta_el_asunto_nuevo_con_monto_a_pagar():
    """
    Bug real: el 23/12/2026 Personal pasó de "El saldo total es $X y vence el D"
    a "El monto a pagar es $X y vence el D". El cuerpo seguía igual, pero la
    factura no se registraba y el mail quedaba trabado sin leer.
    """
    email = cargar("personal")
    email["subject"] = "El monto a pagar es $79.482,20 y vence el 05/01/2027"
    f = parsear_email(email)
    assert f.servicio == "personal"
    assert f.identificador == "8100682932410002"
    assert f.monto == pytest.approx(79482.20)
    assert f.vencimiento == date(2027, 1, 5)


@pytest.mark.unit
def test_personal_tolera_el_prefijo_fwd_en_el_asunto():
    """Personal parsea desde el asunto, y el reenvío le antepone 'Fwd:'."""
    email = cargar("personal")
    email["subject"] = "Fwd: " + email["subject"]
    f = parsear_email(email)
    assert f.monto == pytest.approx(67894.40)
    assert f.vencimiento == date(2026, 8, 4)


# ──────────────────────────────────────────────
# Ruido del mismo remitente (promos, avisos)
# ──────────────────────────────────────────────

@pytest.mark.unit
def test_la_promo_de_personal_no_se_confunde_con_una_factura():
    """
    Personal manda promos desde facturacion@email.personal.com.ar, el mismo
    remitente que la factura. Sin esta distinción cada promo sería una falsa
    alarma por Telegram — y las falsas alarmas hacen que dejes de leer las reales.
    """
    with pytest.raises(FacturaIrrelevante):
        parsear_email(cargar("personal_promo"))


@pytest.mark.unit
def test_la_promo_trae_montos_señuelo_que_no_deben_tomarse():
    """El cuerpo dice $4.000, $2.000 y $6.000: ninguno es una factura."""
    promo = cargar("personal_promo")
    assert "6.000" in promo["subject"] or "6.000" in promo["texto"]
    with pytest.raises(FacturaIrrelevante):
        parsear_email(promo)


@pytest.mark.unit
def test_el_recordatorio_de_vencimiento_de_personal_no_es_una_factura():
    """
    Bug real: "📅 En pocos días vence tu factura" llega del mismo remitente que
    la factura y trae "Referente de pago" en el cuerpo, uno de los marcadores.
    Pasaba el filtro, el parser no encontraba el saldo en el asunto y alertaba
    cada 15 minutos. La factura que recuerda ya entró con el aviso original.
    """
    with pytest.raises(FacturaIrrelevante):
        parsear_email(cargar("personal_recordatorio"))


@pytest.mark.unit
def test_un_asunto_de_personal_desconocido_con_referente_sigue_alertando():
    """La contracara: solo se descarta el recordatorio, no cualquier formato nuevo."""
    raro = {"from": "Personal <facturacion@email.personal.com.ar>",
            "subject": "Tu nueva factura", "texto": "Referente de pago\n8100682932410002",
            "html": ""}
    with pytest.raises(FacturaNoParseable):
        parsear_email(raro)


@pytest.mark.unit
def test_la_factura_real_de_personal_sigue_pasando():
    """La contracara: el marcador no puede descartar la factura verdadera."""
    assert parsear_email(cargar("personal")).monto == pytest.approx(67894.40)


@pytest.mark.unit
@pytest.mark.parametrize("fixture", ["edenor", "metrogas", "aysa"])
def test_ningun_aviso_real_queda_descartado_por_los_marcadores(fixture):
    """Un falso negativo descartaría una factura en silencio: el error caro."""
    assert parsear_email(cargar(fixture)) is not None


@pytest.mark.unit
def test_expensas_sigue_señalando_que_hay_que_bajar_el_pdf():
    with pytest.raises(FacturaIncompleta):
        parsear_email(cargar("consorcio_gallo"))


@pytest.mark.unit
def test_mail_generico_de_un_remitente_conocido_se_descarta():
    generico = {"from": "Edenor <facturadigital@edenor.com>",
                "subject": "Cortes programados en tu zona",
                "texto": "Te informamos que habrá un corte el martes.", "html": ""}
    with pytest.raises(FacturaIrrelevante):
        parsear_email(generico)


@pytest.mark.unit
def test_ante_la_duda_se_procesa_y_falla_ruidosamente():
    """
    Criterio: si aparece un marcador pero el formato cambió, tiene que ser
    FacturaNoParseable (alerta), no FacturaIrrelevante (silencio).
    """
    ambiguo = {"from": "Edenor <facturadigital@edenor.com>",
               "subject": "Novedades", "texto": "TOTAL A PAGAR proximamente", "html": ""}
    with pytest.raises(FacturaNoParseable):
        parsear_email(ambiguo)


@pytest.mark.unit
def test_aviso_del_consorcio_no_es_factura():
    """
    Regresión: el logo del mail del consorcio vive en el MISMO bucket S3 que los
    PDFs de expensas, así que el marcador por substring daba positivo en cualquier
    aviso (ascensor, cortes de agua). El mail entraba al parser, no encontraba
    ningún href y alertaba cada 15 minutos como si el formato se hubiera roto.

    Fixture real: "Aviso: Ascensor de servicio" — trae el logo del bucket y ni un
    solo href a un PDF.
    """
    with pytest.raises(FacturaIrrelevante):
        parsear_email(cargar("consorcio_gallo_aviso"))


@pytest.mark.unit
def test_expensas_reales_siguen_pasando_el_filtro():
    """La contracara: el mail de expensas de verdad no puede quedar afuera."""
    with pytest.raises(FacturaIncompleta) as exc:
        parsear_email(cargar("consorcio_gallo"))
    assert exc.value.pdf_urls, "tienen que salir los links a los PDFs"


@pytest.mark.unit
def test_adjunto_del_consorcio_que_no_es_expensa():
    """
    Bug real: "Primero Cobro de Edificar Seguros" (17/11/2026) trae un PDF adjunto,
    la liquidación del seguro, y la plataforma de la administración sirve TODO
    adjunto desde el mismo bucket S3 que las expensas. El href al bucket alcanzaba
    para pasar el filtro, el PDF no tenía la fila de la unidad y el bot alertaba
    "No pude leer el PDF de expensas", dejando el mail sin leer para siempre.

    Un link al bucket solo dice "trae un adjunto", no "es una expensa". La señal
    es el asunto: todos los avisos de expensas desde julio son "EXPENSA <MES> <AÑO>".
    """
    with pytest.raises(FacturaIrrelevante):
        parsear_email(cargar("consorcio_gallo_adjunto"))


@pytest.mark.unit
def test_expensa_sin_links_falla_ruidosamente():
    """Si el asunto dice expensa pero no hay PDFs, el formato cambió: se avisa."""
    email = cargar("consorcio_gallo")
    email["html"] = "<p>Se adjunta expensa del mes.</p>"
    with pytest.raises(FacturaNoParseable):
        parsear_email(email)
