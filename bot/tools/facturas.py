"""
Parseo determinístico de mails de "factura disponible" de servicios fijos.

Un parser por remitente, elegido por el dominio del From. Sin LLM: estos mails
llegan con formato idéntico todos los meses, así que un regex anclado en labels
es más confiable que un modelo (falla ruidosamente en vez de inventar un número).

Si un parser no reconoce el formato NO hay fallback a IA: se levanta
FacturaNoParseable, el mail queda sin leer y se avisa por Telegram. Un formato
nuevo debe ser una señal para escribir un parser, no un costo invisible.
"""

import base64
import binascii
import html as html_lib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qs, urlparse

from bot.tools.edenor_pdf import es_url_de_descarga
from bot.tools.montos import parse_monto_ar, parse_fecha_ar, MontoInvalido

logger = logging.getLogger(__name__)

__all__ = [
    "FacturaParseada", "FacturaNoParseable", "FacturaIncompleta",
    "FacturaIrrelevante", "SERVICIOS",
    "parsear_email", "parsear_facturas", "servicio_de_remitente",
]


class FacturaNoParseable(Exception):
    """El mail vino de un remitente conocido pero no se pudo extraer la factura."""


class FacturaIrrelevante(Exception):
    """
    El mail vino de un remitente conocido pero NO es un aviso de factura.

    Los proveedores mandan promociones desde la misma casilla: Personal usa
    facturacion@email.personal.com.ar tanto para la factura como para "Ahorrá
    hasta $6.000 con débito automático". Sin esta distinción, cada promo
    generaría una falsa alarma, y las falsas alarmas hacen que dejes de leer
    las verdaderas.
    """


class FacturaIncompleta(Exception):
    """
    El mail identifica la factura pero los datos están en un PDF enlazado.
    Lleva las URLs para que el caller las descargue y complete el parseo.
    """

    def __init__(self, pdf_urls: tuple[str, ...]):
        super().__init__(f"datos en PDF ({len(pdf_urls)} archivos)")
        self.pdf_urls = pdf_urls


@dataclass(frozen=True)
class FacturaParseada:
    servicio: str                  # slug estable, nunca el nombre visible
    identificador: str             # cuenta/cliente/referente — la clave de matching
    monto: float
    vencimiento: date
    periodo_desde: date | None = None
    periodo_hasta: date | None = None
    nro_factura: str | None = None
    pdf_urls: tuple[str, ...] = ()


# ──────────────────────────────────────────────
# Registry: dominio del remitente → slug de servicio
# El nombre visible del recurrente ("Consorcio Gallo", "Metrogas") vive en la DB;
# acá solo se usan slugs e identificadores.
# ──────────────────────────────────────────────

SERVICIOS: dict[str, str] = {
    "edenor.com": "edenor",
    "metrogas.com.ar": "metrogas",
    "aysadigital.com.ar": "aysa",
    "email.personal.com.ar": "personal",
    "simplesolutions.com.ar": "consorcio_gallo",
}


def servicio_de_remitente(*remitentes: str) -> str | None:
    """
    Devuelve el slug del servicio a partir de una o más cabeceras de remitente.

    Se aceptan varias porque los mails pueden llegar reenviados desde otra
    casilla: el reenvío automático de Gmail preserva el From: original, pero
    otros esquemas dejan el emisor real en Reply-To o X-Forwarded-For.
    """
    for remitente in remitentes:
        for m in re.finditer(r"@([\w.\-]+)", remitente or ""):
            dominio = m.group(1).lower().rstrip(">").rstrip(".")
            for sufijo, slug in SERVICIOS.items():
                if dominio == sufijo or dominio.endswith("." + sufijo):
                    return slug
    return None


# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def _norm_id(valor: str) -> str:
    """
    Normaliza un identificador para comparación.
    Edenor lo escribe espaciado ('5 255 064 586'), AySA con ceros a la izquierda
    en el mail ('000001929557') y sin ellos en el PDF ('1929557').
    """
    limpio = re.sub(r"[^\dA-Za-z]", "", valor or "")
    solo_digitos = limpio.isdigit()
    return limpio.lstrip("0") if solo_digitos else limpio.upper()


def _buscar(patron: str, texto: str, campo: str) -> re.Match:
    m = re.search(patron, texto, re.IGNORECASE)
    if not m:
        raise FacturaNoParseable(f"no encontré {campo}")
    return m


