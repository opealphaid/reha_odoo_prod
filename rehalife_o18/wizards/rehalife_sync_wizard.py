# -*- coding: utf-8 -*-
from odoo import models, fields
from odoo.exceptions import UserError


class RehalifeSyncWizard(models.TransientModel):
    _name = 'rehalife.sync.wizard'
    _description = 'Asistente de Sincronizacion Rehalife'

    sync_cities = fields.Boolean(string='Sincronizar Ciudades', default=True)
    sync_patients = fields.Boolean(string='Sincronizar Pacientes', default=True)
    # Solo del asistente (TransientModel): sin campos nuevos en modelos guardados.
    patient_mode = fields.Selection(
        selection=[
            ('new', 'Solo nuevos'),
            ('recent', 'Creados en los últimos N días'),
            ('all', 'Actualizar todos'),
        ],
        string='Pacientes',
        default='new',
        required=True,
        help='Solo nuevos: crea los pacientes del backend que no están en Odoo y no '
             'toca los demás (rápido). '
             'Creados en los últimos N días: crea o actualiza solo los dados de alta '
             'en el backend en ese período. '
             'Actualizar todos: revisa todos y escribe solo lo que cambió (lento).',
    )
    recent_days = fields.Integer(string='Días', default=30)
    result_message = fields.Text(string='Resultado', readonly=True)
    state = fields.Selection(
        [('draft', 'Configurar'), ('done', 'Completado')],
        default='draft',
    )

    def action_sync(self):
        self.ensure_one()
        messages = []

        if self.sync_cities:
            result = self.env['rehalife.city'].sync_from_backend()
            messages.append(
                'Ciudades: %d creadas, %d actualizadas.' % (result['created'], result['updated'])
            )
        if self.sync_patients:
            if self.patient_mode == 'recent' and self.recent_days < 1:
                raise UserError('Indica cuántos días (1 o más).')
            Partner = self.env['res.partner']
            result = Partner.sync_patients_from_backend(
                mode=self.patient_mode, recent_days=self.recent_days)
            messages.append(Partner._rehalife_mensaje_sync_pacientes(result))

        self.write({
            'result_message': '\n'.join(messages) or 'Nada seleccionado.',
            'state': 'done',
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }
