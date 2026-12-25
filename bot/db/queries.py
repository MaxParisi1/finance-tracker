"""
Queries de bajo nivel contra Supabase.
Todas las funciones devuelven dicts o listas de dicts crudos.
La lógica de negocio vive en bot/tools/.
"""

import logging
from datetime import date
from typing import Any
from .supabase_client import get_client

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Gastos
# ──────────────────────────────────────────────

def insertar_gasto(gasto: dict) -> dict:
    client = get_client()
    res = client.table("gastos").insert(gasto).execute()
    logger.info("Gasto insertado id=%s descripcion=%r", res.data[0].get("id"), gasto.get("descripcion"))
    return res.data[0]


def obtener_gastos(filtros: dict) -> list[dict]:
    """
    filtros admitidos:
      mes (int), anio (int), categoria (str), medio_pago (str),
      moneda (str), fecha_desde (str YYYY-MM-DD), fecha_hasta (str YYYY-MM-DD),
      busqueda (str) → texto libre contra descripcion/comercio (todos los meses)
    """
    client = get_client()
    q = client.table("gastos").select("*").is_("deleted_at", "null")

    if "busqueda" in filtros:
        term = filtros["busqueda"].lower()
        q = q.or_(f"descripcion.ilike.%{term}%,comercio.ilike.%{term}%")
    elif "mes" in filtros and "anio" in filtros:
        mes = int(filtros["mes"])
        anio = int(filtros["anio"])
        fecha_desde = date(anio, mes, 1).isoformat()
        if mes == 12:
            fecha_hasta = date(anio + 1, 1, 1).isoformat()
        else:
            fecha_hasta = date(anio, mes + 1, 1).isoformat()
        q = q.gte("fecha", fecha_desde).lt("fecha", fecha_hasta)
    elif "fecha_desde" in filtros:
        q = q.gte("fecha", filtros["fecha_desde"])
        if "fecha_hasta" in filtros:
            q = q.lte("fecha", filtros["fecha_hasta"])

    if "categoria" in filtros:
        q = q.eq("categoria", filtros["categoria"])
    if "medio_pago" in filtros:
        q = q.eq("medio_pago", filtros["medio_pago"])
    if "moneda" in filtros:
        q = q.eq("moneda", filtros["moneda"])

    q = q.order("fecha", desc=True)
    res = q.execute()
    return res.data


def existe_gasto_con_email(message_id: str) -> bool:
    """
    True si ya existe un gasto importado desde ese email de Gmail.
    Idempotencia: evita duplicados si el proceso muere entre guardar_gasto()
    y mark_as_read() y el email se reprocesa en el siguiente ciclo.
    """
    client = get_client()
    res = (
        client.table("gastos")
        .select("id")
        .eq("email_message_id", message_id)
        .limit(1)
        .execute()
    )
    return bool(res.data)


def obtener_gasto_por_id(gasto_id: str) -> dict | None:
    client = get_client()
    res = (
        client.table("gastos")
        .select("*")
        .eq("id", gasto_id)
        .is_("deleted_at", "null")
        .execute()
    )
    return res.data[0] if res.data else None


def obtener_comercios() -> list[str]:
    """Devuelve todos los nombres de comercio distintos, ordenados alfabéticamente."""
    client = get_client()
    res = (
        client.table("gastos")
        .select("comercio")
        .is_("deleted_at", "null")
        .execute()
    )
    unique = sorted({r["comercio"] for r in res.data if r.get("comercio")})
    return unique


def eliminar_gasto(gasto_id: str) -> bool:
    """Soft delete: marca el gasto como eliminado sin borrarlo de la DB."""
    from datetime import datetime, timezone
    client = get_client()
    client.table("gastos").update(
        {"deleted_at": datetime.now(timezone.utc).isoformat()}
    ).eq("id", gasto_id).execute()
    logger.info("Gasto eliminado (soft delete) id=%s", gasto_id)
    return True


