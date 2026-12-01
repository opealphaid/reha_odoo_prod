# -*- coding: utf-8 -*-
"""Conversión de fechas del SIAT, sin dependencias de Odoo (se puede probar
aislado con `python siat_fechas.py`).

Regla: en la BD las vigencias de CUFD/CUIS se guardan como UTC naive (el
formato de los fields.Datetime de Odoo). Nada aquí depende de la zona
horaria del sistema operativo.
"""
import logging
from datetime import datetime, timezone

import pytz
from dateutil import parser

_logger = logging.getLogger(__name__)

BOLIVIA_TZ = pytz.timezone('America/La_Paz')


def ahora_utc():
    """Ahora en UTC naive (mismo formato que los Datetime de Odoo).

    No usa fields.Datetime.now(): ese es datetime.now() del sistema y solo es
    UTC si el proceso corre con TZ=UTC (Odoo lo fuerza en Linux, no en
    Windows)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def vigencia_siat_a_utc(fecha_str):
    """Convierte la fechaVigencia del SIAT a datetime UTC naive.

    Ej.: "2026-11-30T11:23:49.933-04:00" -> datetime(2026, 11, 30, 15, 23, 49)
    Los milisegundos se descartan (fields.Datetime guarda segundos).
    Sin zona horaria se asume America/La_Paz y se registra un warning.

    :raises ValueError: si viene vacía o no se puede interpretar.
    """
    if not fecha_str or not str(fecha_str).strip():
        raise ValueError("fechaVigencia vacía en la respuesta del SIAT")
    try:
        dt = parser.isoparse(str(fecha_str).strip())
    except (ValueError, OverflowError):
        try:
            dt = parser.parse(str(fecha_str).strip())
        except (ValueError, OverflowError) as e:
            raise ValueError("fechaVigencia no reconocida: %r (%s)" % (fecha_str, e))
    if dt.tzinfo is None:
        _logger.warning(
            "fechaVigencia del SIAT sin zona horaria (%r): se asume America/La_Paz (-04:00)",
            fecha_str)
        dt = BOLIVIA_TZ.localize(dt)
    return dt.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)


def utc_a_bolivia(dt_utc_naive):
    """datetime UTC naive (como lo devuelve Odoo) -> datetime aware en La Paz."""
    if not dt_utc_naive:
        return None
    return pytz.utc.localize(dt_utc_naive).astimezone(BOLIVIA_TZ)


def formato_bolivia(dt_utc_naive):
    """Texto 'dd/mm/aaaa HH:MM:SS' en hora de Bolivia, para logs y mensajes."""
    dt = utc_a_bolivia(dt_utc_naive)
    return dt.strftime('%d/%m/%Y %H:%M:%S') if dt else '-'


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(message)s')
    for valor in ("2026-11-30T11:23:49.933-04:00", "2026-11-30T11:23:49-04:00",
                  "2026-11-30T11:23:49Z", "2026-11-30T11:23:49"):
        utc = vigencia_siat_a_utc(valor)
        print("%-32s -> UTC naive %s | Bolivia %s" % (valor, utc, formato_bolivia(utc)))
    for malo in ("", None, "no-es-fecha"):
        try:
            vigencia_siat_a_utc(malo)
        except ValueError as e:
            print("%-32r -> ValueError: %s" % (malo, e))
