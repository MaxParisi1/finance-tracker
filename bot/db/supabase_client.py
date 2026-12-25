import os
import threading

import httpx
from supabase import Client, ClientOptions, create_client

# Un pedido normal tarda décimas; esto es para no quedar colgado si la red se corta.
TIMEOUT_SEGUNDOS = 60

_client: Client | None = None
_candado = threading.Lock()


def get_client() -> Client:
    """
    El cliente de Supabase, uno solo para todo el bot.

    Va con HTTP/1.1 a propósito. Por defecto la biblioteca usa HTTP/2, que mete
    todos los pedidos en una única conexión, y la versión sincrónica de httpx no
    la puede compartir entre hilos: los pollers corren a la vez y se cortaban
    entre ellos ("Server disconnected"). Con HTTP/1.1 cada pedido simultáneo usa
    su propia conexión.
    """
    global _client
    with _candado:
        if _client is None:
            _client = create_client(
                os.environ["SUPABASE_URL"],
                os.environ["SUPABASE_SERVICE_ROLE_KEY"],
                options=ClientOptions(httpx_client=httpx.Client(
                    http2=False, timeout=TIMEOUT_SEGUNDOS, follow_redirects=True)),
            )
        return _client