def buscar_gasto_para_reverso(
    comercio: str, monto: float, sufijo: str, fecha: str, dias: int = 30
) -> dict | None:
    """
    Encuentra el gasto que un reverso de Prisma viene a anular.

    Un reverso llega como un mail aparte, con su propio message_id, así que la
    idempotencia por email no lo detecta: hay que reconocer el consumo original
    por sus datos. Se exige coincidencia exacta de comercio, monto y tarjeta —
    tres campos juntos no colisionan por casualidad— y cercanía en la fecha.

    Devuelve el más reciente que califique, o None si no hay ninguno (puede
    pasar si el reverso se procesa antes que su consumo).
    """
    from datetime import date as _date, timedelta as _timedelta

    d = _date.fromisoformat(fecha)
    client = get_client()
    res = (
        client.table("gastos")
        .select("*")
        .eq("comercio", comercio)
        .eq("monto_original", monto)
        .ilike("tarjeta", f"%{sufijo}")
        .gte("fecha", (d - _timedelta(days=dias)).isoformat())
        .lte("fecha", (d + _timedelta(days=dias)).isoformat())
        .is_("deleted_at", "null")
        .order("fecha", desc=True)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


# ──────────────────────────────────────────────
# Gastos recurrentes
# ──────────────────────────────────────────────


def obtener_recurrentes_activos() -> list[dict]:
    client = get_client()
    res = (
        client.table("gastos_recurrentes")
        .select("*")
        .eq("activo", True)
        .order("proximo_vencimiento")
        .execute()
    )
    return res.data


def vincular_gasto_recurrente(gasto_id: str, recurrente_id: str) -> None:
    client = get_client()
    client.table("gastos").update({"recurrente_id": recurrente_id}).eq("id", gasto_id).execute()
    logger.info("Gasto %s vinculado a recurrente %s", gasto_id, recurrente_id)


def _siguiente_vencimiento(d: date, frecuencia: str) -> date:
    """Avanza una fecha un período según la frecuencia, con clamp de fin de mes."""
    import calendar as _cal
    from datetime import timedelta
    if frecuencia == "anual":
        return d.replace(year=d.year + 1, day=min(d.day, _cal.monthrange(d.year + 1, d.month)[1]))
    if frecuencia == "semanal":
        return d + timedelta(days=7)
    mes, anio = (d.month + 1, d.year) if d.month < 12 else (1, d.year + 1)
    return d.replace(year=anio, month=mes, day=min(d.day, _cal.monthrange(anio, mes)[1]))


def avanzar_proximo_vencimiento(
    recurrente_id: str, frecuencia: str, proximo_actual: str, fecha_pago: str | None = None
) -> None:
    """
    Avanza proximo_vencimiento al menos un período. Si el pago llegó tarde
    (proximo_actual quedó en el pasado), sigue avanzando hasta superar la fecha
    del pago, evitando que la ventana de matching futura quede desalineada.
    """
    frecuencia = frecuencia or "mensual"
    d = date.fromisoformat(str(proximo_actual))
    ancla = date.fromisoformat(str(fecha_pago)) if fecha_pago else date.today()

    nueva = _siguiente_vencimiento(d, frecuencia)
    guard = 0
    while nueva <= ancla and guard < 120:
        nueva = _siguiente_vencimiento(nueva, frecuencia)
        guard += 1

    client = get_client()
    client.table("gastos_recurrentes").update({"proximo_vencimiento": nueva.isoformat()}).eq("id", recurrente_id).execute()
    logger.info("Recurrente %s → proximo_vencimiento=%s", recurrente_id, nueva)


def actualizar_monto_recurrente(recurrente_id: str, nuevo_monto: float) -> None:
    """Actualiza el monto esperado del recurrente al último observado."""
    client = get_client()
    client.table("gastos_recurrentes").update({"monto_original": nuevo_monto}).eq("id", recurrente_id).execute()
    logger.info("Recurrente %s → monto_original=%s", recurrente_id, nuevo_monto)


def gastos_entre(desde: str, hasta: str) -> list[dict]:
    """Gastos vigentes con fecha en [desde, hasta], con lo que necesita la conciliación."""
    client = get_client()
    res = (
        client.table("gastos")
        .select("id, fecha, monto_original, moneda, comercio, descripcion, tarjeta, medio_pago, fuente, recurrente_id")
        .is_("deleted_at", "null")
        .gte("fecha", desde)
        .lte("fecha", hasta)
        .order("fecha")
        .execute()
    )
    return res.data


def contar_gastos_vinculados_entre(
    recurrente_id: str, desde: str, hasta: str, excluir_gasto_id: str | None = None
) -> int:
    """Cuántos gastos vigentes vinculados al recurrente tienen fecha en [desde, hasta]."""
    client = get_client()
    q = (
        client.table("gastos")
        .select("id", count="exact")
        .eq("recurrente_id", recurrente_id)
        .is_("deleted_at", "null")
        .gte("fecha", desde)
        .lte("fecha", hasta)
    )
    if excluir_gasto_id:
        q = q.neq("id", excluir_gasto_id)
    return q.execute().count or 0


def obtener_aliases_recurrentes() -> dict[str, str]:
    """
    Retorna dict {comercio_normalizado: recurrente_id}, solo de los alias que
    confirmó el usuario. Un alias se saltea monto y fecha: uno que aprendió solo
    el matcher (antes se guardaban así) no merece esa confianza.
    """
    client = get_client()
    res = (
        client.table("recurrentes_aliases")
        .select("comercio_normalizado, recurrente_id")
        .eq("confirmado_por_usuario", True)
        .execute()
    )
    return {r["comercio_normalizado"]: r["recurrente_id"] for r in res.data}


def upsert_alias_recurrente(recurrente_id: str, comercio_normalizado: str, confirmado_por_usuario: bool) -> None:
    client = get_client()
    client.table("recurrentes_aliases").upsert(
        {"recurrente_id": recurrente_id, "comercio_normalizado": comercio_normalizado, "confirmado_por_usuario": confirmado_por_usuario},
        on_conflict="comercio_normalizado",
    ).execute()


# ──────────────────────────────────────────────
# Categorías
# ──────────────────────────────────────────────

def obtener_categorias_activas() -> list[dict]:
    client = get_client()
    res = (
        client.table("categorias")
        .select("nombre, descripcion, color, icono")
        .eq("activa", True)
        .order("nombre")
        .execute()
    )
    return res.data


# ──────────────────────────────────────────────
# Tipos de cambio histórico
# ──────────────────────────────────────────────

def insertar_tipo_cambio(fecha: str, tipo: str, valor: float) -> None:
    """Upsert: si ya existe el par (fecha, tipo), no falla."""
    client = get_client()
    client.table("tipos_cambio_historico").upsert(
        {"fecha": fecha, "tipo": tipo, "valor": valor},
        on_conflict="fecha,tipo",
    ).execute()


# ──────────────────────────────────────────────
# Archivos Drive (comprobantes/facturas)
# ──────────────────────────────────────────────

def insertar_archivo_drive(archivo: dict) -> dict:
    client = get_client()
    res = client.table("archivos_drive").insert(archivo).execute()
    logger.info(
        "Archivo Drive insertado id=%s file=%s",
        res.data[0].get("id"),
        archivo.get("drive_file_name"),
    )
    return res.data[0]


# ──────────────────────────────────────────────
# Tarjetas
# ──────────────────────────────────────────────

def buscar_tarjeta_por_sufijo(sufijo: str) -> dict | None:
    client = get_client()
    res = (
        client.table("tarjetas")
        .select("*")
        .eq("sufijo", sufijo)
        .execute()
    )
    return res.data[0] if res.data else None


def insertar_tarjeta(tarjeta: dict) -> dict:
    client = get_client()
    res = client.table("tarjetas").insert(tarjeta).execute()
    logger.info("Tarjeta creada sufijo=%s tipo=%s", tarjeta.get("sufijo"), tarjeta.get("tipo"))
    return res.data[0]


# ──────────────────────────────────────────────
# Servicios fijos y facturas
# ──────────────────────────────────────────────

def obtener_servicio_por_identificador(identificador: str) -> dict | None:
    """
    Resuelve un servicio a partir de un identificador YA NORMALIZADO
    (número de cuenta, cliente, referente, CBU o CUIT).

    Es el único camino de ruteo: nunca se matchea por nombre ni por dirección.
    servicios_identificadores.valor es UNIQUE, así que no puede haber ambigüedad.
    """
    client = get_client()
    res = (
        client.table("servicios_identificadores")
        .select("tipo, valor, servicios(*)")
        .eq("valor", identificador)
        .limit(1)
        .execute()
    )
    if not res.data:
        return None

    fila = res.data[0]
    servicio = fila.get("servicios")
    if not servicio or not servicio.get("activo"):
        return None

    return {**servicio, "identificador_tipo": fila["tipo"], "identificador": fila["valor"]}


def obtener_factura_por_email(message_id: str, servicio_id: str) -> dict | None:
    """
    Factura de ese servicio ya creada a partir de ese mail, si existe
    (idempotencia del poller). Es por servicio porque un mismo aviso de AySA
    trae las facturas de varias cuentas.
    """
    client = get_client()
    res = (
        client.table("facturas")
        .select("*")
        .eq("email_message_id", message_id)
        .eq("servicio_id", servicio_id)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


def obtener_factura_por_vencimiento(servicio_id: str, vencimiento: str) -> dict | None:
    """
    Factura del servicio con ese vencimiento exacto. Sirve para resolver la
    carrera contra el índice único (servicio_id, vencimiento) sin duplicar.
    """
    client = get_client()
    res = (
        client.table("facturas")
        .select("*")
        .eq("servicio_id", servicio_id)
        .eq("vencimiento", vencimiento)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


def insertar_factura(factura: dict) -> dict:
    client = get_client()
    res = client.table("facturas").insert(factura).execute()
    creada = res.data[0]
    logger.info(
        "Factura insertada id=%s servicio=%s $%s vence=%s",
        creada.get("id"), factura.get("servicio_id"),
        factura.get("monto"), factura.get("vencimiento"),
    )
    return creada


def obtener_facturas_pendientes(servicio_id: str | None = None) -> list[dict]:
    """Facturas impagas, de un servicio o de todos, más próximas a vencer primero."""
    client = get_client()
    q = client.table("facturas").select("*, servicios(slug, nombre)").eq("estado", "pendiente")
    if servicio_id:
        q = q.eq("servicio_id", servicio_id)
    return q.order("vencimiento").execute().data


def marcar_factura_pagada(factura_id: str, gasto_id: str, fecha_pago: str) -> dict:
    """
    Vincula el pago a la factura. Solo aplica sobre facturas pendientes: si otro
    proceso ya la saldó, no se pisa y se devuelve {} (el caller decide).
    """
    client = get_client()
    res = (
        client.table("facturas")
        .update({"estado": "pagada", "gasto_id": gasto_id, "fecha_pago": fecha_pago})
        .eq("id", factura_id)
        .eq("estado", "pendiente")
        .execute()
    )
    if not res.data:
        logger.warning("Factura %s no se marcó pagada (¿ya estaba saldada?)", factura_id)
        return {}
    logger.info("Factura %s pagada con gasto %s", factura_id, gasto_id)
    return res.data[0]


def vincular_archivos_de_factura_a_gasto(factura_id: str, gasto_id: str) -> list[dict]:
    """
    Apunta al gasto todos los archivos de la factura que todavía no tienen uno.

    El PDF de la factura se archiva antes de pagarla, cuando el gasto no existe:
    sin este paso quedaba para siempre sin vincular. No pisa un vínculo previo.
    """
    client = get_client()
    res = (
        client.table("archivos_drive")
        .update({"gasto_id": gasto_id})
        .eq("factura_id", factura_id)
        .is_("gasto_id", "null")
        .execute()
    )
    return res.data


def obtener_facturas_sin_pdf(servicio_id: str) -> list[dict]:
    """
    Facturas del servicio, en cualquier estado salvo anulada, que todavía no
    tienen archivado su PDF. Son las únicas candidatas para una factura que
    llega tarde y no se puede ubicar por vencimiento.
    """
    client = get_client()
    res = (
        client.table("facturas")
        .select("*, archivos_drive(tipo)")
        .eq("servicio_id", servicio_id)
        .neq("estado", "anulada")
        .order("vencimiento")
        .execute()
    )
    return [
        {k: v for k, v in f.items() if k != "archivos_drive"}
        for f in res.data
        if not any(a.get("tipo") == "factura" for a in f.get("archivos_drive") or [])
    ]


def obtener_ultima_factura(servicio_id: str) -> dict | None:
    """
    Última factura del servicio por vencimiento, en cualquier estado.
    Se usa como referencia de plausibilidad del monto: la anterior suele estar
    pagada, así que filtrar por pendientes daría None casi siempre.
    """
    client = get_client()
    res = (
        client.table("facturas")
        .select("*")
        .eq("servicio_id", servicio_id)
        .neq("estado", "anulada")
        .order("vencimiento", desc=True)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


def obtener_servicio_por_slug(slug: str) -> dict | None:
    """
    Resuelve un servicio por su slug. Es la vía para expensas, cuyo mail no trae
    ningún número de cuenta: ahí el remitente es el identificador.
    """
    client = get_client()
    res = (
        client.table("servicios")
        .select("*")
        .eq("slug", slug)
        .eq("activo", True)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


def listar_identificadores_servicios() -> list[dict]:
    """
    Todos los identificadores registrados, con su servicio.
    Se traen enteros (son pocos) para poder buscarlos como substring dentro del
    texto de un PDF, donde el número puede venir espaciado o embebido en una
    línea de código de barras.
    """
    client = get_client()
    res = (
        client.table("servicios_identificadores")
        .select("tipo, valor, servicios(*)")
        .execute()
    )
    return [
        {"tipo": f["tipo"], "valor": f["valor"], "servicio": f["servicios"]}
        for f in res.data
        if f.get("servicios") and f["servicios"].get("activo")
    ]


def obtener_recurrente_por_id(recurrente_id: str) -> dict | None:
    client = get_client()
    res = client.table("gastos_recurrentes").select("*").eq("id", recurrente_id).limit(1).execute()
    return res.data[0] if res.data else None


def obtener_facturas_con_archivos(desde: str) -> list[dict]:
    """
    Facturas desde una fecha, con su servicio y los tipos de archivo adjuntos.

    Se trae todo junto para poder decidir en memoria qué falta (factura, pago o
    comprobante) sin una consulta por fila.
    """
    client = get_client()
    res = (
        client.table("facturas")
        .select("*, servicios(slug, nombre), archivos_drive(tipo)")
        .neq("estado", "anulada")
        .gte("vencimiento", desde)
        .order("vencimiento")
        .execute()
    )
    return res.data


# ──────────────────────────────────────────────
# Estado del bot (clave/valor, migración 015)
# ──────────────────────────────────────────────

def leer_estado(clave: str) -> Any | None:
    client = get_client()
    res = client.table("bot_estado").select("valor").eq("clave", clave).execute()
    return res.data[0]["valor"] if res.data else None


def guardar_estado(clave: str, valor: Any) -> None:
    from datetime import datetime, timezone
    client = get_client()
    client.table("bot_estado").upsert(
        {"clave": clave, "valor": valor,
         "updated_at": datetime.now(timezone.utc).isoformat()},
        on_conflict="clave",
    ).execute()


# ──────────────────────────────────────────────
# Resúmenes de tarjeta (conciliación)
# ──────────────────────────────────────────────

def resumenes_pendientes() -> list[dict]:
    client = get_client()
    return client.table("resumenes_tarjeta").select("*").eq("estado", "pendiente").order("created_at").execute().data


def descargar_resumen(storage_path: str) -> bytes:
    return get_client().storage.from_("resumenes").download(storage_path)


def tarjeta_por_cuenta(cuenta: str) -> dict | None:
    client = get_client()
    res = client.table("tarjetas").select("*").eq("cuenta", cuenta).limit(1).execute()
    return res.data[0] if res.data else None


def otro_resumen_con_cierre(resumen_id: str, tarjeta_id: str, cierre: str) -> bool:
    """True si ya hay otro resumen procesado de la misma tarjeta y cierre."""
    client = get_client()
    res = (
        client.table("resumenes_tarjeta").select("id")
        .eq("tarjeta_id", tarjeta_id).eq("cierre", cierre).neq("id", resumen_id)
        .limit(1).execute()
    )
    return bool(res.data)


def reemplazar_movimientos_resumen(resumen_id: str, filas: list[dict]) -> None:
    """Borra y vuelve a insertar: reprocesar un resumen que quedó a medias no duplica."""
    client = get_client()
    client.table("resumen_movimientos").delete().eq("resumen_id", resumen_id).execute()
    if filas:
        client.table("resumen_movimientos").insert(filas).execute()


def actualizar_resumen(resumen_id: str, campos: dict) -> None:
    get_client().table("resumenes_tarjeta").update(campos).eq("id", resumen_id).execute()


def movimientos_a_cargar() -> list[dict]:
    """Movimientos que el usuario eligió cargar desde la web, con su resumen y tarjeta."""
    client = get_client()
    return (
        client.table("resumen_movimientos")
        .select("*, resumenes_tarjeta(id, cierre, tarjeta_id, tarjetas(*))")
        .eq("estado", "a_cargar")
        .order("orden")
        .execute()
        .data
    )


def gasto_por_email(message_id: str) -> dict | None:
    client = get_client()
    res = client.table("gastos").select("id").eq("email_message_id", message_id).limit(1).execute()
    return res.data[0] if res.data else None


def actualizar_movimiento_resumen(movimiento_id: str, campos: dict) -> None:
    get_client().table("resumen_movimientos").update(campos).eq("id", movimiento_id).execute()


def movimiento_consumo_por_cupon(resumen_id: str, cupon: str | None) -> dict | None:
    """El consumo (monto positivo) de un resumen con ese cupón."""
    if not cupon:
        return None
    client = get_client()
    res = (
        client.table("resumen_movimientos").select("id, estado, gasto_id")
        .eq("resumen_id", resumen_id).eq("cupon", cupon).eq("seccion", "consumo").gt("monto", 0)
        .limit(1).execute()
    )
    return res.data[0] if res.data else None


def actualizar_gasto(gasto_id: str, campos: dict) -> None:
    get_client().table("gastos").update(campos).eq("id", gasto_id).execute()


# ──────────────────────────────────────────────
# Transferencias (migración 021)
# ──────────────────────────────────────────────

def emails_de_transferencias(message_ids: list[str]) -> set[str]:
    """De esos mails, cuáles ya tienen su transferencia guardada."""
    vistos: set[str] = set()
    for i in range(0, len(message_ids), 100):  # el filtro viaja en la URL
        res = (
            get_client().table("transferencias").select("email_message_id")
            .in_("email_message_id", message_ids[i:i + 100]).execute()
        )
        vistos |= {r["email_message_id"] for r in res.data}
    return vistos


def insertar_transferencia(fila: dict) -> dict:
    return get_client().table("transferencias").insert(fila).execute().data[0]


def obtener_transferencia(transferencia_id: str) -> dict | None:
    res = get_client().table("transferencias").select("*").eq("id", transferencia_id).execute()
    return res.data[0] if res.data else None


def actualizar_transferencia(transferencia_id: str, campos: dict) -> None:
    get_client().table("transferencias").update(campos).eq("id", transferencia_id).execute()


def transferencias_sin_preguntar() -> list[dict]:
    return (
        get_client().table("transferencias").select("*")
        .eq("estado", "pendiente").is_("preguntada_at", "null")
        .order("fecha").execute().data
    )


def gastos_con_transferencia(gasto_ids: list[str]) -> set[str]:
    """De esos gastos, cuáles ya son de otra transferencia."""
    if not gasto_ids:
        return set()
    res = (
        get_client().table("transferencias").select("gasto_id")
        .in_("gasto_id", gasto_ids).execute()
    )
    return {r["gasto_id"] for r in res.data}


def ultimo_gasto_a_cuil(cuil: str) -> dict | None:
    """El último gasto que salió de una transferencia a ese CUIL."""
    res = (
        get_client().table("transferencias").select("gasto_id")
        .eq("cuil", cuil).not_.is_("gasto_id", "null")
        .order("fecha", desc=True).limit(1).execute()
    )
    return obtener_gasto_por_id(res.data[0]["gasto_id"]) if res.data else None


def obtener_regla_transferencia(cuil: str) -> dict | None:
    res = get_client().table("reglas_transferencia").select("*").eq("cuil", cuil).execute()
    return res.data[0] if res.data else None


def guardar_regla_transferencia(regla: dict) -> None:
    get_client().table("reglas_transferencia").upsert(regla, on_conflict="cuil").execute()


# ──────────────────────────────────────────────
# Planes en UVA (migración 021)
# ──────────────────────────────────────────────

def planes_en_uva() -> list[dict]:
    """Planes activos con su cantidad de UVA: [{plan_id, cuota_uva, planes_cuota: {...}}]."""
    res = get_client().table("planes_uva").select("*, planes_cuota(*)").execute()
    return [r for r in res.data if (r.get("planes_cuota") or {}).get("activo")]


def actualizar_cuota_uva(plan_id: str, cuota_uva: float) -> None:
    from datetime import datetime, timezone
    get_client().table("planes_uva").update(
        {"cuota_uva": cuota_uva, "updated_at": datetime.now(timezone.utc).isoformat()}
    ).eq("plan_id", plan_id).execute()


def planes_cuota_vencidos(hoy: str) -> list[dict]:
    return (
        get_client().table("planes_cuota").select("*")
        .eq("activo", True).lte("proximo_vencimiento", hoy)
        .order("proximo_vencimiento").execute().data
    )


def actualizar_plan_cuota(plan_id: str, campos: dict) -> None:
    get_client().table("planes_cuota").update(campos).eq("id", plan_id).execute()


def gastos_de_plan(descripcion: str, desde: str, hasta: str) -> list[dict]:
    """Cuotas registradas de un plan en [desde, hasta], la más nueva primero."""
    return (
        get_client().table("gastos").select("id, fecha, monto_original")
        .eq("descripcion", descripcion).is_("deleted_at", "null")
        .gte("fecha", desde).lte("fecha", hasta)
        .order("fecha", desc=True).execute().data
    )


def resumen_subido(cuenta: str, vencimiento: str) -> bool:
    """True si ya se subió el resumen de esa cuenta con ese vencimiento."""
    res = (
        get_client().table("resumenes_tarjeta").select("id, tarjetas!inner(cuenta)")
        .eq("tarjetas.cuenta", cuenta).eq("vencimiento", vencimiento)
        .limit(1).execute()
    )
    return bool(res.data)


def cuentas_de_tarjetas() -> list[dict]:
    """Tarjetas con número de cuenta, que es lo que identifica a un resumen."""
    return get_client().table("tarjetas").select("nombre, cuenta").not_.is_("cuenta", "null").execute().data


# ──────────────────────────────────────────────
# Inversiones (migración 022)
# ──────────────────────────────────────────────

def emails_de_operaciones(message_ids: list[str]) -> set[str]:
    """De esos mails, cuáles ya tienen sus boletos guardados."""
    vistos: set[str] = set()
    for i in range(0, len(message_ids), 100):
        res = (
            get_client().table("operaciones_inversion").select("email_message_id")
            .in_("email_message_id", message_ids[i:i + 100]).execute()
        )
        vistos |= {r["email_message_id"] for r in res.data}
    return vistos


def insertar_operaciones(filas: list[dict]) -> None:
    """Todos los boletos de un mail en un solo pedido: entran todos o ninguno."""
    get_client().table("operaciones_inversion").insert(filas).execute()


def operaciones_del_dia(fecha: str) -> list[dict]:
    return get_client().table("operaciones_inversion").select("*").eq("fecha", fecha).execute().data


def operaciones_inversion() -> list[dict]:
    """Todas, de la más vieja a la más nueva. De a páginas: Supabase corta en 1000."""
    filas: list[dict] = []
    while True:
        res = (
            get_client().table("operaciones_inversion").select("*")
            .order("fecha").order("boleto")
            .range(len(filas), len(filas) + 999).execute()
        )
        filas += res.data
        if len(res.data) < 1000:
            return filas


def ultimos_precios(tickers: list[str]) -> dict[str, dict]:
    """El último precio guardado de cada ticker: {ticker: {precio, precio_al}}."""
    precios = {}
    for ticker in tickers:
        res = (
            get_client().table("tenencias_diarias").select("precio, precio_al")
            .eq("ticker", ticker).not_.is_("precio", "null")
            .order("fecha", desc=True).limit(1).execute()
        )
        if res.data:
            precios[ticker] = res.data[0]
    return precios


def guardar_tenencias(fecha: str, filas: list[dict]) -> None:
    """Reemplaza la foto de ese día. Lo que ya no está en cartera se borra."""
    tabla = get_client().table("tenencias_diarias")
    if filas:
        tabla.upsert(filas, on_conflict="fecha,ticker").execute()
    vigentes = {f["ticker"] for f in filas}
    guardadas = get_client().table("tenencias_diarias").select("ticker").eq("fecha", fecha).execute()
    for sobrante in {r["ticker"] for r in guardadas.data} - vigentes:
        (get_client().table("tenencias_diarias").delete()
         .eq("fecha", fecha).eq("ticker", sobrante).execute())


def emails_de_retiros(message_ids: list[str]) -> set[str]:
    """De esos mails, cuáles ya tienen su retiro guardado."""
    vistos: set[str] = set()
    for i in range(0, len(message_ids), 100):
        res = (
            get_client().table("retiros_inversion").select("email_message_id")
            .in_("email_message_id", message_ids[i:i + 100]).execute()
        )
        vistos |= {r["email_message_id"] for r in res.data}
    return vistos


def insertar_retiro(fila: dict) -> None:
    get_client().table("retiros_inversion").insert(fila).execute()