def _monto(raw: str, campo: str = "monto") -> float:
    try:
        return parse_monto_ar(raw)
    except MontoInvalido as e:
        raise FacturaNoParseable(f"{campo} ilegible: {raw!r}") from e


def _fecha(raw: str, campo: str = "vencimiento") -> date:
    try:
        return parse_fecha_ar(raw)
    except MontoInvalido as e:
        raise FacturaNoParseable(f"{campo} ilegible: {raw!r}") from e


# Monto seguido de fecha: el layout de tabla que usan MetroGAS y AySA, donde el
# importe y el vencimiento son celdas contiguas.
_MONTO_LUEGO_FECHA = r"\$\s*([\d.,]+)\s*\n\s*(\d{2}/\d{2}/\d{4})"


# ──────────────────────────────────────────────
# Parsers por servicio
# ──────────────────────────────────────────────

# El mail de Edenor no tiene un botón con texto: los botones son imágenes. Pero
# su link de tracking lleva el destino real adentro, en base64
# ({"linkUrl": "https://edenordigital.com/descarga_de_factura?token=…"}), así que
# el criterio no es lo que dice el link sino a dónde va. Elegir por destino es
# más fuerte que elegir por texto: el link al portal, el de las redes y el de
# términos y condiciones quedan afuera por construcción, no por una lista de
# palabras. Y como el destino ya viene en el mail, no hace falta pasar por el
# tracker para descubrirlo.
_RE_HREF_EDENOR = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def _destino_del_tracking(url: str) -> str | None:
    """El linkUrl que el tracker de Edenor lleva en base64, si es que lo lleva."""
    codificado = parse_qs(urlparse(url).query).get("p", [""])[0]
    if not codificado:
        return None
    try:
        datos = json.loads(base64.urlsafe_b64decode(codificado + "=" * (-len(codificado) % 4)))
    except (ValueError, binascii.Error):
        return None
    destino = datos.get("linkUrl") if isinstance(datos, dict) else None
    return destino if isinstance(destino, str) else None


def _urls_factura_edenor(email: dict) -> tuple[str, ...]:
    """Los links a la descarga del PDF, sin duplicados y en orden de aparición."""
    urls = []
    for href in _RE_HREF_EDENOR.findall(email.get("html", "")):
        destino = _destino_del_tracking(html_lib.unescape(href))
        if destino and es_url_de_descarga(destino):
            urls.append(destino)
    return tuple(dict.fromkeys(urls))


def _parse_edenor(email: dict) -> FacturaParseada:
    t = email["texto"]
    cuenta = _buscar(r"N[úu]mero de cuenta\s*\n\s*([\d\s]{6,20})", t, "número de cuenta")
    # Ojo: Edenor lista 1er y 2do vencimiento (el 2do con recargo). Va el primero.
    monto = _buscar(r"TOTAL A PAGAR\s*\n?\s*\$\s*([\d.,]+)", t, "total a pagar")
    vto = _buscar(r"VENCIMIENTO\s*\n\s*(\d{2}/\d{2}/\d{4})", t, "vencimiento")
    return FacturaParseada(
        servicio="edenor",
        identificador=_norm_id(cuenta.group(1)),
        monto=_monto(monto.group(1)),
        vencimiento=_fecha(vto.group(1)),
        # El PDF es un extra: si el botón no está, la factura se registra igual
        # y el repaso de los lunes se encarga de reclamar el documento.
        pdf_urls=_urls_factura_edenor(email),
    )


def _parse_metrogas(email: dict) -> FacturaParseada:
    t = email["texto"]
    cliente = _buscar(r"N[úu]mero de cliente:\s*(\d+)", t, "número de cliente")
    par = _buscar(_MONTO_LUEGO_FECHA, t, "importe y vencimiento")

    desde = hasta = None
    periodo = re.search(
        r"Per[íi]odo de liquidaci[óo]n:\s*(\d{2}/\d{2}/\d{4})\s*A\s*(\d{2}/\d{2}/\d{4})", t, re.I
    )
    if periodo:
        desde, hasta = _fecha(periodo.group(1), "período desde"), _fecha(periodo.group(2), "período hasta")

    return FacturaParseada(
        servicio="metrogas",
        identificador=_norm_id(cliente.group(1)),
        monto=_monto(par.group(1)),
        vencimiento=_fecha(par.group(2)),
        periodo_desde=desde,
        periodo_hasta=hasta,
    )


