"""
Carga una copia de seguridad en una base vacía.

    PYTHONPATH=. bot/.venv/bin/python bot/restaurar_backup.py copia.zip "postgresql://..."

Antes hay que crear el esquema en la base nueva, aplicando en orden los .sql de
`migraciones/` que vienen en el ZIP (menos los `.down.sql`). Los PDF de
`archivos/` se suben a mano al bucket `resumenes`.

Se niega a tocar una base que ya tenga gastos: es para recuperar, no para pisar.
Entra todo o nada.
"""

import logging
import sys
import zipfile
from pathlib import Path

import psycopg
from psycopg import sql

from bot.tools.backup import verificar_zip

logger = logging.getLogger(__name__)


def restaurar(contenido: bytes, url: str) -> dict[str, int]:
    """Devuelve las filas cargadas por tabla."""
    import io

    tablas = verificar_zip(contenido)["tablas"]
    cargadas: dict[str, int] = {}
    with zipfile.ZipFile(io.BytesIO(contenido)) as z, psycopg.connect(url) as conn, conn.cursor() as cur:
        if cur.execute("SELECT EXISTS (SELECT 1 FROM public.gastos)").fetchone()[0]:
            raise RuntimeError("La base de destino ya tiene gastos: no la toco")
        # Las migraciones cargan categorías y servicios de ejemplo; los de la copia los reemplazan.
        cur.execute(sql.SQL("TRUNCATE {}").format(
            sql.SQL(", ").join(sql.Identifier("public", t["nombre"]) for t in tablas)))
        for t in tablas:
            nombre = sql.Identifier("public", t["nombre"])
            consulta = sql.SQL("COPY {} ({}) FROM STDIN WITH (FORMAT csv, HEADER)").format(
                nombre, sql.SQL(", ").join(map(sql.Identifier, t["columnas"])))
            with cur.copy(consulta) as copia:
                copia.write(z.read(f"datos/{t['nombre']}.csv"))
            filas = cur.execute(sql.SQL("SELECT count(*) FROM {}").format(nombre)).fetchone()[0]
            if filas != t["filas"]:
                raise RuntimeError(f"{t['nombre']}: esperaba {t['filas']} filas y entraron {filas}")
            cargadas[t["nombre"]] = filas
    return cargadas


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    cargadas = restaurar(Path(sys.argv[1]).read_bytes(), sys.argv[2])
    for tabla, filas in cargadas.items():
        logger.info("%-28s %d", tabla, filas)
    logger.info("Listo: %d tablas, %d filas", len(cargadas), sum(cargadas.values()))


if __name__ == "__main__":
    main()
