"""
Copia de seguridad diaria de la base, en una carpeta privada de Google Drive.

El plan gratis de Supabase no hace backups. Cada madrugada se arma un ZIP con
todo lo necesario para rehacer la base en cualquier Postgres:

  manifiesto.json     tablas en orden de carga, columnas y cantidad de filas
  datos/<tabla>.csv   una por tabla de `public`
  archivos/<ruta>     los PDF del bucket `resumenes`
  migraciones/*.sql   el esquema

Se usa COPY en vez de pg_dump porque el servidor no lo tiene, y tendría que ser
de una versión igual o mayor a la de la base. Para recuperarla: bot/restaurar_backup.py.
"""

import asyncio
import io
import json
import logging
import os
import re
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

from bot.db import queries
from bot.tools import estado
from bot.tools.alertas import alertar_error
from bot.tools.drive_manager import DriveManager
from bot.tools.recordatorios import ZONA

logger = logging.getLogger(__name__)

__all__ = ["armar_zip", "a_borrar", "hacer_backup", "loop_backup", "toca_backup", "verificar_zip"]

CARPETA = "Copias de seguridad"
CLAVE = "backup"
HORA = 4                    # de madrugada, cuando no hay nadie usando la base
INTERVALO = 1800
DIAS_DIARIOS = 30           # después queda una por mes, sin límite
MIGRACIONES = Path(__file__).resolve().parents[2] / "supabase" / "migrations"

# Si alguna viene vacía el problema es la lectura, no los datos.
TABLAS_CON_DATOS = ("gastos", "categorias", "servicios")

_NOMBRE = re.compile(r"^finance-tracker_(\d{4}-\d{2}-\d{2})\.zip$")

_SQL_TABLAS = """
    SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum)
    FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
      AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = ''
    GROUP BY c.relname ORDER BY c.relname"""

_SQL_REFERENCIAS = """
    SELECT h.relname, p.relname
    FROM pg_constraint k
    JOIN pg_class h ON h.oid = k.conrelid JOIN pg_class p ON p.oid = k.confrelid
    WHERE k.contype = 'f' AND h.relnamespace = 'public'::regnamespace
      AND p.relnamespace = 'public'::regnamespace AND h.oid <> p.oid"""


def orden_de_carga(tablas: list[str], referencias: list[tuple[str, str]]) -> list[str]:
    """Cada tabla después de las que referencia, para poder cargarlas con las FK activas."""
    faltan = {t: {padre for hija, padre in referencias if hija == t} for t in tablas}
    orden: list[str] = []
    while faltan:
        listas = sorted(t for t, padres in faltan.items() if padres <= set(orden))
        if not listas:
            raise ValueError(f"Referencias circulares entre {sorted(faltan)}")
        orden += listas
        for t in listas:
            del faltan[t]
    return orden


def _leer_base(url: str) -> tuple[list[dict], dict[str, bytes], list[str]]:
    """Todas las tablas vistas en el mismo instante, y las rutas de los PDF."""
    import psycopg
    from psycopg import IsolationLevel, sql

    with psycopg.connect(url, connect_timeout=15, application_name="finance-bot-backup") as conn:
        conn.isolation_level = IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        with conn.cursor() as cur:
            columnas: dict[str, list[str]] = dict(cur.execute(_SQL_TABLAS).fetchall())
            referencias = cur.execute(_SQL_REFERENCIAS).fetchall()
            tablas, datos = [], {}
            for tabla in orden_de_carga(list(columnas), referencias):
                nombre = sql.Identifier("public", tabla)
                filas = cur.execute(sql.SQL("SELECT count(*) FROM {}").format(nombre)).fetchone()[0]
                consulta = sql.SQL("COPY {} ({}) TO STDOUT WITH (FORMAT csv, HEADER)").format(
                    nombre, sql.SQL(", ").join(map(sql.Identifier, columnas[tabla])))
                with cur.copy(consulta) as copia:
                    datos[tabla] = b"".join(bytes(parte) for parte in copia)
                tablas.append({"nombre": tabla, "columnas": columnas[tabla], "filas": filas})
            rutas = [r[0] for r in cur.execute(
                "SELECT name FROM storage.objects WHERE bucket_id = 'resumenes' ORDER BY name")]
    return tablas, datos, rutas