# El botón "Descargar" del aviso de AySA sirve el PDF sin login, pero su URL es
# la del redirector de tracking del proveedor de mailing: es indistinguible de
# la de CUALQUIER otro link del mail, incluido el de baja de la factura digital.
# Por eso el botón se elige por lo que dice —su texto o su title, dos señales
# independientes— y no por su URL, y todo lo que hable de baja se descarta antes
# de mirar nada más: seguir ese link por error nos borraría del aviso que este
# bot lee todos los meses, y sin ningún error visible.
_RE_ANCLA = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_RE_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_RE_TITLE = re.compile(r"""title\s*=\s*["']([^"']*)["']""", re.IGNORECASE)

# "Descargar", "Descargá tu factura", "Descarga tu factura": alcanza la raíz.
_DESCARGA = ("descarg",)
# Frases, no la palabra suelta: "baja" a secas también está adentro de "Bajar",
# que es un nombre perfectamente posible para el botón que SÍ queremos.
_BAJA = ("de baja", "baja del", "unsubscribe", "suscri")


def _urls_factura_aysa(email: dict) -> tuple[str, ...]:
    """Los links del botón de descarga, sin duplicados y en orden de aparición."""
    urls = []
    for atributos, interior in _RE_ANCLA.findall(email.get("html", "")):
        href = _RE_HREF.search(atributos)
        if not href:
            continue
        url = html_lib.unescape(href.group(1)).strip()
        if not url.lower().startswith("https://"):
            continue

        titulo = _RE_TITLE.search(atributos)
        texto = re.sub(r"<[^>]+>", " ", interior)
        etiqueta = html_lib.unescape(f"{titulo.group(1) if titulo else ''} {texto}").lower()

        if any(p in etiqueta for p in _BAJA):
            continue
        if any(p in etiqueta for p in _DESCARGA):
            urls.append(url)
    return tuple(dict.fromkeys(urls))


# Una fila de la tabla de AySA: cuenta, N° de factura, domicilio, localidad,
# importe y vencimiento, una celda por línea. El tramo del medio admite hasta
# cuatro líneas sin "$" para no atarse a cuántas celdas de domicilio haya, pero
# no puede cruzar un importe: así una fila nunca se come el monto de la otra.
_RE_FILA_AYSA = re.compile(
    r"^\s*(\d{6,14})\s*\n\s*(\S+)\s*\n(?:[^\n$]*\n){0,4}?"
    r"\s*\$\s*([\d.,]+)\s*\n\s*(\d{2}/\d{2}/\d{4})",
    re.MULTILINE,
)


def _parse_aysa(email: dict) -> tuple[FacturaParseada, ...]:
    """
    Una factura por fila de la tabla. Bug real: en octubre de 2026 llegó un mail
    con dos filas —el depto (cuenta 1929557) y la baulera (1932903), que AySA
    factura aparte y por semestre— y el parser leía solo la primera. La de la
    baulera se perdía sin aviso y el mail se marcaba leído.
    """
    t = email["texto"]
    # AySA arma la tabla con TODOS los encabezados primero y después los valores:
    # las filas empiezan tras el último encabezado ("Vencimiento").
    encabezado = _buscar(r"Vencimiento\s*\n", t, "la tabla de facturas")
    filas = list(_RE_FILA_AYSA.finditer(t, encabezado.end()))
    if not filas:
        raise FacturaNoParseable("no encontré cuenta, número de factura e importe")

    # Cada fila tiene su botón, pero acá no se emparejan por orden: todas las
    # facturas llevan todos los links, y al bajar se queda el PDF que menciona
    # su N° de factura (ver descargar_factura_aysa). El PDF es un extra: si no
    # hay botón, la factura se registra igual y el repaso de los lunes lo reclama.
    urls = _urls_factura_aysa(email)
    return tuple(
        FacturaParseada(
            servicio="aysa",
            identificador=_norm_id(fila.group(1)),
            monto=_monto(fila.group(3)),
            vencimiento=_fecha(fila.group(4)),
            nro_factura=fila.group(2).strip(),
            pdf_urls=urls,
        )
        for fila in filas
    )


# El link con token que sirve el PDF sin login. Vive SOLO en la parte text/plain
# del mail —en el HTML el botón apunta al redirector de tracking de Personal—,
# así que se busca en `plano` y no en el texto derivado del HTML.
_RE_PDF_PERSONAL = re.compile(
    r"https://tufactura\.personal\.com\.ar/facdigital-web/Consulta\?q=[^\s\"'<>]+",
    re.IGNORECASE,
)


