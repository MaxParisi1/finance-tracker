"""Copia de seguridad diaria: qué se guarda, qué se rechaza y qué se limpia."""

import asyncio
import io
import json
import zipfile
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.tools import backup
from bot.tools.alertas import resetear_dedup
from bot.tools.recordatorios import ZONA

AHORA = datetime(2026, 12, 31, 4, 10, tzinfo=ZONA)
TABLAS = [
    {"nombre": "categorias", "columnas": ["id"], "filas": 1},
    {"nombre": "servicios", "columnas": ["id"], "filas": 1},
    {"nombre": "gastos", "columnas": ["id", "notas"], "filas": 2},
]
DATOS = {
    "categorias": b"id\n1\n",
    "servicios": b"id\n1\n",
    # Una nota con salto de línea y comillas ocupa dos renglones pero es una fila.
    "gastos": 'id,notas\n1,"dijo ""hola""\ny se fue"\n2,\n'.encode(),
}
MIGRACIONES = {"001_x.sql": b"CREATE TABLE x();"}


def armar(tablas=TABLAS, datos=DATOS, migraciones=MIGRACIONES):
    return backup.armar_zip(tablas, datos, {"a/r.pdf": b"%PDF"}, migraciones, AHORA)


@pytest.mark.unit
def test_el_zip_trae_datos_pdfs_y_migraciones():
    z = zipfile.ZipFile(io.BytesIO(armar()))
    assert set(z.namelist()) == {
        "manifiesto.json", "datos/categorias.csv", "datos/servicios.csv", "datos/gastos.csv",
        "archivos/a/r.pdf", "migraciones/001_x.sql"}
    assert z.read("datos/gastos.csv") == DATOS["gastos"]
    assert json.loads(z.read("manifiesto.json"))["tablas"] == TABLAS


@pytest.mark.unit
def test_verificar_cuenta_filas_y_no_renglones():
    assert backup.verificar_zip(armar())["archivos"] == ["a/r.pdf"]


@pytest.mark.unit
@pytest.mark.parametrize("cambio, mensaje", [
    ({"datos": {**DATOS, "gastos": b"id,notas\n1,\n"}}, "gastos: la base tiene 2"),
    ({"tablas": [*TABLAS[:2], {**TABLAS[2], "filas": 0}],
      "datos": {**DATOS, "gastos": b"id,notas\n"}}, "sin datos en la copia: gastos"),
    ({"tablas": TABLAS[:2], "datos": {k: DATOS[k] for k in ("categorias", "servicios")}}, "gastos"),
    ({"migraciones": {}}, "migraciones"),
])
def test_una_copia_incompleta_se_rechaza(cambio, mensaje):
    with pytest.raises(ValueError, match=mensaje):
        backup.verificar_zip(armar(**cambio))


@pytest.mark.unit
def test_las_tablas_van_despues_de_las_que_referencian():
    orden = backup.orden_de_carga(
        ["archivos", "facturas", "gastos", "servicios"],
        [("archivos", "gastos"), ("archivos", "facturas"), ("facturas", "gastos"),
         ("facturas", "servicios")])
    assert orden == ["gastos", "servicios", "facturas", "archivos"]


@pytest.mark.unit
def test_referencias_circulares_fallan_en_vez_de_colgarse():
    with pytest.raises(ValueError, match="circulares"):
        backup.orden_de_carga(["a", "b"], [("a", "b"), ("b", "a")])


@pytest.mark.unit
def test_quedan_30_dias_y_la_primera_de_cada_mes():
    nombres = [f"finance-tracker_{d}.zip" for d in
               ("2026-10-05", "2026-10-06", "2026-11-01", "2026-11-30", "2026-12-01", "2026-12-31")]
    assert backup.a_borrar(nombres, date(2026, 12, 31)) == [
        "finance-tracker_2026-10-06.zip", "finance-tracker_2026-11-30.zip"]


@pytest.mark.unit
def test_no_toca_archivos_que_no_son_copias():
    assert backup.a_borrar(["notas.zip", "finance-tracker_2020-01-02 (1).zip"], date(2026, 12, 31)) == []


@pytest.mark.unit
@pytest.mark.parametrize("hora, guardado, toca", [
    (3, None, False), (4, None, True), (23, {"fecha": "2026-12-30"}, True),
    (5, {"fecha": "2026-12-31"}, False),
])
def test_una_por_dia_desde_las_cuatro(hora, guardado, toca):
    assert backup.toca_backup(AHORA.replace(hour=hora), guardado) is toca


