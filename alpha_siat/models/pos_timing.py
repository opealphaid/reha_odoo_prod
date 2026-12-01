# -*- coding: utf-8 -*-
"""Medición [POS-TIMING] del cobro en el POS.

Acumula milisegundos por paso y por orden mientras corre
pos.order.sync_from_ui, y al final escribe UNA línea INFO por orden:

    [POS-TIMING] <orden> total=<ms> verif=<ms> factura=<ms> xml=<ms> cuf=<ms>
    xsd=<ms> firma=<ms> siat=<ms> reservas=<ms> modalidad=<e|c>

Los datos viven en env.cr.cache (dict propio del cursor de Odoo 18,
odoo/sql_db.py), así que no se mezclan entre peticiones ni hilos. Fuera de
sync_from_ui (p. ej. un pago desde el backend) medir() no hace nada.

No es un modelo: lo importan alpha_siat y rehalife_o18
(from odoo.addons.alpha_siat.models.pos_timing import medir).
"""
import logging
from contextlib import contextmanager
from time import perf_counter

_logger = logging.getLogger(__name__)

_CLAVE = 'alpha_siat.pos_timing'
_ACTUAL = '_actual'

# Orden de los pasos en la línea de log
PASOS = ('verif', 'factura', 'xml', 'cuf', 'xsd', 'firma', 'siat', 'reservas')


def _store(env):
    return env.cr.cache.get(_CLAVE)


def _orden_id(store, order):
    if order is not None and len(order) == 1 and order.id:
        return order.id
    return store.get(_ACTUAL)


def _datos(store, oid, order=None):
    datos = store.setdefault(oid, {'pasos': {}, 'nombre': None, 'modalidad': None})
    if order is not None and len(order) == 1 and not datos['nombre']:
        datos['nombre'] = order.name or order.pos_reference or str(order.id)
    return datos


@contextmanager
def medir(env, paso, order=None):
    """Suma el tiempo del bloque al paso de la orden (o de la orden actual,
    ver orden_actual()). Varias llamadas al mismo paso se acumulan."""
    store = _store(env)
    oid = _orden_id(store, order) if store is not None else None
    if not oid:
        yield
        return
    inicio = perf_counter()
    try:
        yield
    finally:
        pasos = _datos(store, oid, order)['pasos']
        pasos[paso] = pasos.get(paso, 0.0) + (perf_counter() - inicio) * 1000.0


def sumar(env, paso, segundos, order=None):
    """Igual que medir(), con una duración ya calculada (perf_counter)."""
    store = _store(env)
    oid = _orden_id(store, order) if store is not None else None
    if oid:
        pasos = _datos(store, oid, order)['pasos']
        pasos[paso] = pasos.get(paso, 0.0) + segundos * 1000.0


@contextmanager
def orden_actual(env, order):
    """Dentro del bloque, medir() sin orden atribuye el tiempo a `order`
    (para código que no recibe la orden, p. ej. alpha.siat.client)."""
    store = _store(env)
    if store is None or len(order) != 1:
        yield
        return
    previa = store.get(_ACTUAL)
    store[_ACTUAL] = order.id
    _datos(store, order.id, order)
    try:
        yield
    finally:
        store[_ACTUAL] = previa


def marcar_modalidad(env, order, electronica):
    store = _store(env)
    oid = _orden_id(store, order) if store is not None else None
    if oid:
        _datos(store, oid, order)['modalidad'] = 'e' if electronica else 'c'


@contextmanager
def sync_from_ui(env):
    """Envuelve pos.order.sync_from_ui: arranca la medición y al salir
    escribe la línea [POS-TIMING] de cada orden con algún paso medido."""
    cache = env.cr.cache
    previo = cache.get(_CLAVE)
    store = cache[_CLAVE] = {}
    inicio = perf_counter()
    error = False
    try:
        yield
    except Exception:
        error = True
        raise
    finally:
        total = (perf_counter() - inicio) * 1000.0
        if previo is None:
            cache.pop(_CLAVE, None)
        else:
            cache[_CLAVE] = previo
        try:
            for oid, datos in store.items():
                if oid == _ACTUAL or not datos['pasos']:
                    continue
                partes = ['[POS-TIMING] %s total=%d' % (datos['nombre'] or oid, total)]
                partes += ['%s=%d' % (p, datos['pasos'][p]) for p in PASOS if p in datos['pasos']]
                if datos['modalidad']:
                    partes.append('modalidad=%s' % datos['modalidad'])
                if error:
                    partes.append('resultado=error')
                _logger.info(' '.join(partes))
        except Exception:
            _logger.debug('[POS-TIMING] no se pudo escribir la medición', exc_info=True)
