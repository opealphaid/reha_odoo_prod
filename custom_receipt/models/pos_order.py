# -*- coding: utf-8 -*-
import base64
import logging
from datetime import datetime

from lxml import etree

from odoo import api, models

_logger = logging.getLogger(__name__)


class PosOrder(models.Model):
    _inherit = 'pos.order'

    # ── Puente RPC para el POS: el JS nunca llama directo a ganadero.api ni
    #    conoce apiKey/usuario/token del banco, todo eso vive en Python. ────
    @api.model
    def ganadero_create_qr_order(self, amount, reference, transaction_id, currency='BOB', expiration_minutes=2):
        return self.env['ganadero.api'].create_qr_order(
            amount=amount,
            reference=reference,
            transaction_id=transaction_id,
            currency=currency,
            expiration_minutes=expiration_minutes,
        )

    @api.model
    def ganadero_get_qr_status(self, qr_id):
        return self.env['ganadero.api'].get_qr_status(qr_id)

    @api.model
    def ganadero_cancel_qr_order(self, qr_id):
        return self.env['ganadero.api'].cancel_qr_order(qr_id)

    # ── Datos de la representación gráfica de la factura SIAT ──────────────
    #    Un solo RPC para el recibo (receipt.js). Las líneas y los montos se
    #    calculan IGUAL que el XML de alpha_siat
    #    (alpha_siat/models/pos_order.py, _generar_xml_factura_siat) para que
    #    el papel coincida con lo enviado a Impuestos. Sin sudo: lo lee el
    #    usuario del POS con sus permisos normales (pos.order, res.partner,
    #    res.company, product y alpha.siat.unidad.medida tienen lectura para
    #    base.group_user).
    @api.model
    def get_receipt_siat_data(self, pos_reference):
        """TODO lo que imprime el recibo, en UNA llamada (receipt.js).

        - {'found': False, 'has_siat': False}: la orden no está en el servidor.
        - {'found': True, 'has_siat': False, 'to_invoice': bool}: sin CUF
          (venta sin factura, o factura SIAT pendiente si to_invoice).
        - {'found': True, 'has_siat': True, 'to_invoice': True, 'siat_info':
          {...}, 'qr_image': 'data:image/png;base64,...', 'qr_url': str,
          'monto_letras': str}.

        La leyenda y la fecha de emisión salen del XML guardado de la orden
        (lo mismo que se envió al SIAT); el QR se genera aquí como PNG."""
        if not pos_reference:
            return {'found': False, 'has_siat': False}
        order = self.search([('pos_reference', '=', pos_reference)], limit=1)
        if not order:
            return {'found': False, 'has_siat': False}
        if not order.siat_cuf:
            return {'found': True, 'has_siat': False, 'to_invoice': bool(order.to_invoice)}

        company = order.company_id
        partner = order.partner_id
        lines, subtotal_total, descuento_total = order._receipt_siat_lines()
        datos_xml = order._receipt_siat_datos_xml()
        qr_url = order._receipt_siat_qr_url()

        siat_info = {
            'numero_factura': order.siat_numero_factura,
            'cuf': order.siat_cuf,
            'codigo_recepcion': order.siat_codigo_recepcion or '',
            # fechaEmision del XML (hora de Bolivia), no siat_fecha_envio (UTC)
            'fecha_emision': datos_xml['fecha_emision'],
            # La MISMA leyenda que se envió en el XML (vacía si no hay XML)
            'leyenda': datos_xml['leyenda'],
            'estado': order.siat_estado_envio or '',
            'empresa_nit': company.vat or '',
            'empresa_razon_social': company.name or '',
            'cliente_nit': partner.siat_nit_facturacion or '',
            'cliente_razon_social': partner.siat_razon_social_facturacion or '',
            'lines': lines,
            'subtotal': subtotal_total,
            'descuento': descuento_total,
            'total': round(order.amount_total, 2),
        }
        return {
            'found': True,
            'has_siat': True,
            'to_invoice': True,
            'siat_info': siat_info,
            'qr_url': qr_url,
            'qr_image': self._receipt_qr_png_data_uri(qr_url),
            # Mismo total que imprime el recibo; misma función que el PDF de
            # la factura (alpha_siat/models/account_move_pdf.py).
            'monto_letras': self.env['account.move']._siat_monto_a_letras(order.amount_total),
        }

    def _receipt_siat_datos_xml(self):
        """Leyenda y fechaEmision tal como van en el XML guardado de la orden
        (siat_xml_factura, firmado o no). Sin XML o ilegible → vacíos.
        fechaEmision viene en hora de Bolivia ('2026-11-30T10:15:30.123') y
        se devuelve como 'dd/mm/aaaa HH:MM:SS'."""
        self.ensure_one()
        resultado = {'leyenda': '', 'fecha_emision': ''}
        if not self.siat_xml_factura:
            return resultado
        try:
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            root = etree.fromstring(self.siat_xml_factura.encode('utf-8'), parser)
            # local-name(): el XML firmado agrega el namespace de la firma
            leyenda = root.xpath('string(//*[local-name()="cabecera"]/*[local-name()="leyenda"])')
            fecha = root.xpath('string(//*[local-name()="cabecera"]/*[local-name()="fechaEmision"])')
            resultado['leyenda'] = (leyenda or '').strip()
            fecha = (fecha or '').strip()
            if fecha:
                try:
                    resultado['fecha_emision'] = datetime.strptime(
                        fecha[:19], '%Y-%m-%dT%H:%M:%S').strftime('%d/%m/%Y %H:%M:%S')
                except ValueError:
                    resultado['fecha_emision'] = fecha
        except Exception:
            _logger.warning("[RECEIPT] No se pudo leer el XML SIAT de la orden %s", self.name, exc_info=True)
        return resultado

    @api.model
    def _receipt_qr_png_data_uri(self, url):
        """QR de la URL como data URI PNG, con el generador de códigos de
        barras de los reportes de Odoo (ir.actions.report.barcode, reportlab)."""
        if not url:
            return False
        try:
            # quiet=0 + barBorder=4: conserva un margen blanco alrededor del
            # QR (con quiet=1 Odoo pone barBorder=0 y el lector lo pierde).
            png = self.env['ir.actions.report'].barcode(
                'QR', url, width=200, height=200, barLevel='M', quiet=0, barBorder=4)
            return 'data:image/png;base64,' + base64.b64encode(png).decode('ascii')
        except Exception:
            _logger.warning("[RECEIPT QR] No se pudo generar el QR (%s)", url, exc_info=True)
            return False

    def _receipt_siat_lines(self):
        """Líneas del recibo con el mismo filtro y cálculo que el XML de
        alpha_siat: salta productos no homologados; descripcion =
        product.name; unidad = unidad SIAT del template; subtotal =
        round(qty × price_unit, 2).

        El descuento se muestra en Bs. (qty × price_unit × discount / 100).
        Ojo: el XML de alpha_siat manda line.discount (un %) como
        montoDescuento; esa discrepancia no se corrige aquí."""
        self.ensure_one()
        lines = []
        subtotal_total = 0.0
        descuento_total = 0.0
        for line in self.lines:
            product = line.product_id
            product_tmpl = product.product_tmpl_id
            if not product_tmpl.siat_homologado:
                continue
            unidad_siat = product_tmpl.siat_unidad_medida_id
            unidad = unidad_siat.descripcion if unidad_siat else (product.uom_id.name or '')
            subtotal = round(line.qty * line.price_unit, 2)
            descuento = round(line.qty * line.price_unit * (line.discount or 0.0) / 100.0, 2)
            subtotal_total += subtotal
            descuento_total += descuento
            lines.append({
                'descripcion': (product.name or '')[:500],
                'unidad': unidad,
                'cantidad': line.qty,
                'precio_unitario': round(line.price_unit, 2),
                'descuento': descuento,
                'subtotal': subtotal,
            })
        return lines, round(subtotal_total, 2), round(descuento_total, 2)

    def _receipt_siat_qr_url(self):
        """URL del QR de consulta SIAT del ticket (rollo → t=1). La base la
        decide codigo_ambiente de la config SIAT de la compañía de la orden
        (alpha.siat.config.get_siat_qr_url)."""
        self.ensure_one()
        company = self.company_id
        # sudo SOLO para leer codigo_ambiente: el ACL de alpha.siat.config
        # es de base.group_system y el cajero del POS no lo tiene.
        config = self.env['alpha.siat.config'].sudo()._get_config_for_company(company)
        url = config.get_siat_qr_url(
            company.vat, self.siat_cuf, self.siat_numero_factura, formato='rollo')
        _logger.debug("[RECEIPT QR] Orden %s → %s", self.name, url)
        return url
