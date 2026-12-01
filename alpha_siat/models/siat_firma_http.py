# -*- coding: utf-8 -*-
"""Conexión HTTP reutilizada hacia el microservicio de FIRMA digital.

Una requests.Session por hilo (threading.local): los workers de Odoo
atienden peticiones en hilos distintos y requests.Session no es segura para
compartirla entre hilos. Reutilizarla evita abrir una conexión TCP/TLS nueva
en cada factura.

Si la conexión reutilizada estaba cerrada por el otro extremo (ConnectionError
antes de recibir respuesta), se reintenta UNA vez con una sesión nueva: firmar
no tiene efectos secundarios.

SOLO para la firma. El envío al SIAT NO usa esto ni reintenta (riesgo de
doble envío de la misma factura).
"""
import logging
import threading

import requests

_logger = logging.getLogger(__name__)

_local = threading.local()


def _sesion(nueva=False):
    sesion = getattr(_local, 'sesion', None)
    if nueva or sesion is None:
        if sesion is not None:
            try:
                sesion.close()
            except Exception:
                pass
        sesion = requests.Session()
        _local.sesion = sesion
    return sesion


def post_firma(url, data, headers, timeout):
    """POST al microservicio de firma con la sesión del hilo. Mismas
    excepciones que requests.post (el llamador las traduce)."""
    try:
        return _sesion().post(url, data=data, headers=headers, timeout=timeout)
    except requests.exceptions.Timeout:
        # ConnectTimeout hereda de ConnectionError: no reintentar un timeout
        raise
    except requests.exceptions.ConnectionError as e:
        _logger.info("[FIRMA] Conexión reutilizada cerrada (%s); reintento con conexión nueva", e)
        return _sesion(nueva=True).post(url, data=data, headers=headers, timeout=timeout)
