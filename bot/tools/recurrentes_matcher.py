"""
Matching entre gastos de Gmail y gastos_recurrentes en 4 capas:
  1. Alias exacto    → auto-vincular (confianza 1.0)
  2. Fuzzy ≥ 85      → auto-vincular (confianza alta)
  3. LLM ≥ 0.80      → auto-vincular (el modelo lo confirma)
  4. LLM 0.50-0.79   → pedir confirmación al usuario vía Telegram

Filtros duros previos: moneda exacta, monto ±20%, fecha ±12 días del proximo_vencimiento.
"""

import base64
import calendar
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date, timedelta

from rapidfuzz import fuzz

from bot.db import queries
from bot.llm_client import generar_json

logger = logging.getLogger(__name__)

FUZZY_AUTO = 85
FUZZY_LLM = 55          # umbral para dejar que el LLM arbitre (antes 60)
MONTO_TOL = 0.20        # variación "cómoda"; dentro de esto no se penaliza
MONTO_TOL_HARD = 0.60   # rechazo duro solo si el monto difiere muchísimo
FECHA_WINDOW = 25       # días; ventana holgada para cadencias irregulares (antes 12)



# ──────────────────────────────────────────────
# Tipos
# ──────────────────────────────────────────────

@dataclass
class CandidatoMatch:
    recurrente: dict
    confianza: float  # 0-1
    metodo: str       # 'alias' | 'fuzzy' | 'llm' | 'usuario_pendiente'


# ──────────────────────────────────────────────
# Normalización
# ──────────────────────────────────────────────

