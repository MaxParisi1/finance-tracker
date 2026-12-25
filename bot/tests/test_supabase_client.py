"""Conexión con Supabase compartida entre los pollers."""

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from bot.db import supabase_client


@pytest.fixture(autouse=True)
def _entorno(monkeypatch):
    monkeypatch.setattr(supabase_client, "_client", None)
    monkeypatch.setenv("SUPABASE_URL", "https://ejemplo.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "clave-de-prueba")


@pytest.mark.unit
def test_no_usa_http2():
    """
    Bug real: varias veces por semana los pollers fallaban a la vez con "Server
    disconnected". Compartían una única conexión HTTP/2 entre hilos.
    """
    with patch("bot.db.supabase_client.httpx.Client") as cliente_http, \
            patch("bot.db.supabase_client.create_client") as crear:
        supabase_client.get_client()
    assert cliente_http.call_args.kwargs["http2"] is False
    assert crear.call_args.kwargs["options"].httpx_client is cliente_http.return_value


@pytest.mark.unit
def test_la_base_y_los_archivos_usan_ese_cliente():
    """Si la biblioteca dejara de respetar la opción, volvería a HTTP/2 sin avisar."""
    cliente = supabase_client.get_client()
    propio = cliente.options.httpx_client
    assert cliente.postgrest.session is propio
    assert cliente.storage.session is propio


@pytest.mark.unit
def test_varios_hilos_al_arrancar_crean_un_solo_cliente():
    def crear(*args, **kwargs):
        time.sleep(0.02)
        return object()

    with patch("bot.db.supabase_client.create_client", side_effect=crear) as creador:
        with ThreadPoolExecutor(8) as ex:
            clientes = list(ex.map(lambda _: supabase_client.get_client(), range(8)))
    assert creador.call_count == 1
    assert len(set(map(id, clientes))) == 1