def armar_zip(
    tablas: list[dict], datos: dict[str, bytes], archivos: dict[str, bytes],
    migraciones: dict[str, bytes], ahora: datetime,
) -> bytes:
    manifiesto = {"creado": ahora.isoformat(), "tablas": tablas, "archivos": sorted(archivos)}
    salida = io.BytesIO()
    with zipfile.ZipFile(salida, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifiesto.json", json.dumps(manifiesto, ensure_ascii=False, indent=2))
        for tabla, contenido in datos.items():
            z.writestr(f"datos/{tabla}.csv", contenido)
        for ruta, contenido in archivos.items():
            z.writestr(f"archivos/{ruta}", contenido)
        for nombre, contenido in migraciones.items():
            z.writestr(f"migraciones/{nombre}", contenido)
    return salida.getvalue()


def verificar_zip(contenido: bytes) -> dict:
    """Relee el ZIP y cuenta las filas de cada CSV. Devuelve el manifiesto, o falla."""
    import csv

    csv.field_size_limit(2**31 - 1)     # por defecto una celda de más de 128 KB es error
    with zipfile.ZipFile(io.BytesIO(contenido)) as z:
        if (roto := z.testzip()) is not None:
            raise ValueError(f"El ZIP quedó dañado en {roto}")
        manifiesto = json.loads(z.read("manifiesto.json"))
        filas = {}
        for tabla in manifiesto["tablas"]:
            texto = io.StringIO(z.read(f"datos/{tabla['nombre']}.csv").decode("utf-8"), newline="")
            filas[tabla["nombre"]] = sum(1 for _ in csv.reader(texto)) - 1
            if filas[tabla["nombre"]] != tabla["filas"]:
                raise ValueError(f"{tabla['nombre']}: la base tiene {tabla['filas']} filas "
                                 f"y la copia {filas[tabla['nombre']]}")
        nombres = z.namelist()
    if vacias := [t for t in TABLAS_CON_DATOS if not filas.get(t)]:
        raise ValueError(f"Tablas sin datos en la copia: {', '.join(vacias)}")
    if not any(n.startswith("migraciones/") for n in nombres):
        raise ValueError("La copia no incluye las migraciones")
    return manifiesto


def a_borrar(nombres: list[str], hoy: date) -> list[str]:
    """Las que sobran: queda todo lo de los últimos 30 días y la primera de cada mes."""
    fechas = {n: date.fromisoformat(m[1]) for n in nombres if (m := _NOMBRE.match(n))}
    primeras: dict[tuple[int, int], date] = {}
    for f in sorted(fechas.values()):
        primeras.setdefault((f.year, f.month), f)
    return sorted(n for n, f in fechas.items()
                  if (hoy - f).days > DIAS_DIARIOS and f != primeras[(f.year, f.month)])


def _limpiar_viejas(drive: DriveManager, carpeta: str, hoy: date) -> None:
    archivos = drive.listar_archivos(carpeta)
    sobran = set(a_borrar([a["name"] for a in archivos], hoy))
    for a in archivos:
        if a["name"] in sobran:
            drive.mandar_a_papelera(a["id"])


def hacer_backup(ahora: datetime) -> dict:
    """Arma, verifica y sube la copia de hoy. Devuelve lo que se guarda en `bot_estado`."""
    url = os.environ.get("SUPABASE_DB_URL", "").strip()
    if not url:
        raise RuntimeError("Falta SUPABASE_DB_URL")

    tablas, datos, rutas = _leer_base(url)
    archivos = {ruta: queries.descargar_resumen(ruta) for ruta in rutas}
    migraciones = {p.name: p.read_bytes() for p in sorted(MIGRACIONES.glob("*.sql"))}
    contenido = armar_zip(tablas, datos, archivos, migraciones, ahora)
    verificar_zip(contenido)

    # Cliente propio: el compartido lo pueden estar usando los pollers desde otro hilo.
    drive = DriveManager()
    carpeta = drive.carpeta_privada(CARPETA)
    nombre = f"finance-tracker_{ahora.date().isoformat()}.zip"
    subido = drive.upload_file(contenido, nombre, carpeta, "application/zip")
    try:
        _limpiar_viejas(drive, carpeta, ahora.date())
    except Exception:
        # La copia de hoy ya está a salvo; las viejas se limpian mañana.
        logger.exception("No pude limpiar las copias viejas")

    resultado = {
        "fecha": ahora.date().isoformat(), "archivo": nombre, "drive_id": subido["file_id"],
        "bytes": len(contenido), "filas": sum(t["filas"] for t in tablas), "tablas": len(tablas),
    }
    logger.info("Copia de seguridad hecha: %s", resultado)
    return resultado


def toca_backup(ahora: datetime, guardado: dict | None) -> bool:
    return ahora.hour >= HORA and (guardado or {}).get("fecha") != ahora.date().isoformat()


async def loop_backup(bot: Any, chat_id: int) -> None:
    """Una por día. Si falla avisa y reintenta cada media hora."""
    while True:
        ahora = datetime.now(ZONA)
        try:
            # Leer sin tragarse el error: "no respondió" no es "todavía no se hizo".
            if toca_backup(ahora, await asyncio.to_thread(queries.leer_estado, CLAVE)):
                resultado = await asyncio.to_thread(hacer_backup, ahora)
                await asyncio.to_thread(estado.guardar, CLAVE, resultado)
        except Exception as exc:
            await alertar_error(bot, chat_id, titulo="No pude hacer la copia de seguridad de la base",
                                contexto={"Reintento": "en media hora"}, exc=exc, clave="backup")
        await asyncio.sleep(INTERVALO)
