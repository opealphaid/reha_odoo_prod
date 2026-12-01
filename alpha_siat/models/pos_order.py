import logging
from odoo import models, api, fields
from odoo.exceptions import UserError, ValidationError
from lxml import etree
from datetime import datetime, timedelta, timezone
import random
from time import perf_counter

import requests

from . import pos_timing
from .pos_timing import medir, orden_actual, marcar_modalidad
from .siat_fechas import ahora_utc, formato_bolivia
from .siat_firma_http import post_firma

_logger = logging.getLogger(__name__)


class PosOrder(models.Model):
    _inherit = 'pos.order'

    siat_xml_factura = fields.Text(
        string="XML Factura SIAT",
        readonly=True,
        help="XML generado para enviar a SIAT"
    )

    siat_cuf = fields.Char(
        string="CUF",
        readonly=True,
        help="Codigo Unico de Factura"
    )

    siat_numero_factura = fields.Integer(
        string="Numero Factura SIAT",
        readonly=True,
        help="Numero de factura para SIAT"
    )

    siat_sucursal_id = fields.Many2one(
        'alpha.siat.sucursal',
        string="Sucursal SIAT",
        readonly=True,
        help="Sucursal y punto de venta SIAT usada para emitir esta factura"
    )

    siat_estado_envio = fields.Char(
        string="Estado Envío SIAT",
        readonly=True,
        help="Estado del envío a SIAT (908=Validado, 904=Observado)"
    )

    siat_codigo_recepcion = fields.Char(
        string="Código Recepción SIAT",
        readonly=True,
        help="Código de recepción devuelto por SIAT"
    )

    siat_mensajes_envio = fields.Text(
        string="Mensajes SIAT",
        readonly=True,
        help="Mensajes devueltos por SIAT"
    )

    siat_fecha_envio = fields.Datetime(
        string="Fecha Envío SIAT",
        readonly=True
    )

    siat_facturado = fields.Boolean(
        string='Facturado en SIAT',
        readonly=True,
        copy=False,
        compute='_compute_siat_facturado',
        store=True,
        help='Indica si la orden fue enviada y aceptada por SIAT'
    )

    siat_anulado = fields.Boolean(
        string='Anulado en SIAT',
        readonly=True,
        copy=False,
        default=False,
        help='Indica si la orden fue anulada en SIAT'
    )

    siat_fecha_anulacion = fields.Datetime(
        string='Fecha Anulación SIAT',
        readonly=True,
        copy=False,
        help='Fecha y hora en que se anuló la orden en SIAT'
    )

    siat_motivo_anulacion = fields.Integer(
        string='Código Motivo Anulación',
        readonly=True,
        copy=False,
        help='Código del motivo de anulación (1=Genérico)'
    )

    @api.depends('siat_estado_envio', 'siat_codigo_recepcion')
    def _compute_siat_facturado(self):
        """Calcula si la orden fue aceptada por SIAT"""
        for order in self:
            order.siat_facturado = bool(
                order.siat_estado_envio == '908' and
                order.siat_codigo_recepcion
            )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            to_invoice = vals.get('to_invoice', False)

            if to_invoice:
                _logger.debug("[CREATE] Orden requiere factura - validando requisitos SIAT")
                validation_result = self._validar_requisitos_siat(vals)
                if not validation_result['success']:
                    _logger.error("[CREATE] Validacion fallida: %s", validation_result['message'])
                    raise UserError(validation_result['message'])

                if _logger.isEnabledFor(logging.DEBUG):
                    self._log_pos_order_details(vals)
            else:
                _logger.debug("[CREATE] Orden NO requiere factura")

        orders = super().create(vals_list)

        # NOTA: La generación/envío de la factura SIAT ya NO se dispara aquí.
        # En este punto el account.move nativo de la orden puede no existir
        # todavía (se crea recién en _generate_pos_order_invoice, llamado más
        # adelante por _process_saved_order), lo que hacía fallar la
        # reconciliación nativa con "You can only reconcile posted entries.".
        # Ver el override de _generate_pos_order_invoice() más abajo, que
        # dispara la facturación SIAT solo después de que Odoo ya creó,
        # posteó y reconcilió el invoice nativamente.

        return orders

    # NOTA (Fase 2 rendimiento, 2026-11-30): se quitó el override de write().
    # Su bloque "if 'account_move' in vals" copiaba los datos SIAT a la factura
    # si la orden ya tenía CUF, pero eso nunca ocurre: en Odoo 18 el vínculo
    # orden → factura se escribe dentro de super()._generate_pos_order_invoice
    # (point_of_sale/models/pos_order.py: _create_invoice crea el account.move
    # con 'pos_order_ids': self.ids, ver _prepare_invoice_vals), ANTES de que
    # este módulo genere el CUF; y _enviar_factura_a_siat ya copia los datos
    # SIAT a order.account_move. El resto del write() solo escribía un log.

    @api.model
    def sync_from_ui(self, orders):
        # Medición [POS-TIMING]: una línea INFO por orden al terminar.
        with pos_timing.sync_from_ui(self.env):
            return super().sync_from_ui(orders)

    # ------------------------------------------------------------------
    # Verificación SIAT de SOLO LECTURA antes de cobrar
    # ------------------------------------------------------------------
    def _siat_check_before_paid(self):
        """Verifica, sin escribir nada ni llamar al SIAT, que las órdenes con
        factura que están por pasar a pagadas se pueden facturar: cliente,
        sucursal, config SIAT (URLs/token), CUIS vigente, CUFD vigente y
        productos homologados (_validar_requisitos_siat). Lanza UserError
        con el motivo. Las ventas sin factura no se revisan.
        """
        for order in self:
            if not order.to_invoice or order.siat_xml_factura:
                continue
            if order.state in ('paid', 'done', 'invoiced', 'cancel'):
                continue
            resultado = order._validar_requisitos_siat({
                'partner_id': order.partner_id.id,
                'company_id': order.company_id.id,
                'session_id': order.session_id.id,
                'user_id': order.user_id.id,
                'to_invoice': True,
                'lines': [(0, 0, {'product_id': line.product_id.id}) for line in order.lines],
            })
            if not resultado['success']:
                _logger.warning("[SIAT-CHECK] Orden %s bloqueada: %s", order.name, resultado['message'])
                raise UserError(resultado['message'])

    def _process_saved_order(self, draft):
        # Odoo 18 (point_of_sale, pos.order._process_saved_order) llama a
        # action_pos_order_paid() dentro de un try/except Exception que solo
        # registra el error en el log. Por eso la verificación SIAT corre
        # aquí, antes de super(): el UserError sube hasta sync_from_ui,
        # revierte toda la transacción y el POS lo muestra sin guardar la
        # orden. Mismo patrón que rehalife_o18 (_rehalife_check_before_paid);
        # rehalife_o18 depende de alpha_siat, así que su override corre
        # primero y llama a este con super(): corren las dos verificaciones.
        order = self
        if not draft and self.state != 'cancel':
            with medir(self.env, 'verif', self):
                self._siat_check_before_paid()
            # action_pos_order_paid (llamado por el core dentro de super) no
            # la repite para ESTA orden: ya se verificó en esta transacción.
            order = self.with_context(alpha_siat_checked_order_ids=tuple(self.ids))
        with orden_actual(self.env, self):
            return super(PosOrder, order)._process_saved_order(draft)

    def action_pos_order_paid(self):
        # Para las otras vías que pagan una orden (p. ej. el asistente de
        # pago del backend). En el flujo del POS ya pasó por
        # _process_saved_order en esta misma transacción y no se repite.
        checked = self.env.context.get('alpha_siat_checked_order_ids') or ()
        pendientes = self.filtered(lambda o: o.id not in checked)
        if pendientes:
            with medir(self.env, 'verif', pendientes):
                pendientes._siat_check_before_paid()
        return super().action_pos_order_paid()

    def _generate_pos_order_invoice(self, *args, **kwargs):
        """Override: deja que Odoo cree, postee y reconcilie el invoice nativo
        primero, y recién después dispara la facturación SIAT. Evita el
        "You can only reconcile posted entries." que ocurría cuando
        _generar_xml_factura_siat() se disparaba desde create()/write() antes
        de que el account.move existiera o estuviera posteado.
        """
        # generate_pdf=False: el core (point_of_sale/models/pos_order.py,
        # _generate_pos_order_invoice, "if self.env.context.get('generate_pdf',
        # True): new_move._generate_and_send()") deja de generar el PDF nativo
        # (wkhtmltopdf, sin CUF ni QR) y de enviarlo por correo al cliente. La
        # factura se sigue creando, publicando y conciliando igual. Mismo
        # mecanismo que usan l10n_my_edi_pos y l10n_es_pos. Desde Contabilidad
        # la factura se imprime/envía a mano como siempre.
        with medir(self.env, 'factura', self):
            result = super(
                PosOrder, self.with_context(generate_pdf=False)
            )._generate_pos_order_invoice(*args, **kwargs)

        for order in self:
            if not order.to_invoice:
                continue

            if order.siat_xml_factura:
                _logger.info(
                    "[SIAT-INVOICE] Orden %s ya tiene factura SIAT generada, se omite reenvío", order.name)
                continue

            if not order.account_move or order.account_move.state != 'posted':
                _logger.warning(
                    f"[SIAT-INVOICE] Orden {order.name} no tiene un account.move posteado todavía "
                    f"(account_move: {order.account_move.name if order.account_move else False}, "
                    f"state: {order.account_move.state if order.account_move else 'N/A'}); "
                    f"se omite la facturación SIAT en este paso."
                )
                continue

            _logger.debug("[SIAT-INVOICE] Generando factura SIAT para orden %s (invoice ya posteado)", order.name)

            # IMPORTANTE: a esta altura el account.move ya fue creado, posteado y
            # reconciliado por el flujo nativo de point_of_sale (super() de arriba).
            # Si el envío a SIAT falla acá (red, servicio caído, rechazo), NO se
            # relanza la excepción: la venta y la factura ya están correctas en
            # Odoo y no deben revertirse por un problema del lado de SIAT. Queda
            # registrada como pendiente de reintento (ver _generar_xml_factura_siat
            # / _enviar_factura_a_siat: si no llegan a setear siat_estado_envio
            # '908' + siat_codigo_recepcion, el campo existente
            # account.move.siat_facturado queda en False) y se puede reintentar
            # manualmente con el botón/acción ya existente
            # account.move.action_enviar_factura_siat() desde Invoicing.
            try:
                with orden_actual(self.env, order):
                    xml_generado = order._generar_xml_factura_siat()

                if xml_generado:
                    _logger.debug("[SIAT-INVOICE] Factura SIAT generada para orden %s", order.name)
                else:
                    raise UserError(
                        "_generar_xml_factura_siat() no devolvió un XML válido (retorno vacío)."
                    )

            except Exception as e:
                factura_nombre = order.account_move.name if order.account_move else '(sin nombre)'
                _logger.error(
                    f"[SIAT-INVOICE] Envío a SIAT fallido para orden {order.name} / factura {factura_nombre}: "
                    f"{str(e)}\n"
                    f"La venta y la factura NO se revierten (ya fueron creadas/posteadas/reconciliadas "
                    f"nativamente). Queda pendiente de reintento manual desde Invoicing > {factura_nombre} > "
                    f"'Enviar a SIAT' (action_enviar_factura_siat).",
                    exc_info=True
                )

                # Dejar constancia del motivo del fallo en la propia factura para
                # poder diagnosticar el reintento sin ir a los logs del servidor.
                # Reutiliza el campo existente siat_mensajes_envio; no se crea
                # ningún campo/estado nuevo. siat_facturado (compute existente)
                # ya queda en False porque siat_estado_envio/siat_codigo_recepcion
                # no se llegaron a setear con éxito.
                if order.account_move:
                    try:
                        order.account_move.write({
                            'siat_mensajes_envio': order.siat_mensajes_envio or str(e),
                        })
                    except Exception as sync_error:
                        _logger.error(
                            f"[SIAT-INVOICE] Ademas, no se pudo registrar el error en la factura "
                            f"{factura_nombre}: {sync_error}"
                        )

                # TODO: notificar esto al cajero en el POS como un aviso NO bloqueante
                # (ej. "Venta completada. El envío a SIAT falló y quedó pendiente de
                # reintento"), en vez de que solo quede en el log del servidor. Requiere
                # tocar el frontend del POS (JS) para mostrar el aviso de forma no
                # bloqueante a partir del resultado de sync_from_ui / un evento de
                # pos.bus.mixin; queda pendiente como mejora futura.

        return result

    def _validar_requisitos_siat(self, vals):
        """Valida que existan todos los requisitos para generar factura SIAT"""

        # Obtener company
        company_id = vals.get('company_id')
        if not company_id:
            session_id = vals.get('session_id')
            if session_id:
                session = self.env['pos.session'].browse(session_id)
                company_id = session.company_id.id

        if not company_id:
            return {
                'success': False,
                'message': 'No se pudo determinar la compania de la orden',
                'tipo': 'danger'
            }

        company = self.env['res.company'].browse(company_id)

        # Validar cliente
        partner_id = vals.get('partner_id')
        if not partner_id:
            return {
                'success': False,
                'message': (
                    'CLIENTE NO SELECCIONADO\n\n'
                    'Debe seleccionar un cliente para poder facturar.\n'
                    'Por favor, seleccione un cliente antes de validar la orden.'
                ),
                'tipo': 'danger'
            }

        partner = self.env['res.partner'].browse(partner_id)

        # Validar que el cliente este homologado
        if not partner.siat_homologado_cliente:
            errores_cliente = []
            if not partner.vat:
                errores_cliente.append('- NIT/CI')
            if not partner.siat_tipo_documento_identidad_id:
                errores_cliente.append('- Tipo de Documento de Identidad')

            mensaje_error = (
                f'CLIENTE NO HOMOLOGADO: {partner.name}\n\n'
                'El cliente no esta homologado para facturacion SIAT.\n\n'
                'Campos faltantes:\n'
            )
            mensaje_error += '\n'.join(errores_cliente)
            mensaje_error += (
                '\n\nPor favor, complete los datos del cliente en:\n'
                'Contactos > Seleccione el cliente > Complete los campos SIAT'
            )

            return {
                'success': False,
                'message': mensaje_error,
                'tipo': 'danger'
            }

        # Validar NIT/CI del cliente
        if not partner.vat:
            return {
                'success': False,
                'message': (
                    f'CLIENTE SIN NIT/CI: {partner.name}\n\n'
                    'El cliente no tiene NIT/CI configurado.\n'
                    'Por favor, configure el NIT/CI del cliente antes de facturar.'
                ),
                'tipo': 'danger'
            }

        # Validar que el NIT/CI de Facturación no sea '0' (valor inválido, distinto del sentinel '0000000')
        if partner.siat_nit_facturacion == '0':
            return {
                'success': False,
                'message': (
                    f"NIT DE FACTURACIÓN INVÁLIDO\n\n"
                    f"El cliente '{partner.name}' tiene configurado '0' como NIT/CI para "
                    f"Facturación, que no es válido para SIAT.\n\n"
                    f"Corrígelo en: Contactos > {{cliente}} > pestaña Datos SIAT > NIT/CI para "
                    f"Facturación, usando '0000000' si no tiene datos de facturación configurados, "
                    f"o su NIT/CI real de facturación."
                ),
                'tipo': 'danger'
            }

        # Validar/resolver Sucursal SIAT (según el cajero de la orden)
        user_id_val = vals.get('user_id')
        cajero = self.env['res.users'].browse(user_id_val) if user_id_val else self.env.user
        try:
            sucursal = self.env['alpha.siat.sucursal'].get_sucursal_for_user(company, user=cajero)
        except UserError as e:
            return {
                'success': False,
                'message': str(e),
                'tipo': 'danger'
            }

        # Validar configuración SIAT (sudo: el ACL de la config es solo
        # base.group_system y esto corre como el cajero; solo se lee)
        config = self.env['alpha.siat.config'].sudo()._get_config_for_company(company)
        mensaje_config = self._siat_faltantes_config(config)
        if mensaje_config:
            return {'success': False, 'message': mensaje_config, 'tipo': 'danger'}

        # Validar CUIS y CUFD vigentes (solo lectura: nunca se piden al SIAT
        # durante una venta; si no hay, la venta se detiene con el motivo)
        try:
            self.env['alpha.siat.cuis']._get_vigente_o_error(company, sucursal, config.modalidad)
            self.env['alpha.siat.cufd']._get_vigente_o_error(company, sucursal, config.modalidad)
        except UserError as e:
            return {'success': False, 'message': str(e), 'tipo': 'warning'}

        # Validar productos homologados
        lines = vals.get('lines', [])
        non_homologated_products = []

        for line in lines:
            if isinstance(line, (list, tuple)) and len(line) >= 3:
                line_data = line[2]
            else:
                line_data = line

            product_id = line_data.get('product_id')
            if product_id:
                product = self.env['product.product'].browse(product_id)
                if not product.product_tmpl_id.siat_homologado:
                    non_homologated_products.append(product.name)

        if non_homologated_products:
            productos_str = '\n- '.join(non_homologated_products)
            return {
                'success': False,
                'message': (
                    'PRODUCTOS NO HOMOLOGADOS\n\n'
                    'Los siguientes productos NO estan homologados para facturacion SIAT:\n\n'
                    f'- {productos_str}\n\n'
                    'Por favor, homologue los productos antes de continuar.\n'
                    'Vaya a: Inventario > Productos > Seleccione el producto > Complete los datos SIAT'
                ),
                'tipo': 'warning'
            }

        return {'success': True, 'message': 'Validacion exitosa', 'tipo': 'success'}

    @api.model
    def _siat_faltantes_config(self, config):
        """Mensaje de error si la config SIAT no permite facturar (o None).
        Lo necesario para EMITIR: no revisa wsdl_codigos (solo se usa para
        pedir CUIS/CUFD, que nunca se hace en la venta)."""
        if not config:
            return (
                "No hay configuración SIAT para facturar.\n\n"
                "Créela en SIAT Bolivia > Configurations y asígnela a la compañía "
                "antes de facturar."
            )
        faltantes = []
        if not (config.wsdl_compra_venta or '').strip():
            faltantes.append("URL de facturación (wsdl_compra_venta)")
        if not (config.token or '').strip():
            faltantes.append("Token SIAT")
        if not (config.codigo_sistema or '').strip():
            faltantes.append("Código de sistema")
        if not config.modalidad:
            faltantes.append("Modalidad")
        elif config.modalidad == '1' and not (config.url_firma or '').strip():
            faltantes.append("URL del microservicio de firma (modalidad electrónica)")
        if faltantes:
            return (
                "La configuración SIAT '%s' está incompleta: falta %s.\n\n"
                "Complétela en SIAT Bolivia > Configurations antes de facturar."
                % (config.display_name, ", ".join(faltantes))
            )
        return None

    def _es_modalidad_electronica(self):
        """Retorna True si la configuracion SIAT es modalidad Electronica En Linea"""
        config = self.company_id.siat_config_id
        if not config:
            config = self.env['alpha.siat.config'].search([], limit=1)
        return config and config.modalidad == '1'

    def _firmar_xml_electronico(self, xml_string, config):
        """
        Envia el XML sin firmar al microservicio externo de firma digital.
        Retorna el XML firmado (con bloque <Signature> incluido).
        """
        self.ensure_one()

        url_firma = config.url_firma
        if not url_firma:
            raise ValidationError(
                "URL DEL MICROSERVICIO DE FIRMA NO CONFIGURADA\n\n"
                "La modalidad 'Electronica En Linea' requiere un microservicio de firma digital.\n\n"
                "Configure la URL en: Facturacion > Configuracion > SIAT > URL Microservicio de Firma"
            )

        _logger.debug("[POS FIRMA] Enviando XML (%s chars) al microservicio: %s", len(xml_string), url_firma)
        _logger.debug("[POS FIRMA] XML a firmar:\n%s", xml_string)

        response = None
        try:
            # Conexión reutilizada por hilo + 1 reintento si estaba cerrada
            # (siat_firma_http). Mismo timeout de siempre.
            with medir(self.env, 'firma', self):
                response = post_firma(
                    url_firma,
                    data=xml_string.encode('utf-8'),
                    headers={'Content-Type': 'application/xml'},
                    timeout=30
                )

            _logger.debug("[POS FIRMA] HTTP %s, respuesta (%s chars):\n%s",
                          response.status_code, len(response.text), response.text)

            response.raise_for_status()

            xml_firmado = response.text
            if not xml_firmado or 'Signature' not in xml_firmado:
                raise ValidationError(
                    "RESPUESTA INVALIDA DEL MICROSERVICIO DE FIRMA\n\n"
                    "El microservicio no devolvio un XML firmado valido.\n"
                    f"Respuesta recibida: {xml_firmado[:200] if xml_firmado else '(vacia)'}"
                )

            _logger.debug("[POS FIRMA] XML firmado correctamente")
            return xml_firmado

        except requests.exceptions.ConnectionError:
            raise ValidationError(
                f"NO SE PUDO CONECTAR AL MICROSERVICIO DE FIRMA\n\n"
                f"URL: {url_firma}\n\n"
                f"Verifique que el microservicio este activo y accesible."
            )
        except requests.exceptions.Timeout:
            raise ValidationError(
                f"TIEMPO DE ESPERA AGOTADO AL FIRMAR\n\n"
                f"El microservicio de firma tardo demasiado en responder.\n"
                f"URL: {url_firma}"
            )
        except requests.exceptions.HTTPError as e:
            raise ValidationError(
                f"ERROR EN EL MICROSERVICIO DE FIRMA\n\n"
                f"Codigo HTTP: {response.status_code}\n"
                f"Detalle: {str(e)}"
            )
        except ValidationError:
            raise
        except Exception as e:
            raise ValidationError(f"Error inesperado al firmar XML: {str(e)}")

    def _obtener_cufd_valido_por_company(self, company, sucursal=None):
        """CUFD vigente para la sucursal indicada (o la sucursal por defecto
        de la compañía). Usa el criterio único alpha.siat.cufd._get_vigente:
        solo lectura (no marca 'expired') y nunca pide un CUFD al SIAT. Sin
        CUFD vigente lanza UserError con el motivo."""

        if sucursal is None:
            sucursal = self.env['alpha.siat.sucursal'].get_default_sucursal(company)

        cufd_valido = self.env['alpha.siat.cufd']._get_vigente_o_error(company, sucursal)

        horas_restantes = (cufd_valido.fecha_vigencia - ahora_utc()).total_seconds() / 3600
        _logger.debug(
            "CUFD vigente %s... para %s / %s: vence %s (hora de Bolivia), quedan %.2f h",
            (cufd_valido.cufd or '')[:20], company.name, sucursal.name,
            formato_bolivia(cufd_valido.fecha_vigencia), horas_restantes)
        if horas_restantes < 1:
            _logger.warning(
                "CUFD de %s / %s vence en %.2f h: el cron debió renovarlo; revise "
                "la acción planificada 'SIAT: Generate Daily CUFD'.",
                company.name, sucursal.name, horas_restantes)
        return cufd_valido

    def _resolver_siat_sucursal(self):
        """Resuelve y persiste la Sucursal SIAT de esta orden, según el
        cajero que la generó (order.user_id), con fallback al usuario actual.

        Si ya estaba asignada (ej. reintento) se reutiliza la misma.
        """
        self.ensure_one()
        if self.siat_sucursal_id:
            return self.siat_sucursal_id

        cajero = self.user_id or self.env.user
        sucursal = self.env['alpha.siat.sucursal'].get_sucursal_for_user(self.company_id, user=cajero)
        self.write({'siat_sucursal_id': sucursal.id})
        return sucursal

    def _obtener_numero_factura(self):
        """Obtiene el siguiente numero de factura SIAT, correlativo por
        Sucursal SIAT — delega en alpha.siat.sucursal (misma fuente que usan
        las facturas de Invoicing, para no mantener dos contadores separados
        que podrían desincronizarse)."""
        self.ensure_one()

        sucursal = self._resolver_siat_sucursal()
        siguiente_numero = sucursal.get_next_numero_factura()

        _logger.debug("Siguiente numero de factura SIAT: %s (sucursal: %s)", siguiente_numero, sucursal.name)
        return siguiente_numero

    def _log_pos_order_details(self, vals):
        """Muestra los detalles de la orden (nivel DEBUG)."""
        partner_id = vals.get('partner_id')
        partner = self.env['res.partner'].browse(partner_id) if partner_id else None
        _logger.debug(
            "NUEVA ORDEN POS %s | fecha %s | total %.2f Bs. | impuestos %.2f Bs. | factura %s | "
            "cliente %s (NIT/CI %s, código %s, homologado %s)",
            vals.get('pos_reference', 'Sin referencia'), vals.get('date_order', 'Sin fecha'),
            vals.get('amount_total', 0) or 0, vals.get('amount_tax', 0) or 0,
            'SI' if vals.get('to_invoice') else 'NO',
            partner.name if partner else '-', (partner.vat if partner else '') or 'Sin NIT',
            (partner.codigo_cliente if partner else '') or 'Sin codigo',
            'SI' if partner and partner.siat_homologado_cliente else 'NO')

    def _generar_xml_factura_siat(self):
        """Genera el XML de la factura segun el formato SIAT"""
        self.ensure_one()

        _logger.debug("GENERANDO XML FACTURA SIAT PARA ORDEN: %s", self.name)

        try:
            t_inicio = perf_counter()
            company = self.company_id
            partner = self.partner_id

            if not company.vat:
                raise ValidationError("La empresa no tiene NIT configurado")
            if not partner:
                raise ValidationError("La orden no tiene cliente asignado")
            if not partner.vat:
                raise ValidationError(f"El cliente {partner.name} no tiene NIT/CI configurado")

            sucursal = self._resolver_siat_sucursal()

            cufd_record = self._obtener_cufd_valido_por_company(company, sucursal)
            if not cufd_record:
                _logger.error("No se pudo obtener CUFD valido al generar XML")
                return None

            # Obtener numero de factura
            numero_factura = self._obtener_numero_factura()
            _logger.debug("Numero de factura asignado: %s", numero_factura)

            # IMPORTANTE: Generar fecha/hora UNA SOLA VEZ para usar en CUF y XML
            ahora_utc = datetime.now(timezone.utc)
            bolivia_tz = timezone(timedelta(hours=-4))
            ahora_bolivia = ahora_utc.astimezone(bolivia_tz)

            _logger.debug("Fecha/Hora Bolivia (UTC-4): %s", ahora_bolivia)

            # Generar CUF dinamicamente CON LA FECHA/HORA EXACTA
            # El CUF usa el código de control del MISMO CUFD que va en el XML
            t_cuf = perf_counter()
            cuf_resultado = self._generar_cuf_dinamico(numero_factura, ahora_bolivia, sucursal, cufd_record)
            cuf_generado = cuf_resultado['cuf']
            t_cuf_fin = perf_counter()

            _logger.debug("CUF generado: %s", cuf_generado)

            leyenda = self._obtener_leyenda_aleatoria()

            # Crear elemento raíz
            es_electronica = self._es_modalidad_electronica()
            marcar_modalidad(self.env, self, es_electronica)
            nombre_elemento_raiz = (
                'facturaElectronicaCompraVenta' if es_electronica
                else 'facturaComputarizadaCompraVenta'
            )
            xsd_referencia = (
                'facturaElectronicaCompraVenta.xsd' if es_electronica
                else 'facturaComputarizadaCompraVenta.xsd'
            )
            root = etree.Element(nombre_elemento_raiz)

            root.set('{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation',
                     xsd_referencia)

            etree.register_namespace('xsi', 'http://www.w3.org/2001/XMLSchema-instance')

            cabecera = etree.SubElement(root, 'cabecera')

            etree.SubElement(cabecera, 'nitEmisor').text = str(company.vat)
            etree.SubElement(cabecera, 'razonSocialEmisor').text = company.name[:200]
            etree.SubElement(cabecera, 'municipio').text = sucursal.get_siat_municipio()
            etree.SubElement(cabecera, 'telefono').text = sucursal.get_siat_telefono()

            etree.SubElement(cabecera, 'numeroFactura').text = str(numero_factura)

            etree.SubElement(cabecera, 'cuf').text = cuf_generado
            etree.SubElement(cabecera, 'cufd').text = cufd_record.cufd

            etree.SubElement(cabecera, 'codigoSucursal').text = str(sucursal.codigo_sucursal or 0)
            etree.SubElement(cabecera, 'direccion').text = sucursal.get_siat_direccion_completa()[:500]

            codigo_punto_venta = etree.SubElement(cabecera, 'codigoPuntoVenta')
            if sucursal.codigo_punto_venta:
                codigo_punto_venta.text = str(sucursal.codigo_punto_venta)
            else:
                codigo_punto_venta.set('{http://www.w3.org/2001/XMLSchema-instance}nil', 'true')

            # USAR LA MISMA FECHA/HORA que se usó para el CUF
            fecha_emision = ahora_bolivia.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3]
            etree.SubElement(cabecera, 'fechaEmision').text = fecha_emision

            _logger.debug("Fecha emision XML: %s", fecha_emision)

            etree.SubElement(cabecera, 'nombreRazonSocial').text = partner.siat_razon_social_facturacion[:500]
            etree.SubElement(cabecera, 'codigoTipoDocumentoIdentidad').text = str(
                partner.siat_codigo_tipo_documento or 5)
            etree.SubElement(cabecera, 'numeroDocumento').text = str(partner.siat_nit_facturacion)[:20]

            complemento_elem = etree.SubElement(cabecera, 'complemento')
            if partner.siat_complemento:
                complemento_elem.text = partner.siat_complemento[:5]
            else:
                complemento_elem.set('{http://www.w3.org/2001/XMLSchema-instance}nil', 'true')

            codigo_cliente = partner.codigo_cliente or partner.vat or f'CLI-{partner.id}'
            etree.SubElement(cabecera, 'codigoCliente').text = str(codigo_cliente)[:100]

            etree.SubElement(cabecera, 'codigoMetodoPago').text = '1'

            numero_tarjeta = etree.SubElement(cabecera, 'numeroTarjeta')
            numero_tarjeta.set('{http://www.w3.org/2001/XMLSchema-instance}nil', 'true')

            monto_total = round(self.amount_total, 2)
            etree.SubElement(cabecera, 'montoTotal').text = f"{monto_total:.2f}"
            etree.SubElement(cabecera, 'montoTotalSujetoIva').text = f"{monto_total:.2f}"
            etree.SubElement(cabecera, 'codigoMoneda').text = '1'
            etree.SubElement(cabecera, 'tipoCambio').text = '1'
            etree.SubElement(cabecera, 'montoTotalMoneda').text = f"{monto_total:.2f}"

            monto_gift_card = etree.SubElement(cabecera, 'montoGiftCard')
            monto_gift_card.text = '0'

            etree.SubElement(cabecera, 'descuentoAdicional').text = '0'

            codigo_excepcion = etree.SubElement(cabecera, 'codigoExcepcion')
            codigo_excepcion.text = '1'

            cafc = etree.SubElement(cabecera, 'cafc')
            cafc.set('{http://www.w3.org/2001/XMLSchema-instance}nil', 'true')

            etree.SubElement(cabecera, 'leyenda').text = leyenda[:200]
            etree.SubElement(cabecera, 'usuario').text = self.user_id.name[:100]
            etree.SubElement(cabecera, 'codigoDocumentoSector').text = '1'

            for line in self.lines:
                product = line.product_id
                product_tmpl = product.product_tmpl_id

                if not product_tmpl.siat_homologado:
                    _logger.warning("Producto %s no homologado, saltando...", product.name)
                    continue

                detalle = etree.SubElement(root, 'detalle')

                etree.SubElement(detalle, 'actividadEconomica').text = str(product_tmpl.siat_codigo_actividad or '')[
                    :10]
                etree.SubElement(detalle, 'codigoProductoSin').text = str(product_tmpl.siat_codigo_producto or '0')
                etree.SubElement(detalle, 'codigoProducto').text = (product.default_code or f'PROD-{product.id}')[:50]
                etree.SubElement(detalle, 'descripcion').text = product.name[:500]
                etree.SubElement(detalle, 'cantidad').text = f"{line.qty:.2f}"
                etree.SubElement(detalle, 'unidadMedida').text = str(product_tmpl.siat_codigo_unidad_medida or 58)
                etree.SubElement(detalle, 'precioUnitario').text = f"{line.price_unit:.2f}"
                etree.SubElement(detalle, 'montoDescuento').text = f"{line.discount:.2f}" if line.discount else '0.00'

                subtotal = round(line.qty * line.price_unit, 2)
                etree.SubElement(detalle, 'subTotal').text = f"{subtotal:.2f}"

                serie = etree.SubElement(detalle, 'numeroSerie')
                serie.set('{http://www.w3.org/2001/XMLSchema-instance}nil', 'true')

                imei = etree.SubElement(detalle, 'numeroImei')
                imei.set('{http://www.w3.org/2001/XMLSchema-instance}nil', 'true')

            xml_string = etree.tostring(
                root,
                pretty_print=True,
                xml_declaration=True,
                encoding='UTF-8',
                standalone=True
            ).decode('utf-8')

            xml_string = xml_string.replace(
                f'<{nombre_elemento_raiz} xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="{xsd_referencia}">',
                f'<{nombre_elemento_raiz} xsi:noNamespaceSchemaLocation="{xsd_referencia}" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            )

            self.write({
                'siat_xml_factura': xml_string,
                'siat_cuf': cuf_generado,
                'siat_numero_factura': numero_factura
            })
            t_xml_fin = perf_counter()
            pos_timing.sumar(self.env, 'cuf', t_cuf_fin - t_cuf, self)
            pos_timing.sumar(self.env, 'xml', (t_cuf - t_inicio) + (t_xml_fin - t_cuf_fin), self)

            _logger.debug("XML GENERADO (orden %s, factura %s, CUF %s):\n%s",
                          self.name, numero_factura, cuf_generado, xml_string)

            # Firma digital para modalidad Electronica En Linea
            xml_a_enviar = xml_string
            if es_electronica:
                config = self.company_id.siat_config_id
                if not config:
                    config = self.env['alpha.siat.config'].search([], limit=1)
                xml_firmado = self._firmar_xml_electronico(xml_string, config)
                self.write({'siat_xml_factura': xml_firmado})
                xml_a_enviar = xml_firmado
                _logger.debug("[POS] XML firmado y guardado")

            self._enviar_factura_a_siat(xml_a_enviar, cufd_record)
            return xml_string

        except Exception as e:
            _logger.error("Error generando XML de la orden %s: %s", self.name, e, exc_info=True)
            return None

    def _generar_cuf_dinamico(self, numero_factura, fecha_hora_bolivia, sucursal=None, cufd_record=None):
        """Genera el CUF dinamicamente usando el generador de CUF, con el
        código de control de cufd_record (el CUFD que va en el XML)."""
        self.ensure_one()

        try:
            cuf_generator = self.env['alpha.siat.cuf.generator']
            resultado = cuf_generator.generar_cuf(
                company_id=self.company_id.id,
                numero_factura=numero_factura,
                fecha_hora_emision=fecha_hora_bolivia,  # NUEVO PARAMETRO
                sucursal=sucursal or self._resolver_siat_sucursal(),
                cufd_record=cufd_record,
            )

            if resultado and resultado.get('cuf'):
                return resultado
            else:
                raise ValidationError("No se pudo generar el CUF")

        except Exception as e:
            _logger.error("Error generando CUF: %s", e, exc_info=True)
            raise ValidationError(f"Error al generar CUF: {str(e)}")

    def _enviar_factura_a_siat(self, xml_string, cufd_record):
        """Envía la factura generada a SIAT"""
        self.ensure_one()

        try:
            company = self.company_id

            # Buscar configuración SIAT
            config = company.siat_config_id

            # Si la compañía no tiene config asignada, buscar la primera disponible
            if not config:
                _logger.warning(
                    "Compania %s no tiene config SIAT asignada, buscando configuracion disponible...",
                    company.name)
                config = self.env['alpha.siat.config'].search([], limit=1)

            if not config:
                error_msg = (
                    "NO HAY CONFIGURACION SIAT\n\n"
                    "No se encontro configuracion SIAT en el sistema.\n"
                    "Por favor:\n"
                    "1. Vaya a Facturacion > Configuracion > SIAT\n"
                    "2. Configure los parametros de conexion\n"
                    "3. Asigne la configuracion a la compania"
                )
                _logger.error(error_msg)
                raise ValidationError(error_msg)

            _logger.debug(
                "Config SIAT %s: token %s, ambiente %s, modalidad %s, sistema %s, URL facturación %s",
                config.name, 'configurado' if config.token else 'NO configurado',
                config.codigo_ambiente, config.modalidad, config.codigo_sistema or 'NO configurado',
                config.wsdl_compra_venta)

            # Validar que exista la URL de facturación
            if not config.wsdl_compra_venta:
                error_msg = (
                    "URL DE FACTURACION NO CONFIGURADA\n\n"
                    "El campo 'wsdl_compra_venta' no esta configurado.\n"
                    "Configure la URL del servicio de facturacion en SIAT Config."
                )
                _logger.error(error_msg)
                raise ValidationError(error_msg)

            sucursal = self._resolver_siat_sucursal()

            # CUIS vigente (solo lectura: durante una venta nunca se pide al
            # SIAT; lo renuevan el cron o el botón de la sucursal)
            try:
                cuis = self.env['alpha.siat.cuis']._get_vigente_o_error(
                    company, sucursal, config.modalidad).cuis
                _logger.debug("CUIS vigente: %s...", cuis[:20])
            except UserError as e:
                _logger.error("Sin CUIS vigente: %s", e)
                raise ValidationError(str(e))

            # Enviar factura (sin reintentos: riesgo de doble envío)
            client = self.env['alpha.siat.client'].sudo()
            resultado = client.enviar_factura_siat(
                company=company,
                config=config,
                cuis=cuis,
                cufd=cufd_record.cufd,
                xml_string=xml_string,
                sucursal=sucursal
            )

            # Verificar si hubo error en el envío
            if resultado.get('error'):
                estado = resultado.get('estado', 'ERROR')
                mensajes = resultado.get('mensajes', 'Error desconocido')

                error_msg = (
                    f"FACTURA RECHAZADA POR SIAT\n\n"
                    f"Estado: {estado}\n"
                    f"Mensaje: {mensajes}\n\n"
                    f"La factura no puede ser emitida sin confirmacion de SIAT."
                )
                _logger.error("[SIAT] Factura rechazada | orden %s | N° %s | CUF %s | estado %s | %s",
                              self.name, self.siat_numero_factura, self.siat_cuf, estado, mensajes)

                self.write({
                    'siat_estado_envio': estado,
                    'siat_mensajes_envio': mensajes,
                    'siat_fecha_envio': fields.Datetime.now()
                })
                raise ValidationError(error_msg)

            # Si el envío fue exitoso, guardar resultado
            datos_siat = {
                'siat_estado_envio': resultado.get('estado', ''),
                'siat_codigo_recepcion': resultado.get('codigoRecepcion', ''),
                'siat_mensajes_envio': resultado.get('mensajes', ''),
                'siat_fecha_envio': fields.Datetime.now()
            }

            self.write(datos_siat)
            if self.account_move:
                # Copiar TODOS los datos SIAT a la factura
                self.account_move.write({
                    'siat_xml_factura': self.siat_xml_factura,
                    'siat_cuf': self.siat_cuf,
                    'siat_numero_factura': self.siat_numero_factura,
                    'siat_sucursal_id': self.siat_sucursal_id.id,
                    'siat_estado_envio': datos_siat['siat_estado_envio'],
                    'siat_codigo_recepcion': datos_siat['siat_codigo_recepcion'],
                    'siat_mensajes_envio': datos_siat['siat_mensajes_envio'],
                    'siat_fecha_envio': datos_siat['siat_fecha_envio'],
                })

            else:
                _logger.warning("Orden POS %s no tiene factura asociada (account_move)", self.name)

            estado = resultado.get('estado', '')
            descripcion = resultado.get('descripcion_estado', '')
            codigo_recepcion = resultado.get('codigoRecepcion', '')

            # Resultado por venta (INFO): una sola línea
            _logger.info(
                "[SIAT] Factura aceptada | orden %s | factura %s | N° %s | CUF %s | "
                "código recepción %s | estado %s %s",
                self.name, self.account_move.name if self.account_move else '-',
                self.siat_numero_factura, self.siat_cuf, codigo_recepcion, estado, descripcion)

            return {
                'success': True,
                'estado': estado,
                'descripcion': descripcion,
                'codigo_recepcion': codigo_recepcion
            }

        except ValidationError:
            raise
        except Exception as e:
            error_msg = (
                f"ERROR CRITICO\n\n"
                f"Ocurrio un error inesperado al enviar la factura:\n"
                f"{str(e)}\n\n"
                f"La factura no puede ser emitida."
            )
            _logger.error(error_msg, exc_info=True)
            raise ValidationError(error_msg)

    def _obtener_leyenda_aleatoria(self):
        """Obtiene una leyenda aleatoria del catalogo SIAT"""
        leyendas = self.env['alpha.siat.leyenda'].search([
            ('company_id', '=', self.company_id.id)
        ])

        if leyendas:
            leyenda = random.choice(leyendas)
            return leyenda.descripcion_leyenda
        else:
            return "Ley N 453: El proveedor debe brindar atencion sin discriminacion, con respeto, calidez y cordialidad a los usuarios y consumidores."

    # NOTA (Fase 2 rendimiento, 2026-11-30): se quitaron _get_receipt_data_siat,
    # _order_fields y _export_for_ui. Odoo 18 ya no define ni llama a
    # pos.order._order_fields / _export_for_ui (no existen en
    # point_of_sale/models/pos_order.py; la orden llega por sync_from_ui →
    # _process_order y vuelve al POS por read_pos_data). _get_receipt_data_siat
    # solo lo usaban esos dos métodos y pos.session._get_pos_ui_pos_order
    # (tampoco existe en Odoo 18). El recibo usa
    # custom_receipt: pos.order.get_receipt_siat_data.