@pytest.mark.unit
@pytest.mark.parametrize("roles, privada", [(["owner"], True), (["reader", "owner"], False), ([], False)])
def test_no_se_sube_a_una_carpeta_compartida(roles, privada):
    """Bug real: la raíz de comprobantes es pública por enlace y la primera copia heredó el permiso."""
    from bot.tools.drive_manager import DriveManager

    drive = DriveManager.__new__(DriveManager)
    drive._folder_cache = {"root/Copias": "c1"}
    drive._service = MagicMock()
    drive._service.files().get().execute.return_value = {"permissions": [{"role": r} for r in roles]}
    if privada:
        assert drive.carpeta_privada("Copias") == "c1"
    else:
        with pytest.raises(RuntimeError, match="compartida"):
            drive.carpeta_privada("Copias")


class _Drive:
    def __init__(self, falla_limpieza=False):
        self.subidos, self.papelera, self._falla = [], [], falla_limpieza

    def carpeta_privada(self, nombre):
        return "carpeta"

    def upload_file(self, contenido, nombre, carpeta, mime):
        self.subidos.append((nombre, contenido))
        return {"file_id": "nuevo"}

    def listar_archivos(self, carpeta):
        if self._falla:
            raise OSError("sin red")
        return [{"id": "v", "name": "finance-tracker_2026-10-06.zip"},
                {"id": "p", "name": "finance-tracker_2026-10-05.zip"}]

    def mandar_a_papelera(self, file_id):
        self.papelera.append(file_id)


def correr(drive, datos=DATOS):
    with patch.dict("os.environ", {"SUPABASE_DB_URL": "postgresql://x"}), \
         patch.object(backup, "_leer_base", return_value=(TABLAS, datos, ["a/r.pdf"])), \
         patch.object(backup.queries, "descargar_resumen", return_value=b"%PDF"), \
         patch.object(backup, "DriveManager", return_value=drive):
        return backup.hacer_backup(AHORA)


@pytest.mark.unit
def test_sube_la_copia_verificada_y_limpia_las_viejas():
    drive = _Drive()
    r = correr(drive)
    assert (r["fecha"], r["filas"], r["drive_id"]) == ("2026-12-31", 4, "nuevo")
    nombre, contenido = drive.subidos[0]
    assert nombre == "finance-tracker_2026-12-31.zip"
    assert backup.verificar_zip(contenido)["tablas"] == TABLAS
    assert drive.papelera == ["v"]


@pytest.mark.unit
def test_una_copia_mala_no_se_sube_ni_borra_las_anteriores():
    drive = _Drive()
    with pytest.raises(ValueError):
        correr(drive, datos={**DATOS, "gastos": b"id,notas\n"})
    assert drive.subidos == [] and drive.papelera == []


@pytest.mark.unit
def test_si_falla_la_limpieza_la_copia_vale_igual():
    assert correr(_Drive(falla_limpieza=True))["drive_id"] == "nuevo"


def _una_vuelta(leer, hacer):
    """Corre el loop hasta su primer sleep."""
    resetear_dedup()
    bot = MagicMock(send_message=AsyncMock())
    with patch.object(backup.queries, "leer_estado", side_effect=leer), \
         patch.object(backup, "hacer_backup", side_effect=hacer) as hecho, \
         patch.object(backup.estado, "guardar") as guardar, \
         patch.object(backup, "toca_backup", side_effect=lambda ahora, g: g is None), \
         patch.object(backup.asyncio, "sleep", side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(backup.loop_backup(bot, 1))
    return bot, hecho, guardar


@pytest.mark.unit
def test_el_loop_guarda_la_marca_solo_si_salio_bien():
    bot, _, guardar = _una_vuelta(lambda c: None, lambda a: {"fecha": "2026-12-31"})
    guardar.assert_called_once_with("backup", {"fecha": "2026-12-31"})
    bot.send_message.assert_not_called()


@pytest.mark.unit
def test_si_falla_avisa_y_no_marca_el_dia():
    def romper(_):
        raise RuntimeError("Drive no responde")

    bot, _, guardar = _una_vuelta(lambda c: None, romper)
    guardar.assert_not_called()
    assert "copia de seguridad" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.unit
def test_si_no_puede_leer_la_marca_no_hace_otra_copia_a_ciegas():
    def caida(_):
        raise OSError("base caída")

    bot, hecho, _ = _una_vuelta(caida, lambda a: {})
    hecho.assert_not_called()
    bot.send_message.assert_called_once()