def _urls_factura_personal(email: dict) -> tuple[str, ...]:
    """Los links de descarga del PDF, sin duplicados y en orden de aparición."""
    fuente = email.get("plano") or email.get("texto", "")
    return tuple(dict.fromkeys(_RE_PDF_PERSONAL.findall(fuente)))


# Personal cambió la redacción el 23/12/2026: "El saldo total es $X y vence el D"
# pasó a "El monto a pagar es $X y vence el D". Se aceptan las dos.
_RE_ASUNTO_PERSONAL = (
    r"(?:saldo total|monto a pagar) es\s*\$?\s*([\d.,]+)\s*y vence el\s*(\d{2}/\d{2}/\d{4})"
)


def _parse_personal(email: dict) -> FacturaParseada:
    # Personal pone monto y vencimiento en el asunto: es la fuente más estable,
    # inmune a cualquier rediseño del cuerpo del mail.
    asunto = email.get("subject", "")
    m = _buscar(_RE_ASUNTO_PERSONAL, asunto, "saldo y vencimiento en el asunto")
    ref = _buscar(r"Referente de pago\s*\n\s*(\d{10,20})", email["texto"], "referente de pago")
    # El PDF es un extra: si el link no está, la factura se registra igual y el
    # repaso de los lunes se encarga de reclamar el documento.
    return FacturaParseada(
        servicio="personal",
        identificador=_norm_id(ref.group(1)),
        monto=_monto(m.group(1)),
        vencimiento=_fecha(m.group(2)),
        pdf_urls=_urls_factura_personal(email),
    )


# Solo href: el mismo bucket sirve también el logo del mail vía <img src>, así que
# buscar el dominio suelto da positivo en CUALQUIER mail del consorcio.
_RE_PDF_EXPENSAS = re.compile(
    r"href=[\"'](https://simplesolutionscloud\.s3\.[\w.\-]+/[\w/\-]+)",
    re.IGNORECASE,
)


def _urls_pdf_expensas(html: str) -> tuple[str, ...]:
    """Los links a los PDFs de expensas, sin duplicados y en orden de aparición."""
    return tuple(dict.fromkeys(_RE_PDF_EXPENSAS.findall(html)))


def _parse_consorcio_gallo(email: dict) -> FacturaParseada:
    """
    Expensas: el mail no trae monto ni vencimiento, solo links a los PDFs en S3
    (públicos, sin auth). Este parser devuelve la factura *incompleta* con las
    URLs; el monto sale de expensas_pdf.parsear_unidades().
    """
    urls = _urls_pdf_expensas(email.get("html", ""))
    if not urls:
        raise FacturaNoParseable("no encontré los links a los PDFs de expensas")
    raise FacturaIncompleta(urls)


# Marcadores que identifican un aviso de factura frente al resto de lo que manda
# el mismo remitente (promos, encuestas, avisos de corte).
#
# Criterio deliberadamente PERMISIVO: alcanza con que aparezca uno. Un falso
# positivo cuesta una alerta molesta; un falso negativo descarta una factura
# real en silencio, que es el error caro. Ante la duda, se procesa.
_MARCADORES: dict[str, tuple[str, ...]] = {
    "edenor":          ("total a pagar", "totalapagar", "número de cuenta"),
    "metrogas":        ("número de cliente", "numero de cliente", "período de liquidación"),
    "aysa":            ("factura n", "importe", "cuenta:"),
    "personal":        ("saldo total es", "monto a pagar es", "referente de pago"),
}


def _es_aviso_expensas(email: dict) -> bool:
    """
    El consorcio manda avisos de todo (cortes de agua, ascensor) con el mismo
    template, y el logo de ese template sale del MISMO bucket S3 que los PDFs de
    expensas. Por eso el marcador "simplesolutionscloud.s3" daba positivo en todos:
    alcanzaba con que el mail trajera el logo, y después el parser no encontraba
    ningún href y alertaba como si el formato se hubiera roto.

    Tampoco alcanza un href al bucket: la plataforma sirve desde ahí CUALQUIER
    adjunto ("Primero Cobro de Edificar Seguros" traía la liquidación del seguro),
    así que un link solo dice "trae un PDF", no "es una expensa".

    La señal es el asunto: todos los avisos de expensas son "EXPENSA <MES> <AÑO>".
    Si algún mes cambiara y el mail se descartara, no se pierde en silencio: el
    repaso semanal de recordatorios reclama la factura del consorcio que falta.
    Con el asunto correcto y sin links, el parser sí alerta: el formato cambió.
    """
    return "expensa" in email.get("subject", "").lower()


