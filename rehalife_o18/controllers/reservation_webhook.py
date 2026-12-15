# -*- coding: utf-8 -*-
import logging
import json
from odoo import http
from odoo.http import request

from ..models.rehalife_sync_lock import es_error_de_concurrencia

_logger = logging.getLogger(__name__)

WEBHOOK_TOKEN_KEY = 'rehalife.webhook_token'


class RehalifeReservationController(http.Controller):

    def _check_token(self):
        """Valida Bearer token contra ir.config_parameter."""
        auth_header = request.httprequest.headers.get('Authorization', '')
        token = auth_header.replace('Bearer ', '').strip()
        if not token:
            return False
        expected = request.env['ir.config_parameter'].sudo().get_param(
            WEBHOOK_TOKEN_KEY, ''
        )
        return bool(expected) and token == expected

    # ─── PING — para verificar que el controller responde ────────────────────
    @http.route(
        '/rehalife/ping',
        type='http',
        auth='public',
        methods=['GET'],
        csrf=False,
    )
    def ping(self, **kwargs):
        return request.make_json_response({'ok': True, 'module': 'rehalife_o18'})

    # ─── Webhook: sincronizar reserva (POST JSON) ─────────────────────────────
    @http.route(
        '/rehalife/reservation/sync',
        type='http',
        auth='public',
        methods=['POST'],
        csrf=False,
    )
    def sync_reservation(self, **kwargs):
        if not self._check_token():
            return request.make_json_response(
                {'success': False, 'message': 'No autorizado'}, status=401
            )
        try:
            body = json.loads(request.httprequest.data or '{}')
            _logger.info('[Webhook] Reserva recibida: %s', body.get('external_id'))
            result = request.env['rehalife.reservation'].sudo().sync_from_nextjs(body)
            return request.make_json_response({'success': True, **result})
        except Exception as e:
            if es_error_de_concurrencia(e):
                # Otra petición creó el mismo registro en paralelo: que Odoo
                # reintente la petición completa (ver rehalife_sync_lock).
                raise
            # Nada a medias: sin esto se confirmaba lo escrito antes del error.
            request.env.cr.rollback()
            _logger.error('[Webhook] Error sync reserva: %s', str(e))
            return request.make_json_response(
                {'success': False, 'message': str(e)}, status=500
            )

    # ─── Webhook: sincronizar VARIAS reservas (POST JSON) ────────────────────
    # Pagos anticipados, Fase 1: reservas recurrentes / en lote creadas desde
    # Next.js. Body: {"reservations": [<mismo payload que /sync>, ...]}.
    # Máximo SYNC_BATCH_MAX por llamada (el cliente parte el envío en bloques).
    SYNC_BATCH_MAX = 200

    @http.route(
        '/rehalife/reservation/sync-batch',
        type='http',
        auth='public',
        methods=['POST'],
        csrf=False,
    )
    def sync_reservation_batch(self, **kwargs):
        if not self._check_token():
            return request.make_json_response(
                {'success': False, 'message': 'No autorizado'}, status=401
            )
        try:
            body = json.loads(request.httprequest.data or '{}')
            items = body.get('reservations') if isinstance(body, dict) else None
            if not isinstance(items, list):
                return request.make_json_response(
                    {'success': False, 'message': 'Se esperaba "reservations" como lista.'},
                    status=400,
                )
            if len(items) > self.SYNC_BATCH_MAX:
                return request.make_json_response(
                    {
                        'success': False,
                        'message': 'Máximo %s reservas por llamada (llegaron %s).'
                        % (self.SYNC_BATCH_MAX, len(items)),
                    },
                    status=400,
                )
            _logger.info('[Webhook] Lote de reservas recibido: %s', len(items))
            results = request.env['rehalife.reservation'].sudo().sync_batch_from_nextjs(items)
            return request.make_json_response({'success': True, 'results': results})
        except Exception as e:
            if es_error_de_concurrencia(e):
                raise
            request.env.cr.rollback()
            _logger.error('[Webhook] Error sync lote de reservas: %s', str(e))
            return request.make_json_response(
                {'success': False, 'message': str(e)}, status=500
            )

    # ─── Endpoint: estado de una reserva (GET) ────────────────────────────────
    @http.route(
        '/rehalife/reservation/<string:external_id>',
        type='http',
        auth='public',
        methods=['GET'],
        csrf=False,
    )
    def get_reservation_status(self, external_id, **kwargs):
        if not self._check_token():
            return request.make_json_response(
                {'success': False, 'message': 'No autorizado'}, status=401
            )
        try:
            reservation = request.env['rehalife.reservation'].sudo().search(
                [('external_id', '=', external_id)], limit=1,
            )
            if not reservation:
                return request.make_json_response(
                    {'success': False, 'message': 'Reserva no encontrada'}, status=404
                )
            return request.make_json_response({
                'success': True,
                'id': reservation.id,
                'external_id': reservation.external_id,
                'status': reservation.status,
                'invoice_status': reservation.invoice_status,
                'invoice_id': reservation.invoice_id.id if reservation.invoice_id else None,
                'invoice_name': reservation.invoice_id.name if reservation.invoice_id else None,
            })
        except Exception as e:
            _logger.error('[Webhook] Error consultando reserva %s: %s', external_id, str(e))
            return request.make_json_response(
                {'success': False, 'message': str(e)}, status=500
            )

    # ─── SIAT: tipos de documento (GET) ──────────────────────────────────────
    @http.route(
        '/rehalife/siat/tipos-documento',
        type='http',
        auth='public',
        methods=['GET'],
        csrf=False,
    )
    def get_tipos_documento(self, **kwargs):
        if not self._check_token():
            return request.make_json_response(
                {'success': False, 'message': 'No autorizado'}, status=401
            )
        try:
            tipos = request.env['alpha.siat.tipo.documento.identidad'].sudo().search(
                [('active', '=', True)]
            )
            result = [
                {
                    'id': t.id,
                    'codigo': t.codigo_clasificador,
                    'descripcion': t.descripcion,
                }
                for t in tipos
            ]
            return request.make_json_response(result)
        except Exception as e:
            _logger.error('[SIAT] Error listando tipos documento: %s', str(e))
            return request.make_json_response(
                {'success': False, 'message': str(e)}, status=500
            )

    # ─── SIAT: datos del partner por external_id (GET) ────────────────────────
    @http.route(
        '/rehalife/partner/<string:external_id>/siat-data',
        type='http',
        auth='public',
        methods=['GET'],
        csrf=False,
    )
    def get_partner_siat_data(self, external_id, **kwargs):
        if not self._check_token():
            return request.make_json_response(
                {'success': False, 'message': 'No autorizado'}, status=401
            )
        try:
            partner = request.env['res.partner'].sudo().search(
                [('rehalife_external_id', '=', external_id)], limit=1
            )
            if not partner:
                return request.make_json_response(
                    {'success': False, 'message': 'Paciente no encontrado'}, status=404
                )
            data = partner.get_siat_customer_data()
            return request.make_json_response({'success': True, **data})
        except Exception as e:
            _logger.error('[SIAT] Error obteniendo datos partner %s: %s', external_id, str(e))
            return request.make_json_response(
                {'success': False, 'message': str(e)}, status=500
            )

    # ─── Webhook: sincronizar estado de pago (POST) ───────────────────────────
    @http.route(
        '/rehalife/reservation/payment-status',
        type='http',
        auth='public',
        methods=['POST'],
        csrf=False,
    )
    def sync_payment_status(self, **kwargs):
        if not self._check_token():
            return request.make_json_response(
                {'success': False, 'message': 'No autorizado'}, status=401
            )
        try:
            body = json.loads(request.httprequest.data or '{}')
            external_id = body.get('external_id')
            Reservation = request.env['rehalife.reservation'].sudo()
            if external_id:
                reservations = Reservation.search([('external_id', '=', external_id)])
            else:
                reservations = Reservation.search([
                    ('invoice_id', '!=', False),
                    ('invoice_status', 'not in', ['paid', 'cancelled']),
                ])
            # Antes llamaba a `_sync_invoice_payment_state()`, que no existe en
            # ningun modulo: el endpoint respondia siempre 500 (AttributeError)
            # y nunca actualizaba nada. Ahora reutiliza lo que ya existe, sin
            # tocar el resto del flujo de cobro:
            #  - reserva cobrada en el POS -> `_sync_pos_payment_state()` (el
            #    mismo metodo de siempre: orden pagada -> 'paid');
            #  - reserva con factura clasica -> 'paid' cuando la factura ya
            #    esta pagada (`payment_state == 'paid'`, mismo criterio que
            #    usa rehalife_seguros para las facturas de aseguradoras).
            # Nunca baja un estado ni toca reservas canceladas.
            for reservation in reservations:
                if reservation.pos_order_id:
                    reservation._sync_pos_payment_state()
                elif (reservation.invoice_id
                        and reservation.invoice_status not in ('paid', 'cancelled')
                        and reservation.invoice_id.payment_state == 'paid'):
                    reservation.invoice_status = 'paid'
            return request.make_json_response({'success': True, 'updated': len(reservations)})
        except Exception as e:
            _logger.error('[Webhook] Error sync payment: %s', str(e))
            return request.make_json_response(
                {'success': False, 'message': str(e)}, status=500
            )