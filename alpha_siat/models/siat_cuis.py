# alpha_siat/models/siat_cuis.py
import json
from datetime import timedelta
import logging
from odoo import models, fields, api
from odoo.exceptions import UserError

from .siat_fechas import ahora_utc, formato_bolivia

_logger = logging.getLogger(__name__)

class SiatCuis(models.Model):
    _name = "alpha.siat.cuis"
    _description = "CUIS por Sucursal y Punto de Venta"
    _order = "fecha_vigencia desc"

    company_id = fields.Many2one("res.company", required=True, index=True)
    codigo_sucursal = fields.Integer(required=True, index=True)
    codigo_punto_venta = fields.Integer(required=True, index=True)
    modalidad = fields.Selection([('1','Electrónica'),('2','Computarizada')], required=True, index=True)
    cuis = fields.Char("CUIS", required=True, index=True)
    # fechaVigencia del SIAT = momento exacto en que VENCE el CUIS. Se guarda
    # en UTC naive (ver siat_client.call_cuis / siat_fechas).
    fecha_vigencia = fields.Datetime(
        "Fecha Vigencia", required=True,
        help="Momento exacto en que vence el CUIS según el SIAT (fechaVigencia). "
             "Se guarda en UTC; la pantalla lo muestra en la zona horaria del usuario.")
    mensajes = fields.Text()
    raw_response = fields.Text(string="Raw Response")
    state = fields.Selection([('valid','Válido'),('expired','Expirado'),('error','Error')], default='valid', index=True)
    archived = fields.Boolean(string="Archived", default=False, help="When true this record was superseded by a newer CUIS")

    _sql_constraints = [
        ('uniq_cuis','UNIQUE(company_id,codigo_sucursal,codigo_punto_venta,modalidad,cuis)',
         'The same CUIS should not be stored twice for the same combination')
    ]

    # ------------------------------------------------------------------
    # Criterio ÚNICO de vigencia (solo lectura: nunca escribe ni llama al SIAT)
    # ------------------------------------------------------------------
    @api.model
    def _get_vigente(self, company, sucursal, modalidad=None):
        """CUIS vigente de la compañía + sucursal/PDV + modalidad.

        Vigente ⇔ state='valid', no archivado y ahora (UTC) < fecha_vigencia
        (UTC). Devuelve el más reciente o un recordset vacío. NO escribe nada.
        """
        cufd_model = self.env['alpha.siat.cufd']
        modalidad = cufd_model._resolver_modalidad(company, modalidad)
        if not modalidad:
            return self.browse()
        return self.search(
            cufd_model._dominio_sucursal(company, sucursal, modalidad)
            + [('fecha_vigencia', '>', ahora_utc())],
            order='fecha_vigencia desc', limit=1)

    @api.model
    def _get_vigente_o_error(self, company, sucursal, modalidad=None):
        """Como _get_vigente, pero lanza UserError con un mensaje claro."""
        rec = self._get_vigente(company, sucursal, modalidad)
        if rec:
            return rec
        cufd_model = self.env['alpha.siat.cufd']
        modalidad = cufd_model._resolver_modalidad(company, modalidad)
        ultimo = self.search(
            cufd_model._dominio_sucursal(company, sucursal, modalidad),
            order='fecha_vigencia desc', limit=1) if modalidad else self.browse()
        if ultimo:
            detalle = "venció el %s, hora de Bolivia" % formato_bolivia(ultimo.fecha_vigencia)
        else:
            detalle = "no tiene ningún CUIS generado"
        raise UserError(
            "No hay CUIS vigente para la sucursal %s (%s).\n\n"
            "Obtenga un nuevo CUIS en SIAT Bolivia > Sucursales > %s > botón "
            "'Obtener CUIS' antes de facturar." % (sucursal.display_name, detalle, sucursal.display_name)
        )

    @api.model
    def _marcar_vencidos(self):
        """Pasa a 'expired' los CUIS 'valid' cuya vigencia ya pasó. Solo lo
        llama el cron, nunca una venta."""
        vencidos = self.search([
            ('state', '=', 'valid'),
            ('fecha_vigencia', '<=', ahora_utc()),
        ])
        if vencidos:
            vencidos.write({'state': 'expired'})
        return vencidos

    @api.model
    def _mark_existing_as_archived(self, company_id, sucursal, punto, modalidad):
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
    def _validate_before_request(self, company, config, modalidad):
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
        if missing:
            raise UserError("Cannot request CUIS. Missing required configuration/fields: %s" % (", ".join(missing)))

    @api.model
    def get_or_fetch_cuis(self, company, sucursal=None, codigo_modalidad=None, safety_minutes=5):
        """Devuelve el CUIS vigente o pide uno nuevo al SIAT. SOLO para el
        cron, las acciones manuales y la anulación: una venta NUNCA debe
        usarlo (usa _get_vigente / _get_vigente_o_error)."""
        if isinstance(company, (int,)):
            company = self.env['res.company'].browse(company)
        if not company or not company.exists():
            raise UserError("Invalid company for CUIS request")
        config = company.siat_config_id or self.env['alpha.siat.config'].search([], limit=1)
        if not config:
            raise UserError("SIAT configuration not found. Please create a SIAT configuration and assign it to the company or create one globally.")

        if sucursal is None:
            sucursal = self.env['alpha.siat.sucursal'].get_default_sucursal(company)

        modalidad = codigo_modalidad or (config.modalidad and str(config.modalidad)) or None
        if modalidad and isinstance(modalidad, int):
            modalidad = str(modalidad)

        codigo_sucursal = int(sucursal.codigo_sucursal or 0)
        codigo_punto_venta = int(sucursal.codigo_punto_venta or 0)
        self._validate_before_request(company, config, modalidad)
        safety_delta = timedelta(minutes=int(safety_minutes))
        rec = self._get_vigente(company, sucursal, modalidad)
        if rec and rec.fecha_vigencia > (ahora_utc() + safety_delta):
            return rec.cuis
        # Por vencer (o sin vigente): se pide uno nuevo; el anterior se
        # archiva abajo (_mark_existing_as_archived) solo si el SIAT responde.
        client = self.env['alpha.siat.client'].sudo()
        resp = client.call_cuis(company, config, sucursal)
        if not resp or resp.get('error'):
            try:
                self.create({
                    'company_id': company.id,
                    'codigo_sucursal': codigo_sucursal,
                    'codigo_punto_venta': codigo_punto_venta,
                    'modalidad': modalidad,
                    'cuis': resp.get('codigo') if resp and resp.get('codigo') else '',
                    'fecha_vigencia': ahora_utc(),
                    'mensajes': (resp.get('mensajes') if resp else 'No response from service') or '',
                    'raw_response': (resp.get('raw') if resp else '') or '',
                    'state': 'error',
                    'archived': False,
                })
            except Exception as e:
                _logger.exception("Failed to create CUIS error record: %s", e)
            raise UserError("Error obtaining CUIS: %s" % ((resp.get('mensajes') if resp else 'No response') or 'Unknown error'))
        self._mark_existing_as_archived(company.id, codigo_sucursal, codigo_punto_venta, modalidad)
        new_vals = {
            'company_id': company.id,
            'codigo_sucursal': codigo_sucursal,
            'codigo_punto_venta': codigo_punto_venta,
            'modalidad': modalidad,
            'cuis': resp['codigo'],
            # UTC naive; call_cuis devuelve error si no hay fechaVigencia válida
            'fecha_vigencia': resp['vigencia'],
            'mensajes': resp.get('mensajes') or '',
            'raw_response': json.dumps(resp.get('raw') or resp),
            'state': 'valid',
            'archived': False,
        }
        new = self.create(new_vals)
        _logger.info("Nuevo CUIS para %s / %s: vence %s (hora de Bolivia)",
                     company.name, sucursal.name, formato_bolivia(new.fecha_vigencia))
        return new.cuis