def _es_aviso_personal(email: dict) -> bool:
    """
    Unos días antes del vencimiento Personal manda "📅 En pocos días vence tu
    factura" desde la misma casilla. Trae "Referente de pago" en el cuerpo, así
    que los marcadores lo dejaban pasar y el parser alertaba por no encontrar el
    saldo en el asunto. Recuerda una factura que ya entró con el aviso original.

    Se descarta solo lo que se reconoce como recordatorio; cualquier otro mail
    con marcadores sigue al parser y, si el formato cambió, alerta.
    """
    asunto = email.get("subject", "").lower()
    if "saldo total es" in asunto or "monto a pagar es" in asunto:
        return True
    cuerpo = email.get("texto", "").lower()
    if "vence tu factura" in asunto or "recordatorio de vencimiento" in cuerpo:
        return False
    heno = " ".join((asunto, cuerpo, email.get("html", "").lower()))
    return any(m in heno for m in _MARCADORES["personal"])


# Servicios cuyo "¿es un aviso de factura?" no se resuelve con substrings sueltos.
_PREDICADOS = {
    "consorcio_gallo": _es_aviso_expensas,
    "personal": _es_aviso_personal,
}


def _es_aviso_de_factura(slug: str, email: dict) -> bool:
    """True si el mail parece un aviso de factura y no otra cosa del mismo emisor."""
    predicado = _PREDICADOS.get(slug)
    if predicado:
        return predicado(email)

    marcadores = _MARCADORES.get(slug)
    if not marcadores:
        return True  # servicio sin marcadores definidos: no filtramos nada

    heno = " ".join((
        email.get("subject", ""), email.get("texto", ""), email.get("html", ""),
    )).lower()
    return any(m in heno for m in marcadores)


_PARSERS = {
    "edenor": _parse_edenor,
    "metrogas": _parse_metrogas,
    "aysa": _parse_aysa,
    "personal": _parse_personal,
    "consorcio_gallo": _parse_consorcio_gallo,
}


def parsear_email(email: dict, slug: str | None = None) -> FacturaParseada:
    """
    La factura de un mail que trae una sola. Si trae varias levanta
    FacturaNoParseable en vez de quedarse con la primera: descartar las demás
    es justo el fallo silencioso que hay que evitar. El poller usa
    parsear_facturas().
    """
    facturas = parsear_facturas(email, slug)
    if len(facturas) > 1:
        raise FacturaNoParseable(f"el mail trae {len(facturas)} facturas, no una")
    return facturas[0]


def parsear_facturas(email: dict, slug: str | None = None) -> tuple[FacturaParseada, ...]:
    """
    Parsea un mail de factura. Devuelve una o más: AySA manda en un mismo aviso
    las facturas de todas las cuentas del titular.

    `email` necesita: from, subject, texto (cuerpo ya convertido a texto plano) y
    opcionalmente html (para extraer links) y remitentes_alternativos.

    `slug` fuerza un parser concreto: lo usa el poller cuando el remitente no se
    reconoce (mail reenviado) pero sí encontró el número de cuenta en el cuerpo.

    Levanta FacturaNoParseable si el remitente es desconocido o el formato cambió,
    y FacturaIncompleta si los datos están en un PDF enlazado.
    """
    if slug is None:
        slug = servicio_de_remitente(
            email.get("from", ""), *email.get("remitentes_alternativos", [])
        )
    if slug is None:
        raise FacturaNoParseable(f"remitente no registrado: {email.get('from')!r}")
    if slug not in _PARSERS:
        raise FacturaNoParseable(f"no hay parser para el servicio {slug!r}")

    if not _es_aviso_de_factura(slug, email):
        raise FacturaIrrelevante(
            f"mail de {slug} sin marcadores de factura (asunto: {email.get('subject', '')[:60]!r})"
        )

    resultado = _PARSERS[slug](email)
    facturas = resultado if isinstance(resultado, tuple) else (resultado,)
    for factura in facturas:
        logger.info(
            "Factura parseada: %s · %s · $%s · vence %s",
            factura.servicio, factura.identificador, factura.monto, factura.vencimiento,
        )
    return facturas