def _normalizar(text: str) -> str:
    text = text.lower()
    text = re.sub(r'\.(com|net|org|ar|io)\b', '', text)
    text = re.sub(r'[*.\-_/\\]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


# ──────────────────────────────────────────────
# Filtros duros
# ──────────────────────────────────────────────

def _motivo_rechazo(
    gasto: dict, rec: dict, *, es_alias: bool = False, otra_moneda: bool = False,
) -> str | None:
    """
    Devuelve None si el recurrente es candidato viable, o un string con el
    motivo del descarte (para logging/observabilidad).

    Los alias aprendidos solo exigen coincidencia de moneda: se confía en el
    aprendizaje previo y se ignoran las variaciones de monto/fecha.

    Los fijos "sin día fija" (dia_del_mes NULL) no tienen vencimiento real, así que
    se ignora la ventana de fecha y se matchea por moneda + monto + nombre.

    Con `otra_moneda` un recurrente en otra moneda sigue siendo candidato, sin
    comparar montos (no hay cómo); el nombre tiene que alcanzar solo.
    """
    mon_g = (gasto.get('moneda') or 'ARS').upper()
    mon_r = (rec.get('moneda') or 'ARS').upper()
    if mon_g != mon_r and not otra_moneda:
        return f"moneda {mon_g}!={mon_r}"

    if es_alias:
        return None
    if mon_g != mon_r:
        return None

    try:
        mg = float(gasto.get('monto_original') or 0)
        mr = float(rec.get('monto_original') or 0)
        if mr > 0 and abs(mg - mr) / mr > MONTO_TOL_HARD:
            return f"monto {mg} vs esperado {mr} (>{int(MONTO_TOL_HARD * 100)}%)"
    except (ValueError, ZeroDivisionError):
        pass

    # Fijos sin día fija: no hay vencimiento con sentido, se omite el filtro de fecha.
    sin_dia = rec.get('dia_del_mes') is None
    prox = rec.get('proximo_vencimiento')
    if prox and not sin_dia:
        try:
            dg = date.fromisoformat(str(gasto.get('fecha') or date.today()))
            dr = date.fromisoformat(str(prox))
            if abs((dg - dr).days) > FECHA_WINDOW:
                return f"fecha {dg} fuera de ±{FECHA_WINDOW}d de {dr}"
        except ValueError:
            pass

    return None


# ──────────────────────────────────────────────
# Árbitro LLM
# ──────────────────────────────────────────────

def _score_llm(gasto: dict, rec: dict) -> float:
    """
    Confianza 0-1 de que el gasto corresponde al recurrente.

    Propaga la excepción si el LLM no está disponible. Antes devolvía 0.0, que es
    indistinguible de "el modelo dice que no matchea": el gasto quedaba sin vincular
    y sin aviso. Acá el gasto ya está guardado, así que reintentar no sirve; lo que
    corresponde es avisarle al usuario para que lo vincule a mano.
    """
    prompt = f"""¿Este pago corresponde al recurrente indicado? Respondé SOLO con JSON.

Pago recibido:
- Comercio: {gasto.get('comercio') or gasto.get('descripcion')}
- Monto: {gasto.get('monto_original')} {gasto.get('moneda')}
- Fecha: {gasto.get('fecha')}

Recurrente esperado:
- Descripción: {rec.get('descripcion')}
- Monto esperado: {rec.get('monto_original')} {rec.get('moneda')}
- Próximo vencimiento: {rec.get('proximo_vencimiento')}

{{"match": true, "confianza": 0.0-1.0, "razon": "..."}}"""

    data = generar_json(prompt)
    return float(data.get('confianza', 0)) if data.get('match') else 0.0


# ──────────────────────────────────────────────
# Motor de matching principal
# ──────────────────────────────────────────────

METODOS_AUTOMATICOS = ('alias', 'fuzzy', 'llm')


def _periodo(fecha: str, frecuencia: str | None) -> tuple[str, str]:
    """Primer y último día del período del recurrente que contiene `fecha`."""
    d = date.fromisoformat(str(fecha))
    frecuencia = frecuencia or 'mensual'
    if frecuencia == 'anual':
        desde, hasta = date(d.year, 1, 1), date(d.year, 12, 31)
    elif frecuencia == 'semestral':
        desde = date(d.year, 1 if d.month <= 6 else 7, 1)
        hasta = date(d.year, 6, 30) if d.month <= 6 else date(d.year, 12, 31)
    elif frecuencia == 'semanal':
        desde = d - timedelta(days=d.weekday())
        hasta = desde + timedelta(days=6)
    else:
        desde = d.replace(day=1)
        hasta = d.replace(day=calendar.monthrange(d.year, d.month)[1])
    return desde.isoformat(), hasta.isoformat()


def _periodo_anterior(fecha: str, frecuencia: str | None) -> tuple[str, str]:
    """El período inmediatamente anterior al que contiene `fecha`."""
    desde, _ = _periodo(fecha, frecuencia)
    return _periodo((date.fromisoformat(desde) - timedelta(days=1)).isoformat(), frecuencia)


def encontrar_candidato_db(gasto: dict) -> CandidatoMatch | None:
    """
    Consulta DB y corre el pipeline de matching.
    Llamar con asyncio.to_thread desde código async.

    Un recurrente se cobra una vez por período, pero un débito puede adelantarse
    (Mapfre cobró el 03/05 y el 31/05: el segundo era la cuota de junio). Por
    eso se miran el período anterior y el actual juntos: con menos de dos
    cobros vinculados entre ambos hay un período libre donde imputarlo y se
    vincula solo. Si los dos ya están ocupados, un match automático baja a
    "preguntar": es un cargo distinto del mismo comercio (una propina de
    PedidosYa contra Plus) o un cobro duplicado, y eso lo decide el usuario.

    Solo cuenta el período inmediato anterior: los huecos más viejos los
    resuelve la conciliación del resumen, no cualquier cargo parecido.
    """
    candidato = _buscar_candidato(gasto)
    if candidato is None or candidato.metodo not in METODOS_AUTOMATICOS or not gasto.get('fecha'):
        return candidato

    rec = candidato.recurrente
    desde, _ = _periodo_anterior(gasto['fecha'], rec.get('frecuencia'))
    _, hasta = _periodo(gasto['fecha'], rec.get('frecuencia'))
    vinculados = queries.contar_gastos_vinculados_entre(
        rec['id'], desde, hasta, excluir_gasto_id=gasto.get('id'),
    )
    if vinculados >= 2:
        logger.info(
            "  %r ya tiene %d pagos vinculados entre %s y %s → se pregunta al usuario",
            rec.get('descripcion'), vinculados, desde, hasta,
        )
        return CandidatoMatch(recurrente=rec, confianza=candidato.confianza, metodo='usuario_pendiente')
    return candidato


def sugerir_recurrente(gasto: dict) -> dict | None:
    """
    El recurrente al que probablemente corresponde un gasto, sin LLM: solo
    alias confirmado o fuzzy alto. Es una sugerencia para la conciliación del
    resumen; vincular lo decide el usuario.

    Acepta un recurrente en otra moneda: caso real, YouTube Premium es un fijo
    en pesos (así llega el aviso de Visa) y el resumen lo cobra en dólares.
    Primero se busca en la misma moneda, así un fijo en pesos no le gana a uno
    en dólares del mismo comercio.
    """
    candidato = _buscar_candidato(gasto, con_llm=False)
    if candidato is None:
        candidato = _buscar_candidato(gasto, con_llm=False, otra_moneda=True)
    return candidato.recurrente if candidato else None


def _buscar_candidato(gasto: dict, con_llm: bool = True, otra_moneda: bool = False) -> CandidatoMatch | None:
    recurrentes = queries.obtener_recurrentes_activos()
    if not recurrentes:
        logger.info("Match recurrente: no hay recurrentes activos")
        return None

    aliases = queries.obtener_aliases_recurrentes()
    comercio = gasto.get('comercio') or gasto.get('descripcion') or ''
    comercio_norm = _normalizar(comercio)

    logger.info(
        "Match recurrente: comercio=%r norm=%r monto=%s %s fecha=%s | %d activos",
        comercio, comercio_norm, gasto.get('monto_original'),
        gasto.get('moneda'), gasto.get('fecha'), len(recurrentes),
    )

    # Capa 1: alias exacto (bypass de monto/fecha; solo exige moneda)
    if comercio_norm in aliases:
        rec_id = aliases[comercio_norm]
        rec = next((r for r in recurrentes if str(r['id']) == rec_id), None)
        if rec is None:
            logger.info("  alias '%s' apunta a recurrente %s inactivo/eliminado", comercio_norm, rec_id)
        else:
            motivo = _motivo_rechazo(gasto, rec, es_alias=True, otra_moneda=otra_moneda)
            if motivo is None:
                logger.info("  → alias exacto → recurrente %s (%s)", rec_id, rec.get('descripcion'))
                return CandidatoMatch(recurrente=rec, confianza=1.0, metodo='alias')
            logger.info("  alias '%s' descartado: %s", comercio_norm, motivo)

    # Candidatos que pasan filtros duros (logueando cada descarte)
    candidatos: list[dict] = []
    for r in recurrentes:
        motivo = _motivo_rechazo(gasto, r, otra_moneda=otra_moneda)
        if motivo is None:
            candidatos.append(r)
        else:
            logger.debug("  descartado %r: %s", r.get('descripcion'), motivo)
    if not candidatos:
        logger.info("  → sin candidatos tras filtros duros")
        return None

    # Alias conocidos por recurrente, para enriquecer el fuzzy con lo aprendido
    aliases_por_rec: dict[str, list[str]] = {}
    for alias_norm, rid in aliases.items():
        aliases_por_rec.setdefault(str(rid), []).append(alias_norm)

    def _mejor_score(r: dict) -> int:
        objetivos = [_normalizar(r.get('descripcion', ''))]
        objetivos += aliases_por_rec.get(str(r['id']), [])
        objetivos = [o for o in objetivos if o]
        if not objetivos:
            return 0
        return max(
            max(
                fuzz.ratio(comercio_norm, o),
                fuzz.token_set_ratio(comercio_norm, o),
                fuzz.partial_ratio(comercio_norm, o),
            )
            for o in objetivos
        )

    # Capa 2: fuzzy (key= evita comparar dicts en empates de score)
    scored = sorted(((_mejor_score(r), r) for r in candidatos), key=lambda t: t[0], reverse=True)
    best_score, best_rec = scored[0]
    logger.info("  mejor fuzzy=%d → %r", best_score, best_rec.get('descripcion'))

    if best_score >= FUZZY_AUTO:
        logger.info("  → auto-vinculado por fuzzy (score=%d)", best_score)
        return CandidatoMatch(recurrente=best_rec, confianza=best_score / 100, metodo='fuzzy')

    # Capas 3-4: el LLM sólo si hay candidato razonablemente cercano
    if con_llm and best_score >= FUZZY_LLM:
        conf = _score_llm(gasto, best_rec)
        logger.info("  LLM confianza=%.2f", conf)
        if conf >= 0.80:
            return CandidatoMatch(recurrente=best_rec, confianza=conf, metodo='llm')
        if conf >= 0.50:
            return CandidatoMatch(recurrente=best_rec, confianza=conf, metodo='usuario_pendiente')

    logger.info("  → sin match (mejor score=%d < %d)", best_score, FUZZY_LLM)
    return None


# ──────────────────────────────────────────────
# Vinculación
# ──────────────────────────────────────────────

def confirmar_vinculacion(
    gasto_id: str,
    rec: dict,
    comercio: str,
    guardar_alias: bool,
    confirmado_usuario: bool = False,
    nuevo_monto: float | None = None,
    fecha_pago: str | None = None,
    moneda: str | None = None,
) -> None:
    """
    Vincula el gasto al recurrente, actualiza su monto esperado al último
    observado y avanza proximo_vencimiento (anclado a la fecha del pago).

    Un pago en otra moneda que el recurrente no le toca el monto: los US$ 3 de
    YouTube no son $3 del fijo en pesos.
    """
    queries.vincular_gasto_recurrente(gasto_id, rec['id'])

    misma_moneda = moneda is None or moneda.upper() == (rec.get('moneda') or 'ARS').upper()
    if nuevo_monto is not None and misma_moneda:
        try:
            queries.actualizar_monto_recurrente(rec['id'], float(nuevo_monto))
        except (ValueError, TypeError):
            logger.warning("nuevo_monto inválido (%r), no se actualizó el recurrente %s", nuevo_monto, rec['id'])

    if rec.get('proximo_vencimiento'):
        queries.avanzar_proximo_vencimiento(
            rec['id'], rec.get('frecuencia', 'mensual'), rec['proximo_vencimiento'], fecha_pago=fecha_pago
        )

    if guardar_alias and comercio:
        queries.upsert_alias_recurrente(rec['id'], _normalizar(comercio), confirmado_por_usuario=confirmado_usuario)


# ──────────────────────────────────────────────
# Confirmación por Telegram
# ──────────────────────────────────────────────

def _empaquetar(gasto_id: str, rec_id: str) -> str:
    """
    Los dos UUID enteros, comprimidos para entrar en los 64 bytes que Telegram
    permite en callback_data ("mr:y:" + 22 + ":" + 22 = 50).

    El botón lleva todo lo necesario para resolverse solo. Antes guardaba una
    clave corta y el resto vivía en un dict en memoria, así que cada reinicio
    del bot dejaba muertas las confirmaciones que estaban esperando respuesta.
    """
    def corto(valor: str) -> str:
        return base64.urlsafe_b64encode(uuid.UUID(str(valor)).bytes).rstrip(b"=").decode()

    return f"{corto(gasto_id)}:{corto(rec_id)}"


def _desempaquetar(key: str) -> tuple[str, str] | None:
    """Inverso de _empaquetar. None si la clave no tiene ese formato."""
    partes = key.split(":")
    if len(partes) != 2:
        return None
    try:
        gasto_id, rec_id = (
            str(uuid.UUID(bytes=base64.urlsafe_b64decode(p + "=="))) for p in partes
        )
    except (ValueError, TypeError):
        return None
    return gasto_id, rec_id


async def solicitar_confirmacion_telegram(bot, chat_id: int, gasto: dict, candidato: CandidatoMatch) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    gasto_id = gasto['id']
    rec_id = candidato.recurrente['id']
    key = _empaquetar(gasto_id, rec_id)

    comercio = gasto.get('comercio') or gasto.get('descripcion') or '?'
    monto = gasto.get('monto_original', 0)
    moneda_sym = 'USD ' if gasto.get('moneda') == 'USD' else '$'
    rec_desc = candidato.recurrente['descripcion']

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Sí, vincular", callback_data=f"mr:y:{key}"),
            InlineKeyboardButton("❌ No es este", callback_data=f"mr:n:{key}"),
        ],
        [InlineKeyboardButton("🔗 Sí, y recordar siempre", callback_data=f"mr:a:{key}")],
    ])

    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"🔍 *¿Vincular pago a recurrente?*\n"
            f"• Pago: *{comercio}* · {moneda_sym}{monto:,.2f}\n"
            f"• Recurrente: _{rec_desc}_\n"
            f"• Confianza: {int(candidato.confianza * 100)}%"
        ),
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


