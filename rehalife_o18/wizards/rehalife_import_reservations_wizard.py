# -*- coding: utf-8 -*-
import logging
from odoo import models, fields
from odoo.exceptions import UserError

from ..models.rehalife_sync_lock import es_error_de_concurrencia

_logger = logging.getLogger(__name__)

# Estados del backend Rehalife, en el orden del ciclo de vida.
ESTADOS = [
    ('PENDING', 'include_pending'),
    ('IN_ROOM', 'include_in_room'),
    ('IN_CONSULTATION', 'include_in_consultation'),
    ('COMPLETED', 'include_completed'),
    ('CANCELLED', 'include_cancelled'),
    ('NO_SHOW', 'include_no_show'),
]


class RehalifeImportReservationsWizard(models.TransientModel):
    """Importación manual de reservas desde el backend (Fase 2, P4-A).

    Antes solo traía COMPLETED. Ahora cualquier estado: sirve para recuperar
    las reservas que no llegaron a Odoo por el webhook (p. ej. con Odoo caído
    o el paciente todavía sin espejo). Cada reserva pasa por el mismo camino
    que el webhook (import_from_nextjs → sync_from_nextjs)."""
    _name = 'rehalife.import.reservations.wizard'
    _description = 'Importar Reservas desde el backend Rehalife'

    date_from = fields.Date(string='Fecha Desde', required=True)
    date_to = fields.Date(string='Fecha Hasta', required=True)
    include_pending = fields.Boolean(string='Pendiente (PENDING)', default=True)
    include_in_room = fields.Boolean(string='En Sala (IN_ROOM)', default=True)
    include_in_consultation = fields.Boolean(string='En Consulta (IN_CONSULTATION)', default=True)
    include_completed = fields.Boolean(string='Completada (COMPLETED)', default=True)
    include_cancelled = fields.Boolean(string='Cancelada (CANCELLED)', default=True)
    include_no_show = fields.Boolean(string='No asistió (NO_SHOW)', default=True)
    result_message = fields.Text(string='Resultado', readonly=True)
    state = fields.Selection(
        [('draft', 'Configurar'), ('done', 'Completado')],
        default='draft',
    )

    def _estados_elegidos(self):
        return [estado for estado, campo in ESTADOS if self[campo]]

    def _traer_reservas(self, estados):
        """GET /reservations admite un solo `status`: con uno elegido se filtra
        en el backend; con varios se trae el rango completo y se filtra aquí."""
        api_service = self.env['rehalife.api']
        date_from, date_to = self.date_from.isoformat(), self.date_to.isoformat()
        if len(estados) == 1:
            return api_service.get_reservations(date_from, date_to, status=estados[0])
        data = api_service.get_reservations(date_from, date_to)
        if len(estados) == len(ESTADOS):
            return data
        return [r for r in data if r.get('status') in estados]

    def action_import(self):
        self.ensure_one()
        if self.date_from > self.date_to:
            raise UserError('La fecha de inicio no puede ser posterior a la fecha de fin.')
        estados = self._estados_elegidos()
        if not estados:
            raise UserError('Elige al menos un estado.')

        reservations_data = self._traer_reservas(estados)

        Reservation = self.env['rehalife.reservation']
        created_ids = []
        updated_ids = []
        updated_to_paid_ids = []
        skipped_ids = []
        error_lines = []

        for raw in reservations_data:
            ext_id = raw.get('id', '?')
            try:
                with self.env.cr.savepoint():
                    result = Reservation.import_from_nextjs(raw)
                action = result.get('action')
                if action == 'created':
                    created_ids.append(ext_id)
                elif action == 'updated':
                    updated_ids.append(ext_id)
                elif action == 'updated_to_paid':
                    updated_to_paid_ids.append(ext_id)
                else:
                    skipped_ids.append(ext_id)
            except Exception as e:
                if es_error_de_concurrencia(e):
                    # Otra transacción creó algo en paralelo: se reintenta la
                    # importación completa (es idempotente).
                    raise
                error_lines.append('  - %s: %s' % (ext_id, str(e)))
                _logger.error('[ImportReservations] Error en reserva %s: %s', ext_id, str(e))

        lines = [
            'Estados: %s' % ', '.join(estados),
            'Reservas recibidas del backend: %d' % len(reservations_data),
            'Creadas en Odoo: %d' % len(created_ids),
            'Actualizadas: %d' % len(updated_ids),
            'Actualizadas a pagada: %d' % len(updated_to_paid_ids),
            'Omitidas (pagadas/facturadas en Odoo o en estado final): %d' % len(skipped_ids),
            'Errores: %d' % len(error_lines),
        ]
        if error_lines:
            lines.append('')
            lines.append('Detalle de errores:')
            lines.extend(error_lines)

        self.write({'result_message': '\n'.join(lines), 'state': 'done'})
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }
