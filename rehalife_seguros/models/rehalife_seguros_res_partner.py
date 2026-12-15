# -*- coding: utf-8 -*-
import logging
from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from odoo.addons.rehalife_o18.models.rehalife_sync_lock import buscar_para_crear

_logger = logging.getLogger(__name__)


class ResPartner(models.Model):
    _inherit = 'res.partner'

    is_aseguradora = fields.Boolean(string='Es Aseguradora', default=False, tracking=True)

    aseguradora_id = fields.Many2one(
        'res.partner', string='Aseguradora',
        domain="[('is_aseguradora', '=', True)]",
    )
    numero_poliza = fields.Char(string='Número de Póliza')
    poliza_vigencia_desde = fields.Date(string='Póliza Vigente Desde')
    poliza_vigencia_hasta = fields.Date(string='Póliza Vigente Hasta')

    # Inverso de aseguradora_id — permite ver, desde el contacto de la
    # aseguradora, qué pacientes están afiliados a ella.
    paciente_ids = fields.One2many(
        'res.partner', 'aseguradora_id', string='Pacientes Asegurados',
    )

    @api.constrains('is_aseguradora', 'vat')
    def _check_aseguradora_required_fields(self):
        for rec in self:
            if rec.is_aseguradora and not rec.vat:
                raise ValidationError(
                    'Las aseguradoras requieren un NIT (campo "vat") para poder '
                    'facturarles.'
                )

    # NIT placeholder para aseguradoras nuevas: el backend Rehalife no expone
    # NIT y 'vat' es required=True en alpha_siat para cualquier partner. Mismo
    # sentinel que ya usa alpha_siat/models/res_partner.py para
    # siat_nit_facturacion ("sin datos de facturación configurados") — no se
    # inventa una segunda convención. Hay que corregirlo a mano antes de
    # facturarle de verdad a esa aseguradora.
    _NIT_PLACEHOLDER = '0000000'

    def action_enviar_aseguradora_rehalife(self):
        """Botón: crea la aseguradora en el backend Rehalife (solo el nombre).
        No se llama desde create()/write() a propósito, para no entrar en
        bucle con las escrituras que hace Next.js. Mismo manejo de estado que
        rehalife_o18 ResPartner._sync_create()."""
        self.ensure_one()
        if not self.is_aseguradora:
            raise UserError('Este contacto no es una aseguradora.')
        if self.rehalife_external_id:
            raise UserError('Esta aseguradora ya está en el backend Rehalife.')

        try:
            result = self.env['rehalife.api'].create_insurance_provider(self.name)
            data = result.get('data', {})
            ext_id = data.get('id') if isinstance(data, dict) else None
            if not ext_id:
                raise UserError('El backend no devolvió el id de la aseguradora.')
            self.env.cr.execute(
                """UPDATE res_partner SET
                    rehalife_external_id = %s,
                    rehalife_sync_state = 'synced',
                    rehalife_sync_error = NULL,
                    rehalife_last_sync = NOW()
                WHERE id = %s""",
                (ext_id, self.id)
            )
            self.invalidate_recordset()
        except UserError as e:
            self.env.cr.execute(
                """UPDATE res_partner SET
                    rehalife_sync_state = 'error',
                    rehalife_sync_error = %s
                WHERE id = %s""",
                (str(e), self.id)
            )
            self.invalidate_recordset()
            raise

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Aseguradora enviada',
                'message': 'La aseguradora fue creada en el backend Rehalife.',
                'type': 'success',
                'sticky': False,
            },
        }

    @api.model
    def _rehalife_upsert_aseguradora_desde_backend(self, p, tipo_nit=None):
        """Crea o actualiza la aseguradora (is_aseguradora=True) con los datos
        del backend (GET /insurance-providers o /insurance-providers/{id}).
        Lo usan la sincronización manual y la reserva de seguro que llega con
        una aseguradora que no está en Odoo (Fase 2).

        - Busca incluyendo archivadas y crea con bloqueo por external_id.
        - Al crear, sin datos de facturación (el backend no los tiene): NIT/CI
          "0000000" y razón social "S/N". No bloquea su facturación; se
          corrigen a mano en Odoo.
        - Al actualizar solo toca nombre, correo y teléfono.

        Devuelve (partner, accion) con accion 'created' | 'updated'."""
        ext_id = str(p.get('id') or '')
        if not ext_id:
            raise UserError('La aseguradora del backend no trae id.')
        ctx = {'skip_rehalife_sync': True}
        vals = {
            'name': p.get('name') or ext_id,
            'email': p.get('contactEmail') or False,
            'phone': p.get('contactPhone') or False,
        }

        existing = buscar_para_crear(
            self.env, 'res.partner', 'rehalife_external_id', ext_id, 'partner')
        if existing:
            existing.with_context(**ctx).write(vals)
            return existing, 'updated'

        if tipo_nit is None:
            tipo_nit = self.env['alpha.siat.tipo.documento.identidad'].sudo().search(
                [('codigo_clasificador', '=', 5), ('active', '=', True)], limit=1
            )
        if not tipo_nit:
            # siat_tipo_documento_identidad_id es required en alpha_siat.
            raise UserError(
                'El tipo de documento NIT (código 5) no existe o está inactivo en '
                'Odoo; la aseguradora "%s" no se creó en Odoo.' % vals['name']
            )
        vals.update({
            'is_aseguradora': True,
            'is_company': True,
            'vat': self._NIT_PLACEHOLDER,
            'siat_tipo_documento_identidad_id': tipo_nit.id,
            'siat_razon_social_facturacion': 'S/N',
            'siat_nit_facturacion': self._NIT_PLACEHOLDER,
            'rehalife_external_id': ext_id,
            'rehalife_sync_state': 'synced',
            'rehalife_last_sync': fields.Datetime.now(),
        })
        partner = self.sudo().with_context(**ctx).create(vals)
        return partner, 'created'

    @api.model
    def _rehalife_obtener_aseguradora(self, provider_external_id):
        """Aseguradora de una reserva de seguro (Fase 2). Si no está en Odoo
        la pide al backend y la crea, con un mensaje en su chatter.

        - Backend sin respuesta → UserError (la reserva no se sincroniza, igual
          que con el paciente; se reintenta desde Next o con la importación).
        - Backend 404 (borrada) → recordset vacío: la reserva queda de seguro
          sin aseguradora, como antes, con un warning en el log."""
        ext_id = str(provider_external_id or '')
        if not ext_id:
            return self.browse()
        aseguradora = buscar_para_crear(
            self.env, 'res.partner', 'rehalife_external_id', ext_id, 'partner')
        if aseguradora:
            return aseguradora
        try:
            data = self.env['rehalife.api'].get_insurance_provider_or_none(ext_id)
        except UserError as e:
            raise UserError(
                'No se pudo traer la aseguradora %s desde el backend Rehalife: %s'
                % (ext_id, e)
            )
        if not data:
            _logger.warning(
                '[Seguros] La aseguradora %s no existe en el backend (404): la reserva '
                'queda de seguro sin aseguradora.', ext_id)
            return self.browse()
        aseguradora, _accion = self._rehalife_upsert_aseguradora_desde_backend(data)
        aseguradora.message_post(body=(
            'Creada automáticamente desde una reserva; revisar datos de facturación.'
        ))
        _logger.info('[Seguros] Aseguradora %s creada desde una reserva.', ext_id)
        return aseguradora

    @api.model
    def sync_insurance_providers_from_backend(self):
        """Importa/actualiza aseguradoras (res.partner con is_aseguradora=True)
        desde el backend Rehalife. Las que no tienen espejo en Odoo se crean
        con NIT placeholder (ver _NIT_PLACEHOLDER) para no romper el
        required=True de vat; el NIT real se corrige a mano en Odoo."""
        providers_data = self.env['rehalife.api'].get_insurance_providers()

        tipo_nit = self.env['alpha.siat.tipo.documento.identidad'].sudo().search(
            [('codigo_clasificador', '=', 5), ('active', '=', True)], limit=1
        )

        created = updated = 0
        for p in providers_data:
            if not p.get('id'):
                continue
            _partner, accion = self._rehalife_upsert_aseguradora_desde_backend(p, tipo_nit)
            if accion == 'created':
                created += 1
            else:
                updated += 1

        _logger.info(
            'Rehalife Seguros sync aseguradoras: %d creadas (NIT placeholder '
            'pendiente de corregir), %d actualizadas.', created, updated,
        )
        return {'created': created, 'updated': updated}

    @api.model
    def sync_patient_insurances_from_backend(self):
        """Actualiza aseguradora_id de los pacientes ya reflejados en Odoo,
        recorriendo GET /patient-insurances/insurance-provider/:id por cada
        aseguradora ya sincronizada — el backend no expone un listado global
        de afiliaciones."""
        api_service = self.env['rehalife.api']
        ctx = {'skip_rehalife_sync': True}

        providers = self.search([
            ('is_aseguradora', '=', True),
            ('rehalife_external_id', '!=', False),
        ])

        updated = skipped = 0
        for provider in providers:
            affiliations = api_service.get_patient_insurances_by_provider(
                provider.rehalife_external_id
            )
            for aff in affiliations:
                patient_ext_id = (aff.get('patient') or {}).get('id')
                if not patient_ext_id:
                    skipped += 1
                    continue

                patient = self.search(
                    [('rehalife_external_id', '=', patient_ext_id)], limit=1
                )
                if not patient:
                    skipped += 1
                    continue

                if patient.aseguradora_id.id != provider.id:
                    patient.with_context(**ctx).write(
                        {'aseguradora_id': provider.id}
                    )
                    updated += 1

        _logger.info(
            'Rehalife Seguros sync afiliaciones: %d actualizadas, %d omitidas '
            '(paciente sin espejo en Odoo), %d aseguradora(s) revisadas.',
            updated, skipped, len(providers),
        )
        return {
            'updated': updated,
            'skipped': skipped,
            'providers_checked': len(providers),
        }