async def procesar_callback(query) -> str:
    """
    Procesa un CallbackQuery de confirmación de match.
    Retorna texto de respuesta para editar el mensaje original.
    """
    data = query.data  # "mr:{accion}:{key}"
    parts = data.split(':', 2)
    if len(parts) != 3 or parts[0] != 'mr':
        return "Acción desconocida."

    _, accion, key = parts
    ids = _desempaquetar(key)
    if ids is None:
        # Botón de un mensaje anterior a este formato: no hay cómo resolverlo.
        return "Esta confirmación expiró. Vinculá el gasto desde la web."

    gasto_id, rec_id = ids

    gasto = queries.obtener_gasto_por_id(gasto_id)
    if gasto is None:
        return "Ese gasto ya no existe (¿lo borraste?). No vinculé nada."
    if gasto.get('recurrente_id'):
        return "Este gasto ya está vinculado a un recurrente."

    comercio = gasto.get('comercio') or gasto.get('descripcion') or ''
    monto = gasto.get('monto_original')
    fecha = gasto.get('fecha')

    if accion == 'n':
        return "Entendido, no se vinculó."

    rec = next(
        (r for r in queries.obtener_recurrentes_activos() if str(r['id']) == rec_id),
        None,
    )
    if rec is None:
        return "No encontré el recurrente, puede haber sido eliminado."

    guardar_alias = (accion == 'a')
    confirmar_vinculacion(
        gasto_id, rec, comercio=comercio, guardar_alias=guardar_alias,
        confirmado_usuario=guardar_alias, nuevo_monto=monto, fecha_pago=fecha,
    )
    sufijo = " (alias guardado para próximas veces)" if guardar_alias else ""
    return f"✅ Vinculado a *{rec['descripcion']}*{sufijo}"
