import json
from datetime import timedelta
import logging

import psycopg2

from odoo import models, fields, api
from odoo.exceptions import UserError

from .siat_fechas import ahora_utc, formato_bolivia

_logger = logging.getLogger(__name__)

# El cron renueva el CUFD de una sucursal/PDV cuando le quedan menos de
# estas horas de vigencia (o si no tiene ninguno vigente).
CUFD_HORAS_RENOVACION = 3


class SiatCufd(models.Model):
    _name = "alpha.siat.cufd"
    _description = "CUFD - Código Único de Facturación Diaria"
    _order = "fecha_vigencia desc"

    company_id = fields.Many2one("res.company", required=True, index=True)
    codigo_sucursal = fields.Integer(required=True, index=True)
    codigo_punto_venta = fields.Integer(required=True, index=True)
    modalidad = fields.Selection(
        [('1', 'Electrónica'), ('2', 'Computarizada')],
        required=True,
        index=True
    )

    cufd = fields.Char("CUFD", required=True, index=True)
    codigo_control = fields.Char("Código Control", help="Control code returned by SIAT")
    direccion = fields.Char("Dirección", help="Address returned by SIAT")

    # fechaVigencia del SIAT = momento exacto en que VENCE el CUFD (24 h
    # después de emitido). Se guarda en UTC naive, como todo Datetime de Odoo
    # (ver siat_client.call_cufd / siat_fechas.vigencia_siat_a_utc).
    fecha_vigencia = fields.Datetime(
        "Fecha Vigencia", required=True,
        help="Momento exacto en que vence el CUFD según el SIAT (fechaVigencia). "
             "Se guarda en UTC; la pantalla lo muestra en la zona horaria del usuario.")
    fecha_expiracion = fields.Datetime(
        "Fecha Expiración", compute="_compute_fecha_expiracion", store=True,
        help="Igual a Fecha Vigencia (el SIAT ya devuelve el vencimiento). "
             "Se conserva por compatibilidad.")

    mensajes = fields.Text()
    raw_response = fields.Text(string="Raw Response")

    state = fields.Selection(
        [('valid', 'Válido'), ('expired', 'Expirado'), ('error', 'Error')],
        default='valid',
        index=True
    )
    archived = fields.Boolean(
        string="Archived",
        default=False,
        help="When true this record was superseded by a newer CUFD"
    )

    _sql_constraints = [
        ('uniq_cufd',
         'UNIQUE(company_id,codigo_sucursal,codigo_punto_venta,modalidad,cufd)',
         'The same CUFD should not be stored twice for the same combination')
    ]

    @api.depends('fecha_vigencia')
    def _compute_fecha_expiracion(self):
        """fecha_vigencia ya ES el vencimiento: antes se le sumaban 24 h."""
        for record in self:
            record.fecha_expiracion = record.fecha_vigencia or False

    # ------------------------------------------------------------------
    # Criterio ÚNICO de vigencia (solo lectura: nunca escribe ni llama al SIAT)
    # ------------------------------------------------------------------
    @api.model
    def _resolver_modalidad(self, company, modalidad=None):
        """Modalidad como texto ('1'/'2'); si no se indica, la de la config
        SIAT de la compañía (leída con sudo: el ACL de la config es solo
        base.group_system y esto lo usa el cajero del POS)."""
        if not modalidad:
            config = self.env['alpha.siat.config'].sudo()._get_config_for_company(company)
            modalidad = config.modalidad if config else None
        return str(modalidad) if modalidad else None

    @api.model
    def _dominio_sucursal(self, company, sucursal, modalidad):
        return [
            ('company_id', '=', company.id),
            ('codigo_sucursal', '=', int(sucursal.codigo_sucursal or 0)),
            ('codigo_punto_venta', '=', int(sucursal.codigo_punto_venta or 0)),
            ('modalidad', '=', modalidad),
            ('archived', '=', False),
            ('state', '=', 'valid'),
        ]

    @api.model
    def _get_vigente(self, company, sucursal, modalidad=None):
        """CUFD vigente de la compañía + sucursal/PDV + modalidad.

        Vigente ⇔ state='valid', no archivado y ahora (UTC) < fecha_vigencia
        (UTC). Devuelve el más reciente o un recordset vacío. NO escribe nada
        (marcar 'expired' es cosa del cron o de la acción manual).
        """
        modalidad = self._resolver_modalidad(company, modalidad)
        if not modalidad:
            return self.browse()
        return self.search(
            self._dominio_sucursal(company, sucursal, modalidad)
            + [('fecha_vigencia', '>', ahora_utc())],
            order='fecha_vigencia desc', limit=1)

    @api.model
    def _get_ultimo(self, company, sucursal, modalidad=None):
        """Último CUFD válido no archivado (vigente o no): solo para mensajes."""
        modalidad = self._resolver_modalidad(company, modalidad)
        if not modalidad:
            return self.browse()
        return self.search(self._dominio_sucursal(company, sucursal, modalidad),
                           order='fecha_vigencia desc', limit=1)

    @api.model
    def _get_vigente_o_error(self, company, sucursal, modalidad=None):
        """Como _get_vigente, pero lanza UserError con un mensaje claro."""
        rec = self._get_vigente(company, sucursal, modalidad)
        if rec:
            return rec
        ultimo = self._get_ultimo(company, sucursal, modalidad)
        if ultimo:
            detalle = "venció el %s, hora de Bolivia" % formato_bolivia(ultimo.fecha_vigencia)
        else:
            detalle = "no tiene ningún CUFD generado"
        raise UserError(
            "No hay CUFD vigente para la sucursal %s (%s).\n\n"
            "Genere un nuevo CUFD en SIAT Bolivia > Sucursales > %s > botón "
            "'Obtener CUFD' antes de facturar." % (sucursal.display_name, detalle, sucursal.display_name)
        )

    @api.model
    def _mark_existing_as_archived(self, company_id, sucursal, punto, modalidad):
        """Mark all previous valid CUFDs as archived"""
        domain = [
            ('company_id', '=', company_id),
            ('codigo_sucursal', '=', sucursal),
            ('codigo_punto_venta', '=', punto),
            ('modalidad', '=', modalidad),
            ('state', '=', 'valid'),
            ('archived', '=', False),
        ]
        recs = self.search(domain)
        if recs:
            recs.write({'state': 'expired', 'archived': True})

    @api.model
    def _marcar_vencidos(self):
        """Pasa a 'expired' los CUFD 'valid' cuya vigencia ya pasó. Solo lo
        llaman el cron y las acciones manuales, nunca una venta."""
        vencidos = self.search([
            ('state', '=', 'valid'),
            ('fecha_vigencia', '<=', ahora_utc()),
        ])
        if vencidos:
            vencidos.write({'state': 'expired'})
        return vencidos

    @api.model
    def _validate_before_request(self, company, config, modalidad, cuis):
        """Validate all required fields before making CUFD request"""
        missing = []

        if not (config.wsdl_codigos or '').strip():
            missing.append("wsdl_codigos (service URL)")
        if not (config.codigo_sistema or '').strip():
            missing.append("codigo_sistema (SIAT system code)")

        company_nit = (company.vat or '').strip()
        if not company_nit:
            partner_vat = (company.partner_id.vat or '').strip() if company.partner_id else ''
            if partner_vat:
                company_nit = partner_vat
        if not company_nit:
            missing.append("company NIT (company.vat or partner.vat)")

        if not modalidad:
            missing.append("modalidad (config.modalidad)")

        if not cuis:
            missing.append("CUIS (must obtain CUIS before requesting CUFD)")

        if missing:
            raise UserError(
                "Cannot request CUFD. Missing required configuration/fields: %s" %
                (", ".join(missing))
            )

    @api.model
    def get_or_fetch_cufd(self, company, sucursal=None, codigo_modalidad=None, safety_minutes=30, force_new=False):
        """
        Get valid CUFD or fetch a new one if expired/missing.

        SOLO para el cron, las acciones manuales y la anulación: puede llamar
        al SIAT. Una venta NUNCA debe usarlo (usa _get_vigente /
        _get_vigente_o_error).

        :param company: res.company record
        :param sucursal: alpha.siat.sucursal record (if omitted, resolves the
            company's single default sucursal)
        :param codigo_modalidad: modalidad code (1 or 2)
        :param safety_minutes: minutes before expiration to fetch new CUFD
        :param force_new: if True, always generate a new CUFD even if valid one exists
        :return: CUFD code string
        """
        if isinstance(company, (int,)):
            company = self.env['res.company'].browse(company)
        if not company or not company.exists():
            raise UserError("Invalid company for CUFD request")

        config = company.siat_config_id or self.env['alpha.siat.config'].search([], limit=1)
        if not config:
            raise UserError(
                "SIAT configuration not found. Please create a SIAT configuration "
                "and assign it to the company or create one globally."
            )

        if sucursal is None:
            sucursal = self.env['alpha.siat.sucursal'].get_default_sucursal(company)

        modalidad = codigo_modalidad or (config.modalidad and str(config.modalidad)) or None
        if modalidad and isinstance(modalidad, int):
            modalidad = str(modalidad)

        codigo_sucursal = int(sucursal.codigo_sucursal or 0)
        codigo_punto_venta = int(sucursal.codigo_punto_venta or 0)

        # Check for valid existing CUFD (only if not forcing new generation).
        # fecha_vigencia ES el vencimiento (antes se le sumaban 24 h y el
        # cron nunca renovaba a tiempo).
        if not force_new:
            rec = self._get_vigente(company, sucursal, modalidad)
            limite = ahora_utc() + timedelta(minutes=int(safety_minutes))
            if rec and rec.fecha_vigencia > limite:
                _logger.info(
                    "Using existing valid CUFD for company %s / sucursal %s (vence %s, hora de Bolivia)",
                    company.name, sucursal.name, formato_bolivia(rec.fecha_vigencia))
                return rec.cufd
            _logger.info(
                "CUFD de %s / %s vencido o por vencer (%s): se pide uno nuevo",
                company.name, sucursal.name,
                formato_bolivia(rec.fecha_vigencia) if rec else 'sin CUFD vigente')

        # First get CUIS (required for CUFD request)
        cuis_model = self.env['alpha.siat.cuis']
        try:
            cuis = cuis_model.get_or_fetch_cuis(company, sucursal=sucursal, codigo_modalidad=int(modalidad))
        except Exception as e:
            raise UserError(f"Cannot obtain CUFD without valid CUIS: {e}")

        # Validate all requirements
        self._validate_before_request(company, config, modalidad, cuis)

        # Fetch new CUFD
        client = self.env['alpha.siat.client'].sudo()
        resp = client.call_cufd(company, config, cuis, sucursal)

        if not resp or resp.get('error'):
            # Create error record
            try:
                self.create({
                    'company_id': company.id,
                    'codigo_sucursal': codigo_sucursal,
                    'codigo_punto_venta': codigo_punto_venta,
                    'modalidad': modalidad,
                    'cufd': resp.get('codigo') if resp and resp.get('codigo') else '',
                    'codigo_control': '',
                    'direccion': '',
                    'fecha_vigencia': ahora_utc(),
                    'mensajes': (resp.get('mensajes') if resp else 'No response from service') or '',
                    'raw_response': (resp.get('raw') if resp else '') or '',
                    'state': 'error',
                    'archived': False,
                })
            except Exception as e:
                _logger.exception("Failed to create CUFD error record: %s", e)

            raise UserError(
                "Error obtaining CUFD: %s" %
                ((resp.get('mensajes') if resp else 'No response') or 'Unknown error')
            )

        # Archive previous valid CUFDs
        self._mark_existing_as_archived(company.id, codigo_sucursal, codigo_punto_venta, modalidad)

        # Create new CUFD record. resp['vigencia'] ya viene en UTC naive
        # (call_cufd devuelve error si el SIAT no manda una fechaVigencia válida).
        new_vals = {
            'company_id': company.id,
            'codigo_sucursal': codigo_sucursal,
            'codigo_punto_venta': codigo_punto_venta,
            'modalidad': modalidad,
            'cufd': resp['codigo'],
            'codigo_control': resp.get('codigoControl', ''),
            'direccion': resp.get('direccion', ''),
            'fecha_vigencia': resp['vigencia'],
            'mensajes': resp.get('mensajes') or '',
            'raw_response': json.dumps(resp.get('raw') or resp),
            'state': 'valid',
            'archived': False,
        }
        new = self.create(new_vals)
        _logger.info(
            "Created new CUFD for company %s / sucursal %s: %s (vence %s, hora de Bolivia)",
            company.name, sucursal.name, new.cufd, formato_bolivia(new.fecha_vigencia))
        return new.cufd

    @api.model
    def cron_generate_daily_cufd(self):
        """
        Cron "SIAT: Generate Daily CUFD". Pensado para correr CADA HORA (el
        intervalo del registro ir.cron es noupdate: se cambia a mano).

        Para cada Sucursal SIAT activa de una compañía con config SIAT:
        - pasa a 'expired' los CUFD cuya vigencia ya pasó;
        - renueva el CUIS si está vencido o le quedan menos de
          CUFD_HORAS_RENOVACION horas;
        - pide un CUFD nuevo si no hay uno vigente o al vigente le quedan
          menos de CUFD_HORAS_RENOVACION horas.
        """
        _logger.info("Starting CUFD renewal cron job")
        self._marcar_vencidos()
        self.env['alpha.siat.cuis']._marcar_vencidos()

        margen = timedelta(hours=CUFD_HORAS_RENOVACION)
        sucursales = self.env['alpha.siat.sucursal'].search([
            ('active', '=', True),
            ('company_id.siat_config_id', '!=', False),
        ])

        for sucursal in sucursales:
            company = sucursal.company_id
            try:
                vigente = self._get_vigente(company, sucursal)
                ahora = ahora_utc()
                if vigente and vigente.fecha_vigencia - ahora >= margen:
                    _logger.info(
                        "CUFD de %s / %s vigente hasta %s (hora de Bolivia): no se renueva",
                        company.name, sucursal.name, formato_bolivia(vigente.fecha_vigencia))
                    continue

                _logger.info(
                    "Renovando CUFD de %s / %s (%s)", company.name, sucursal.name,
                    "vence %s, hora de Bolivia" % formato_bolivia(vigente.fecha_vigencia)
                    if vigente else "sin CUFD vigente")
                config = company.siat_config_id
                self.env['alpha.siat.cuis'].get_or_fetch_cuis(
                    company, sucursal=sucursal, codigo_modalidad=int(config.modalidad),
                    safety_minutes=CUFD_HORAS_RENOVACION * 60)
                self.get_or_fetch_cufd(company, sucursal=sucursal, force_new=True)
            except psycopg2.Error:
                # Error de BD: la transacción quedó inválida, no seguir.
                raise
            except Exception as e:
                _logger.error(
                    "Failed to renew CUFD for company %s / sucursal %s: %s",
                    company.name, sucursal.name, str(e)
                )

        _logger.info("Completed CUFD renewal cron job")
