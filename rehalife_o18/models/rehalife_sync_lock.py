# -*- coding: utf-8 -*-
"""Protección contra duplicados en la sincronización backend → Odoo (Fase 2,
2026-12). No es un modelo: funciones que usan rehalife_o18 y rehalife_seguros.

Problema: el webhook de una reserva, el lote y la importación manual pueden
llegar a la vez y crear dos veces el mismo registro (reserva, paciente,
aseguradora o ciudad). No hay índice único (descartado: nada de cambios de
esquema), así que se serializa la creación con un bloqueo transaccional por
external_id: `pg_advisory_xact_lock(hashtext('<tipo>:<id>'))`.

Ojo con el aislamiento: los cursores de Odoo son REPEATABLE READ. La foto de
datos de la transacción se toma en su PRIMERA consulta, antes de esperar el
bloqueo. Si otra transacción crea el registro y hace commit mientras esta
espera, la búsqueda de esta NO lo ve y crearía un duplicado igual. Por eso,
después del bloqueo y solo si la búsqueda no encontró nada, se mira la base
con un cursor nuevo (foto actual). Si el registro ya existe, se lanza un
`serialization_failure` (SQLSTATE 40001) real: Odoo reintenta la petición
completa (`odoo.service.model.retrying`, hasta 5 veces) con una foto nueva, y
en el reintento la búsqueda lo encuentra. El reintento es seguro porque todo
el flujo es idempotente (buscar → actualizar o crear).

Los bucles que atrapan `Exception` por elemento (lote, importación,
sincronización manual de pacientes) deben dejar pasar estos errores
(`es_error_de_concurrencia`) para que el reintento ocurra.
"""
import logging

from psycopg2 import errors as pg_errors

_logger = logging.getLogger(__name__)

_ERRORES_DE_CONCURRENCIA = (
    pg_errors.SerializationFailure,
    pg_errors.DeadlockDetected,
    pg_errors.LockNotAvailable,
)


def es_error_de_concurrencia(exc):
    """True si la excepción debe subir para que Odoo reintente la petición."""
    return isinstance(exc, _ERRORES_DE_CONCURRENCIA)


def bloquear_external_id(cr, tipo, external_id):
    """Bloqueo transaccional por (tipo, external_id). Se libera solo al
    terminar la transacción. Es reentrante dentro de la misma transacción."""
    cr.execute(
        'SELECT pg_advisory_xact_lock(hashtext(%s))',
        ('rehalife:%s:%s' % (tipo, external_id),),
    )


def exigir_reintento_si_ya_existe(env, model_name, field_name, valor):
    """Llamar DESPUÉS del bloqueo y solo si la búsqueda no encontró nada.

    Mira con un cursor nuevo (foto actual de la base) si otra transacción ya
    creó el registro. Si es así, fuerza el reintento de la petición."""
    model = env[model_name]
    tabla = model._table
    columna = model._fields[field_name].name
    with env.registry.cursor() as cr_nuevo:
        cr_nuevo.execute(
            'SELECT id FROM "%s" WHERE "%s" = %%s LIMIT 1' % (tabla, columna),
            (valor,),
        )
        fila = cr_nuevo.fetchone()
    if not fila:
        return
    _logger.info(
        '[Rehalife sync] %s %s=%s fue creado por otra transacción mientras esta '
        'esperaba el bloqueo: se reintenta la petición.', model_name, field_name, valor,
    )
    env.cr.execute(
        "DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = 'serialization_failure', "
        "MESSAGE = 'Registro creado en paralelo; se reintenta.'; END $$;",
        log_exceptions=False,
    )


def buscar_para_crear(env, model_name, field_name, valor, tipo):
    """Búsqueda segura antes de crear: sudo, incluye archivados, con bloqueo.

    Primero busca sin bloquear (lo normal: ya existe). Si no lo encuentra,
    toma el bloqueo, vuelve a buscar y comprueba con una foto nueva que nadie
    lo creó en paralelo. Devuelve el registro o un recordset vacío; si
    devuelve vacío, el llamador puede crear sin riesgo de duplicado mientras
    su transacción siga abierta."""
    model = env[model_name].sudo().with_context(active_test=False)
    dominio = [(field_name, '=', valor)]
    registro = model.search(dominio, limit=1)
    if registro:
        return registro
    bloquear_external_id(env.cr, tipo, valor)
    registro = model.search(dominio, limit=1)
    if not registro:
        exigir_reintento_si_ya_existe(env, model_name, field_name, valor)
    return registro
