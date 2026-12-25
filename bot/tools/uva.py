"""
Valor de la UVA, de la API pública del BCRA (sin credenciales).

El BCRA la publica por adelantado, más o menos hasta el 15 del mes siguiente:
por eso se puede saber la cuota de la hipoteca antes de que venza.
"""

from datetime import date

import httpx

__all__ = ["UvaNoPublicada", "valor_uva"]

_URL = "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/31"


class UvaNoPublicada(LookupError):
    """El BCRA todavía no publicó la UVA de ese día."""


def valor_uva(fecha: date, hoy: date) -> float:
    # La API rechaza un "desde" futuro, aunque sí devuelve valores futuros.
    respuesta = httpx.get(
        _URL,
        params={"desde": min(fecha, hoy).isoformat(), "hasta": fecha.isoformat(), "limit": 1000},
        timeout=20,
    )
    respuesta.raise_for_status()
    for serie in respuesta.json().get("results") or []:
        for punto in serie.get("detalle") or []:
            if punto["fecha"] == fecha.isoformat():
                return float(punto["valor"])
    raise UvaNoPublicada(f"sin UVA publicada para el {fecha:%d/%m/%Y}")
