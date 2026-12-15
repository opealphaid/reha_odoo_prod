import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from .rehalife_sync_lock import buscar_para_crear, es_error_de_concurrencia

_logger = logging.getLogger(__name__)

# Estados de los que una reserva ya no sale: sync_from_nextjs no los pisa.
TERMINAL_STATUSES = ('CANCELLED', 'NO_SHOW', 'COMPLETED')

# Aviso de pago al backend (register-payment). Solo se avisa de reservas en
# estos estados de sincronización, pagadas y con su orden POS pagada.
BACKEND_NOTIFY_STATES = ('pending_notify', 'error')
BACKEND_NOTIFY_ORDER_STATES = ('paid', 'done', 'invoiced')
# Clave en cr.postcommit.data: un solo callback por transacción.
BACKEND_NOTIFY_POSTCOMMIT_KEY = 'rehalife_o18.notify_backend_payment'
# Minutos tras los que el cron toma una reserva que quedó en 'pending_notify'
# (el proceso murió entre el commit de la venta y el callback).
BACKEND_PENDING_NOTIFY_GRACE_MINUTES = 5
BACKEND_SKIPPED_MSG = ('No se intentó: falló la notificación de otra reserva de la misma '
                       'orden. Se reintenta por cron.')


def _run_backend_payment_postcommit(registry, uid, context, pending):
    """Callback de cr.postcommit: avisa al backend el pago de las reservas.

    Corre cuando la venta YA está guardada (después del commit), con su propio
    cursor. Recibe solo el registry, el uid, el contexto y los ids (nunca
    recordsets: los del env original son de un cursor que ya terminó).
    Nunca lanza: la venta ya está guardada y un error aquí no debe llegar al
    POS. Lo que no se pueda avisar queda en 'error' (o en 'pending_notify') y
    lo toma el cron.
    """
    ids = list(dict.fromkeys(pending.get('ids') or []))
    if not ids:
        return
    try:
        with registry.cursor() as cr:
            env = api.Environment(cr, uid, context)
            Reservation = env['rehalife.reservation']
            failed = False
            for reservation_id in ids:
                try:
                    reservation = Reservation._lock_for_backend_notify(reservation_id)
                    if not reservation:
                        # La tiene otro proceso (cron/botón), ya está
                        # sincronizada o su orden no quedó pagada.
                        cr.commit()
                        continue
                    if failed:
                        reservation.write({
                            'backend_sync_state': 'error',
                            'backend_sync_error': BACKEND_SKIPPED_MSG,
                        })
                    elif not reservation._notify_backend_payment():
                        failed = True
                    cr.commit()
                except Exception:
                    cr.rollback()
                    failed = True
                    _logger.exception(
                        '[POS] Error al notificar al backend el pago de la reserva id=%s '
                        '(queda para el cron).', reservation_id,
                    )
    except Exception:
        _logger.exception(
            '[POS] Error en el aviso de pago al backend después del commit (reservas %s). '
            'La venta está guardada; el cron reintenta.', ids,
        )


class RehalifeReservation(models.Model):
    _name = 'rehalife.reservation'
    _description = 'Reserva Rehalife'
    _order = 'reservation_date desc'

    # ── Campos existentes (no tocar) ─────────────────────────────────────────
    external_id         = fields.Char(string='ID Externo', required=True, index=True)
    partner_id          = fields.Many2one('res.partner', string='Paciente', required=True)
    reservation_date    = fields.Date(string='Fecha')
    reservation_time    = fields.Char(string='Hora')
    status              = fields.Selection([
        ('PENDING',         'Pendiente'),
        ('IN_ROOM',         'En Sala'),
        ('IN_CONSULTATION', 'En Consulta'),
        ('COMPLETED',       'Completada'),
        ('CANCELLED',       'Cancelada'),
        ('NO_SHOW',         'No asistió'),
    ], string='Estado', default='PENDING')
    attention_type  = fields.Char(string='Tipo de Atención')
    sub_specialty   = fields.Char(string='Sub-especialidad')
    service_type_external_id = fields.Char(string='ID Externo Tipo de Servicio')
    service_type_name        = fields.Char(string='Tipo de Servicio')
    branch_name     = fields.Char(string='Sucursal')
    # Sucursal como registro real (FASE 1). branch_name se conserva: lo usan el
    # POS (reservation_button.js) y las vistas.
    branch_id       = fields.Many2one(
        'rehalife.branch', string='Sucursal (ref.)',
        index=True, ondelete='restrict',
    )
    doctor_name     = fields.Char(string='Doctor')
    notes           = fields.Text(string='Notas')
    diagnosis       = fields.Text(string='Diagnóstico')

    # ── Reestructuración CORE oct-2026 (solo informativos, todos opcionales) ──
    # La reserva dura lo que dura su tipo de servicio y ocupa un consultorio.
    # El consultorio va como Char (id + nombre del backend): en Odoo no hay
    # modelo de consultorio y no hace falta para facturar ni cobrar. Las
    # reservas anteriores a la reestructuración quedan en blanco.
    end_time                = fields.Char(string='Hora Fin')
    duration_minutes        = fields.Integer(string='Duración (min)')
    environment_external_id = fields.Char(string='ID Externo Consultorio')
    environment_name        = fields.Char(string='Consultorio')

    # ── Campos de facturación (invoice clásico — se mantiene por compatibilidad)
    invoice_id      = fields.Many2one('account.move', string='Factura', readonly=True)
    invoice_status  = fields.Selection([
        ('pending',  'Pendiente de Pago'),
        ('invoiced', 'Facturada'),
        ('paid',     'Pagada'),
        ('cancelled','Cancelada'),
    ], string='Estado de Factura', default='pending')

    # ── Monto pagado (solo informativo, importación de respaldo) ────────────
    paid_amount = fields.Float(
        string='Monto Pagado (Importado)', readonly=True, digits=(16, 2),
    )

    # ── Campos POS (nuevos) ──────────────────────────────────────────────────
    pos_order_id = fields.Many2one(
        'pos.order',
        string='Orden POS',
        readonly=True,
        ondelete='set null',
    )

    pos_order_ref = fields.Char(
        string='Ref. Orden POS',
        compute='_compute_pos_order_info',
        store=False,
    )

    pos_order_state_label = fields.Char(
        string='Estado Orden POS',
        compute='_compute_pos_order_info',
        store=False,
    )

    # ── Pagos anticipados (Fase 2) ───────────────────────────────────────────
    pos_paid_amount = fields.Float(
        string='Monto Pagado (POS)', readonly=True, digits=(16, 2), copy=False,
        help='Lo que se cobró por esta reserva en el POS: total de su línea '
             '(con impuestos) dividido entre las reservas que cubre la línea.',
    )
    pos_order_line_ids = fields.Many2many(
        'pos.order.line',
        'rehalife_pos_line_reservation_rel',
        'reservation_id', 'line_id',
        string='Líneas POS', readonly=True, copy=False,
    )
    alerta_pagada_cancelada = fields.Boolean(
        string='Pagada pero Cancelada/No asistió', readonly=True, copy=False,
        help='Llegó CANCELLED o NO_SHOW desde Rehalife para una reserva ya '
             'pagada. El pago no se devuelve: hay que reprogramarla en Rehalife '
             'y luego marcar la alerta como revisada.',
    )

    nc_error = fields.Char(
        string='Error al Generar Nota de Conformidad', readonly=True, copy=False,
    )

    # ── Sincronización del pago con el backend Next.js ───────────────────────
    # 'pending_notify': pagada en el POS; el aviso al backend sale DESPUÉS del
    # commit de la venta (_register_backend_payment_postcommit). Si el proceso
    # muere antes de avisar, el cron la toma pasados 5 minutos.
    backend_sync_state = fields.Selection([
        ('draft',  'Pendiente'),
        ('pending_notify', 'Por notificar'),
        ('synced', 'Sincronizado'),
        ('error',  'Error'),
    ], string='Estado Sync. Backend', default='draft', readonly=True)
    backend_sync_error = fields.Text(string='Error de Sync. Backend', readonly=True)
    backend_last_sync  = fields.Datetime(string='Última Sync. Backend', readonly=True)

    @api.depends('pos_order_id', 'pos_order_id.state', 'pos_order_id.name')
    def _compute_pos_order_info(self):
        STATE_LABELS = {
            'draft': 'Borrador',
            'paid': 'Pagado',
            'done': 'Completado',
            'invoiced': 'Facturado',
            'cancel': 'Cancelado',
        }
        for rec in self:
            if rec.pos_order_id:
                rec.pos_order_ref = rec.pos_order_id.name or ''
                rec.pos_order_state_label = STATE_LABELS.get(
                    rec.pos_order_id.state, rec.pos_order_id.state or ''
                )
            else:
                rec.pos_order_ref = ''
                rec.pos_order_state_label = ''


    # ─── Helper: producto Consulta (sin taxes) ───────────────────────────────
    def _get_or_create_consulta_product(self):
        Product = self.env['product.product']
        product = Product.search(
            [('name', '=', 'Consulta'), ('active', '=', True)],
            limit=1,
        )
        if product:
            return product

        template = self.env['product.template'].create({
            'name':          'Consulta',
            'type':          'service',
            'list_price':    0.0,
            'sale_ok':       True,
            'purchase_ok':   False,
            'available_in_pos': True,
            'taxes_id':      [(5, 0, 0)],
        })
        return Product.search(
            [('product_tmpl_id', '=', template.id)],
            limit=1,
        )

    # ─── Helper: obtener sesión POS abierta ──────────────────────────────────
    def _get_open_pos_session(self):
        """
        Retorna la primera sesión POS abierta.
        Lanza UserError si no hay ninguna activa.
        """
        session = self.env['pos.session'].search(
            [('state', '=', 'opened')],
            limit=1,
        )
        if not session:
            raise UserError(
                'No hay ninguna sesión del Punto de Venta abierta.\n'
                'Por favor abre una sesión en POS antes de enviar la orden.'
            )
        return session

    # ─── Ver la orden POS vinculada ──────────────────────────────────────────
    def action_view_pos_order(self):
        self.ensure_one()
        if not self.pos_order_id:
            raise UserError('Esta reserva no tiene orden POS vinculada.')
        return {
            'type':      'ir.actions.act_window',
            'res_model': 'pos.order',
            'res_id':    self.pos_order_id.id,
            'view_mode': 'form',
            'target':    'current',
        }

    # ─── Notificar el pago al backend Next.js (usado por POS y por el botón
    #     de reintento manual) ─────────────────────────────────────────────
    def _notify_backend_payment(self):
        """
        Notifica el pago/facturación de la reserva al backend Next.js y
        actualiza los campos de estado de sincronización según el resultado.
        No relanza la excepción: nunca debe bloquear el flujo del POS.
        """
        self.ensure_one()
        if not self.pos_order_id:
            self.write({
                'backend_sync_state': 'error',
                'backend_sync_error': 'La reserva no tiene una orden POS asociada.',
            })
            return False

        paid_amount = self._get_backend_paid_amount()
        invoiced = bool(self.pos_order_id.to_invoice)

        try:
            self.env['rehalife.api'].register_payment(
                reservation_id=self.external_id,
                paid_amount=paid_amount,
                invoiced=invoiced,
            )
            self.write({
                'backend_sync_state': 'synced',
                'backend_sync_error': False,
                'backend_last_sync': fields.Datetime.now(),
            })
            _logger.info(
                '[POS] ✅ Pago notificado a Next.js | Reserva: %s', self.external_id,
            )
            return True
        except Exception as e:
            self.write({
                'backend_sync_state': 'error',
                'backend_sync_error': str(e),
            })
            _logger.warning(
                '[POS] ⚠️ No se pudo notificar el pago a Next.js | '
                'Reserva: %s | Error: %s',
                self.external_id, str(e),
            )
            return False

    @api.model
    def _lock_for_backend_notify(self, reservation_id):
        """Bloquea la reserva (FOR UPDATE SKIP LOCKED) si sigue pendiente de
        avisar al backend: backend_sync_state en pending_notify/error, pagada
        y con su orden POS pagada. Devuelve el registro, o un recordset vacío
        si otro proceso la tiene bloqueada o ya no corresponde avisar.

        Evita que el aviso postcommit, el cron y el botón de reintento avisen
        dos veces la misma reserva. El bloqueo dura hasta el commit/rollback
        de la transacción que lo pidió.
        """
        self.env.cr.execute(
            """
            SELECT r.id
              FROM rehalife_reservation r
              JOIN pos_order o ON o.id = r.pos_order_id
             WHERE r.id = %s
               AND r.backend_sync_state IN %s
               AND r.invoice_status = 'paid'
               AND o.state IN %s
               FOR UPDATE OF r SKIP LOCKED
            """,
            (reservation_id, BACKEND_NOTIFY_STATES, BACKEND_NOTIFY_ORDER_STATES),
        )
        row = self.env.cr.fetchone()
        if not row:
            return self.browse()
        reservation = self.browse(row[0])
        # Lo leído antes del bloqueo puede estar viejo en la caché.
        reservation.invalidate_recordset()
        return reservation

    def _register_backend_payment_postcommit(self):
        """Deja estas reservas en 'pending_notify' y programa el aviso al
        backend para DESPUÉS del commit de la transacción actual.

        Si la transacción se deshace (p. ej. falla la factura después del
        pago), Odoo vacía cr.postcommit en el rollback y el aviso nunca sale:
        el backend no registra un pago que Odoo no tiene. Un solo callback
        por transacción (clave en cr.postcommit.data); las llamadas
        siguientes solo agregan ids.
        """
        if not self:
            return
        self.write({
            'backend_sync_state': 'pending_notify',
            'backend_sync_error': False,
        })
        cr = self.env.cr
        pending = cr.postcommit.data.get(BACKEND_NOTIFY_POSTCOMMIT_KEY)
        if pending is None:
            pending = {'ids': []}
            cr.postcommit.data[BACKEND_NOTIFY_POSTCOMMIT_KEY] = pending
            registry = self.env.registry
            uid = self.env.uid
            context = {
                key: self.env.context[key]
                for key in ('lang', 'tz', 'allowed_company_ids')
                if key in self.env.context
            }
            cr.postcommit.add(
                lambda: _run_backend_payment_postcommit(registry, uid, context, pending)
            )
        pending['ids'].extend(self.ids)

    def _get_backend_paid_amount(self):
        """Monto de ESTA reserva para register-payment.

        Desde la Fase 2 sale de pos_paid_amount (lo escribe
        pos.order._sync_rehalife_reservation). Reservas cobradas antes, sin
        ese dato: total de su línea (Many2one histórico) / qty; si tampoco
        hay línea, el total de la orden, como antes.
        """
        self.ensure_one()
        # sudo(): solo lectura de las líneas POS (el reintento manual lo puede
        # pulsar un administrador de Rehalife sin permisos del POS).
        rec = self.sudo()
        if rec.pos_paid_amount or rec.pos_order_line_ids:
            return rec.pos_paid_amount
        line = rec.pos_order_id.lines.filtered(
            lambda l: l.rehalife_reservation_id == rec and l.qty > 0
        )[:1]
        if line:
            return line.price_subtotal_incl / line.qty
        return rec.pos_order_id.amount_total or 0.0

    @api.model
    def _cron_retry_backend_payment(self, limit=20, max_consecutive_failures=3):
        """Cron: reintenta register-payment en reservas pagadas en el POS
        cuya notificación al backend falló ('error') o nunca salió
        ('pending_notify' con más de 5 minutos: el proceso murió entre el
        commit de la venta y el aviso postcommit).

        Lote chico y corte tras varios fallos seguidos: si el backend está
        caído, cada llamada espera hasta 15 s y no tiene sentido seguir. Cada
        intento actualiza write_date, así que la siguiente corrida empieza
        por las que llevan más tiempo sin reintentarse.
        """
        limite_pendientes = fields.Datetime.now() - timedelta(
            minutes=BACKEND_PENDING_NOTIFY_GRACE_MINUTES)
        reservations = self.search([
            ('invoice_status', '=', 'paid'),
            ('pos_order_id', '!=', False),
            '|',
            ('backend_sync_state', '=', 'error'),
            '&',
            ('backend_sync_state', '=', 'pending_notify'),
            ('write_date', '<', limite_pendientes),
        ], order='write_date asc, id asc', limit=limit)
        ok = failures = 0
        for reservation_id in reservations.ids:
            # SKIP LOCKED: si el aviso postcommit o el botón la están
            # procesando, se salta. Commit por reserva para soltar el bloqueo
            # y no perder lo ya avisado si una llamada posterior falla.
            reservation = self._lock_for_backend_notify(reservation_id)
            if not reservation:
                self.env.cr.commit()
                continue
            success = reservation._notify_backend_payment()
            self.env.cr.commit()
            if success:
                ok += 1
                failures = 0
                continue
            failures += 1
            if failures >= max_consecutive_failures:
                _logger.warning(
                    '[Cron] Reintento de pagos cortado tras %s fallos seguidos.', failures,
                )
                break
        _logger.info(
            '[Cron] Reintento de pagos al backend: %s de %s reserva(s) sincronizadas.',
            ok, len(reservations),
        )

    def action_marcar_alerta_revisada(self):
        """Botón: apaga la alerta "pagada pero cancelada" (manual, Fase 2)."""
        self.write({'alerta_pagada_cancelada': False})
        return {'type': 'ir.actions.client', 'tag': 'soft_reload'}

    def action_retry_backend_sync(self):
        """
        Botón: reintenta manualmente la notificación de pago al backend.

        Muestra un mensaje de éxito/error y además refresca la vista actual
        (lista o formulario) encadenando un 'soft_reload' en el parámetro
        'next' de la notificación, para no depender de que el usuario
        recargue la página manualmente.
        """
        self.ensure_one()
        # Mismo bloqueo que el aviso postcommit y el cron: no se avisa dos
        # veces una reserva que otro proceso está notificando.
        reservation = self._lock_for_backend_notify(self.id)
        if not reservation:
            self.invalidate_recordset(['backend_sync_state'])
            message = (
                'La reserva ya está sincronizada con el backend.'
                if self.backend_sync_state == 'synced' else
                'No se puede reintentar ahora: la reserva no está pendiente de aviso, su '
                'orden POS no está pagada o se está notificando en este momento. '
                'Recarga y vuelve a intentar.'
            )
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Sin cambios',
                    'message': message,
                    'type': 'warning',
                    'sticky': False,
                    'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
                },
            }
        success = reservation._notify_backend_payment()

        if success:
            params = {
                'title': 'Sincronización exitosa',
                'message': 'El pago fue notificado correctamente al backend Rehalife.',
                'type': 'success',
                'sticky': False,
            }
        else:
            params = {
                'title': 'Error de sincronización',
                'message': self.backend_sync_error or 'No se pudo notificar el pago al backend.',
                'type': 'danger',
                'sticky': True,
            }

        params['next'] = {'type': 'ir.actions.client', 'tag': 'soft_reload'}

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': params,
        }

    # ─── Sincronizar estado de pago desde la orden POS ───────────────────────
    def _sync_pos_payment_state(self):
        """
        Llama esto desde un cron o desde el webhook para reflejar
        si la orden POS ya fue pagada.
        """
        for rec in self:
            if not rec.pos_order_id:
                continue
            if rec.pos_order_id.state in ('paid', 'done', 'invoiced'):
                rec.invoice_status = 'paid'
            elif rec.pos_order_id.state == 'cancel':
                rec.invoice_status = 'pending'

    # ─── (Se mantiene por compatibilidad con el flujo antiguo) ───────────────
    def action_create_invoice(self):
        """Crea account.move clásico — mantenido por compatibilidad."""
        self.ensure_one()
        if self.status in ('CANCELLED', 'NO_SHOW'):
            raise UserError('No se puede facturar una reserva cancelada o con ausencia.')
        if self.invoice_id:
            raise UserError(f'Esta reserva ya tiene la factura {self.invoice_id.name}.')
        if self.invoice_status in ('invoiced', 'paid'):
            raise UserError('Esta reserva ya fue facturada o pagada.')

        product = self._get_or_create_consulta_product()
        invoice_vals = {
            'move_type':    'out_invoice',
            'partner_id':   self.partner_id.id,
            'invoice_date': self.reservation_date,
            'state':        'draft',
            'invoice_line_ids': [(0, 0, {
                'product_id': product.id,
                'name':       f'Consulta — {self.sub_specialty or "General"}',
                'quantity':   1,
                'price_unit': product.list_price or 0.0,
                'tax_ids':    [(5, 0, 0)],
            })],
        }
        invoice = self.env['account.move'].create(invoice_vals)
        self.write({'invoice_id': invoice.id, 'invoice_status': 'invoiced'})
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'res_id': invoice.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_view_invoice(self):
        """Abre la factura clásica vinculada (compatibilidad)."""
        self.ensure_one()
        if not self.invoice_id:
            raise UserError('Esta reserva no tiene factura vinculada.')
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'res_id': self.invoice_id.id,
            'view_mode': 'form',
            'target': 'current',
        }

    @staticmethod
    def _core_oct2026_vals(source, keys):
        """Campos de la reestructuración CORE oct-2026, tolerando null.

        `keys` = (end_time, duration_minutes, environment_id, environment_name)
        tal como se llaman en `source`. Solo se devuelven las claves que vienen
        en el payload: un cliente que todavía no las manda no borra lo que ya
        estaba guardado.
        """
        end_key, duration_key, env_id_key, env_name_key = keys
        out = {}
        if end_key in source:
            out['end_time'] = source.get(end_key) or False
        if duration_key in source:
            try:
                out['duration_minutes'] = int(source.get(duration_key) or 0)
            except (TypeError, ValueError):
                out['duration_minutes'] = 0
        if env_id_key in source:
            out['environment_external_id'] = source.get(env_id_key) or False
        if env_name_key in source:
            out['environment_name'] = source.get(env_name_key) or False
        return out

    @api.model
    def sync_from_nextjs(self, vals: dict):
        """
        Crea o actualiza una reserva recibida desde Next.js.
        """
        external_id = vals.get('external_id')
        if not external_id:
            raise UserError('external_id es requerido para sincronizar una reserva.')

        # Paciente: incluye archivados; si no está en Odoo lo trae del backend
        # (Fase 2, P3-A). Ver res.partner._rehalife_obtener_paciente.
        partner = self.env['res.partner']._rehalife_obtener_paciente(
            vals.get('patient_external_id'))

        # Mapeo de valores
        write_vals = {
            'partner_id': partner.id,
            'reservation_date': vals.get('date'),
            'reservation_time': vals.get('time'),
            'status': vals.get('status', 'PENDING'),
            'attention_type': vals.get('attention_type'),
            'sub_specialty': vals.get('sub_specialty'),
            'service_type_external_id': vals.get('service_type_external_id'),
            'service_type_name': vals.get('service_type_name'),
            'branch_name': vals.get('branch_name'),
            'doctor_name': vals.get('doctor_name'),
            'notes': vals.get('notes'),
            'diagnosis': vals.get('diagnosis'),
        }
        write_vals.update(self._core_oct2026_vals(
            vals,
            ('end_time', 'duration_minutes', 'environment_external_id', 'environment_name'),
        ))

        # Sucursal: solo se escribe si se pudo resolver. Si el payload no trae
        # datos de sucursal, no se toca el branch_id que ya tuviera la reserva.
        branch = self.env['rehalife.branch'].sudo()._get_or_create_from_external(
            vals.get('branch_external_id'), vals.get('branch_name'),
        )
        if branch:
            write_vals['branch_id'] = branch.id

        # Buscar si ya existe. Con bloqueo por external_id si no está: webhook,
        # lote e importación simultáneos no crean dos veces la misma reserva.
        existing = buscar_para_crear(
            self.env, self._name, 'external_id', external_id, 'reservation')

        if existing:
            new_status = write_vals['status']

            # Un estado final no se pisa: si llega otro estado (p. ej. un
            # IN_ROOM atrasado sobre una reserva ya cancelada), se ignora. Se
            # devuelve 'id' igual porque el override de rehalife_seguros lo usa.
            if existing.status in TERMINAL_STATUSES and new_status != existing.status:
                _logger.warning(
                    '[Webhook] Reserva %s ya está en %s: se ignora el cambio a %s.',
                    external_id, existing.status, new_status,
                )
                return {
                    'success': True,
                    'id': existing.id,
                    'action': 'ignored_terminal',
                    'external_id': external_id,
                }

            # Al cancelarse o marcarse "No asistió" deja de ser cobrable en el
            # POS. Lo ya cobrado o facturado no se toca: el pago no se devuelve.
            if (new_status in ('CANCELLED', 'NO_SHOW')
                    and existing.status not in ('CANCELLED', 'NO_SHOW')):
                if existing.invoice_status in ('paid', 'invoiced'):
                    # Pagos anticipados, Fase 2: se acepta el estado pero se
                    # marca la alerta para que un administrador la reprograme.
                    if existing.invoice_status == 'paid':
                        write_vals['alerta_pagada_cancelada'] = True
                    _logger.warning(
                        '[Webhook] Reserva pagada recibida como cancelada: %s '
                        '(invoice_status=%s, status=%s). No se cambia el cobro.',
                        external_id, existing.invoice_status, new_status,
                    )
                elif existing.invoice_status == 'pending' and not existing.pos_order_id:
                    write_vals['invoice_status'] = 'cancelled'

            existing.write(write_vals)
            _logger.info('[Webhook] Reserva actualizada: %s', external_id)
            return {
                'success': True,
                'id': existing.id,
                'action': 'updated',
                'external_id': external_id,
            }
        else:
            write_vals['external_id'] = external_id
            # Llega ya cancelada (importación o webhook perdido): no es cobrable.
            if write_vals['status'] in ('CANCELLED', 'NO_SHOW'):
                write_vals['invoice_status'] = 'cancelled'
            new_rec = self.create(write_vals)
            _logger.info('[Webhook] Reserva creada: %s', external_id)
            return {
                'success': True,
                'id': new_rec.id,
                'action': 'created',
                'external_id': external_id,
            }

    @api.model
    def sync_batch_from_nextjs(self, vals_list):
        """Sincroniza varias reservas en una sola llamada (Pagos anticipados,
        Fase 1: reservas recurrentes / en lote creadas desde Next.js).

        Llama a self.sync_from_nextjs (no a super) para que cada elemento pase
        también por el override de rehalife_seguros (modalidad, aseguradora,
        NC). Cada reserva va en su propio savepoint: si una falla (p. ej. el
        paciente todavía no está en Odoo), se revierte solo esa y las demás
        siguen.

        Devuelve una lista, en el mismo orden recibido, de
        {external_id, ok, action, id, error}.
        """
        results = []
        for vals in vals_list or []:
            if not isinstance(vals, dict):
                results.append({
                    'external_id': None, 'ok': False, 'action': None, 'id': None,
                    'error': 'Elemento inválido: se esperaba un objeto.',
                })
                continue
            external_id = vals.get('external_id')
            try:
                with self.env.cr.savepoint():
                    result = self.sync_from_nextjs(vals)
                results.append({
                    'external_id': external_id,
                    'ok': True,
                    'action': result.get('action'),
                    'id': result.get('id'),
                    'error': None,
                })
            except Exception as e:
                if es_error_de_concurrencia(e):
                    # Otra transacción creó un registro en paralelo: se
                    # reintenta el lote completo (es idempotente).
                    raise
                _logger.warning(
                    '[Webhook] Lote: no se pudo sincronizar la reserva %s: %s',
                    external_id, str(e),
                )
                results.append({
                    'external_id': external_id, 'ok': False, 'action': None, 'id': None,
                    'error': str(e),
                })
        return results

    @staticmethod
    def _nextjs_vals_desde_backend(raw):
        """Convierte una reserva de GET /reservations (forma del backend) al
        payload del webhook /rehalife/reservation/sync (el mismo que arma
        Next en toSyncReservationDto). Así la importación pasa por
        sync_from_nextjs y por el override de rehalife_seguros."""
        patient = raw.get('patient') or {}
        doctor = raw.get('doctor') or {}
        branch = raw.get('branch') or {}
        insurer = raw.get('insuranceProvider') or {}
        vals = {
            'external_id': raw.get('id'),
            'patient_external_id': patient.get('id'),
            'date': (raw.get('date') or '')[:10] or False,
            'time': raw.get('time'),
            'status': raw.get('status') or 'PENDING',
            'attention_type': raw.get('attentionType'),
            'sub_specialty': raw.get('subSpecialtyName'),
            'service_type_external_id': raw.get('serviceTypeId'),
            'service_type_name': raw.get('serviceType'),
            'branch_external_id': raw.get('branchId') or branch.get('id'),
            'branch_name': raw.get('branchName') or branch.get('name'),
            'doctor_name': doctor.get('fullName'),
            'notes': raw.get('notes'),
            'diagnosis': raw.get('diagnosis'),
            'modality_type': raw.get('modalityType'),
            'insurance_provider_external_id': (
                insurer.get('id') if isinstance(insurer, dict) else None
            ) or raw.get('insuranceProviderId'),
        }
        # Solo las claves que vienen (mismo criterio que _core_oct2026_vals).
        for origen, destino in (('endTime', 'end_time'),
                                ('durationMinutes', 'duration_minutes'),
                                ('environmentId', 'environment_external_id'),
                                ('environmentName', 'environment_name')):
            if origen in raw:
                vals[destino] = raw.get(origen)
        return vals

    @api.model
    def import_from_nextjs(self, raw: dict):
        """
        Importa una reserva de GET /reservations, de CUALQUIER estado (Fase 2,
        P4-A). La convierte al formato del webhook y llama a sync_from_nextjs:
        mismo paciente a demanda, misma protección de estados finales, mismo
        override de rehalife_seguros (modalidad, aseguradora, NC solo en
        COMPLETED de seguro).

        Idempotente: no duplica (bloqueo por external_id) y no toca reservas
        ya pagadas o facturadas en Odoo. Pago (lógica de siempre): si el
        backend la da por pagada con monto > 0, se crea pagada o pasa de
        pendiente a pagada con paid_amount.
        """
        external_id = raw.get('id')
        if not external_id:
            raise UserError('La reserva no tiene id.')
        patient = raw.get('patient') or {}
        if not patient.get('id'):
            raise UserError('La reserva %s no tiene patient.id.' % external_id)

        existing = buscar_para_crear(
            self.env, self._name, 'external_id', external_id, 'reservation')
        if existing:
            # Nunca pisar si Odoo ya generó una factura o avanzó a invoiced
            if existing.invoice_id or existing.invoice_status == 'invoiced':
                _logger.info('[ImportReservations] Omitida %s (ya facturada en Odoo)', external_id)
                return {'action': 'skipped', 'external_id': external_id, 'reason': 'already_invoiced'}
            # Ya está pagada en Odoo, no tocar
            if existing.invoice_status == 'paid':
                _logger.info('[ImportReservations] Omitida %s (ya pagada)', external_id)
                return {'action': 'skipped', 'external_id': external_id, 'reason': 'already_paid'}

        result = self.sync_from_nextjs(self._nextjs_vals_desde_backend(raw))
        record = self.browse(result.get('id'))

        paid = raw.get('paid')
        try:
            paid_amount_val = float(raw.get('paidAmount') or 0)
        except (TypeError, ValueError):
            paid_amount_val = 0.0
        pagada_en_backend = paid is True and paid_amount_val > 0

        sync_action = result.get('action')
        if pagada_en_backend and record and record.invoice_status in ('pending', 'cancelled') \
                and (sync_action == 'created' or record.invoice_status == 'pending'):
            record.write({'invoice_status': 'paid', 'paid_amount': paid_amount_val})
            if sync_action != 'created':
                _logger.info('[ImportReservations] Actualizada a pagada: %s', external_id)
                return {'action': 'updated_to_paid', 'external_id': external_id, 'id': record.id}

        if sync_action == 'created':
            _logger.info('[ImportReservations] Creada: %s (status=%s, invoice_status=%s)',
                         external_id, record.status, record.invoice_status)
            return {'action': 'created', 'external_id': external_id, 'id': record.id}
        if sync_action == 'ignored_terminal':
            return {'action': 'skipped', 'external_id': external_id, 'reason': 'terminal'}
        return {'action': 'updated', 'external_id': external_id, 'id': record.id}

    @api.model
    def _backfill_branch_id(self):
        """Asigna branch_id a reservas antiguas a partir de branch_name.

        Búsqueda EXACTA por nombre en rehalife.branch (no crea sucursales). Un
        write por grupo de nombre, no uno por registro. Los nombres sin
        coincidencia (o con más de una sucursal con ese nombre) se devuelven
        para que el admin cree/corrija la sucursal y vuelva a ejecutarlo.
        """
        Branch = self.env['rehalife.branch'].with_context(active_test=False)
        base_domain = [('branch_id', '=', False), ('branch_name', '!=', False)]
        groups = self._read_group(base_domain, ['branch_name'], ['__count'])

        actualizadas = sin_match = 0
        nombres_sin_match = []
        for branch_name, count in groups:
            branches = Branch.search([('name', '=', branch_name)], limit=2)
            if len(branches) != 1:
                sin_match += count
                nombres_sin_match.append(branch_name)
                continue
            reservations = self.search(base_domain + [('branch_name', '=', branch_name)])
            reservations.write({'branch_id': branches.id})
            actualizadas += len(reservations)

        _logger.info(
            '[Backfill] Sucursales asignadas: %d reservas actualizadas, %d sin match (%s).',
            actualizadas, sin_match, ', '.join(nombres_sin_match) or '-',
        )
        return {
            'actualizadas': actualizadas,
            'sin_match': sin_match,
            'nombres_sin_match': nombres_sin_match,
        }

    # ─── POS: restricción por sucursal (Fase 3) ──────────────────────────────
    @api.model
    def _is_pos_branch_restricted(self):
        """True si el usuario actual es recepcionista restringido por sucursal.

        Mismo criterio que las reglas de la Fase 2: las reglas de grupo se
        combinan con OR, así que un administrador (Rehalife o Ajustes) que
        además sea recepcionista NO queda restringido.
        """
        user = self.env.user
        return (
            user.has_group('rehalife_o18.group_rehalife_receptionist')
            and not user.has_group('rehalife_o18.group_rehalife_admin')
            and not user.has_group('base.group_system')
        )

    @api.model
    def get_pos_branch_info(self):
        """Sucursal del usuario para el diálogo "Reservas" del POS.

        Se consulta con orm.call al abrir el diálogo (no se carga
        rehalife.branch como modelo del POS). Solo informativo: el filtro real
        de las reservas lo hace la regla de registro.
        """
        branch = self.env.user.rehalife_branch_id
        return {
            'restricted': self._is_pos_branch_restricted(),
            'branch_id': branch.id or False,
            'branch_name': branch.sudo().name or '',
        }

    # ─── POS: lista paginada del diálogo "Reservas" (Fase 6, punto 2) ────────
    _POS_DIALOG_FIELDS = [
        'id', 'partner_id', 'reservation_date', 'reservation_time', 'end_time',
        'status', 'sub_specialty', 'doctor_name', 'branch_name', 'environment_name',
        'service_type_external_id', 'service_type_name',
        'invoice_status', 'pos_paid_amount', 'paid_amount', 'pos_order_id',
    ]
    _POS_DIALOG_ORDER = 'reservation_date asc, reservation_time asc, id asc'
    _POS_DIALOG_PAGE = 20
    _POS_DIALOG_MAX_PAGE = 200

    @staticmethod
    def _pos_group_key(ext_id, name):
        """Clave del grupo por servicio (mismo criterio que usaba el diálogo:
        external_id del servicio, o su nombre si no tiene)."""
        if ext_id:
            return 'ext:%s' % ext_id
        if name:
            return 'name:%s' % name
        return 'none'

    @staticmethod
    def _pos_group_domain(key):
        if key.startswith('ext:'):
            return [('service_type_external_id', '=', key[4:])]
        if key.startswith('name:'):
            return [
                ('service_type_external_id', '=', False),
                ('service_type_name', '=', key[5:]),
            ]
        return [
            ('service_type_external_id', '=', False),
            ('service_type_name', '=', False),
        ]

    @staticmethod
    def _pos_visible(invoice_status, status, include_paid):
        """Reservas que lista el diálogo: las cobrables (pendientes de pago) y,
        con "Mostrar pagadas", las pagadas que aún no se completaron. Las
        pagadas y COMPLETED no se muestran nunca."""
        if invoice_status == 'pending':
            return True
        return bool(include_paid) and invoice_status == 'paid' and status != 'COMPLETED'

    @api.model
    def get_pos_reservations(self, partner_id, include_paid=False, group_key=None,
                             offset=0, limit=None):
        """Reservas de un paciente para el diálogo "Reservas" del POS, filtradas
        y paginadas en el servidor (no se cargan todas en el POS).

        - Base: reservas del paciente sin CANCELLED/NO_SHOW. La regla de registro
          de sucursal aplica (sin sudo: search y _read_group la respetan).
        - Visibles: invoice_status='pending'; con include_paid, además las
          'paid' cuyo status no sea COMPLETED. Orden: fecha y hora ascendente.
        - Por grupo (servicio): las `limit` (20) más próximas desde `offset`.
          Con `group_key` solo se devuelve ese grupo ("Ver más").
        - Contadores (total / pagadas / pendientes) sobre TODAS las reservas
          activas del paciente en ese servicio, no solo las cargadas.
        - `charge`: get_pos_charge_info de las pendientes devueltas (None si
          falló; el diálogo las muestra como "Sin datos de cobro").

        Devuelve {'groups': [{key, name, total, paid, pending, visible,
        loaded, has_more, reservations}], 'charge': {...} | None}.
        """
        try:
            partner_id = int(partner_id)
            offset = max(0, int(offset or 0))
            limit = int(limit or self._POS_DIALOG_PAGE)
        except (TypeError, ValueError):
            raise UserError('Parámetros inválidos para listar las reservas.')
        limit = min(max(limit, 1), self._POS_DIALOG_MAX_PAGE)
        include_paid = bool(include_paid)

        base = [
            ('partner_id', '=', partner_id),
            ('status', 'not in', ['CANCELLED', 'NO_SHOW']),
        ]
        if group_key:
            base = base + self._pos_group_domain(group_key)

        # Contadores de todo el paciente (o del grupo pedido) en una consulta.
        counts = {}
        rows = self._read_group(
            base,
            groupby=['service_type_external_id', 'service_type_name',
                     'invoice_status', 'status'],
            aggregates=['__count'],
        )
        for ext_id, name, invoice_status, status, count in rows:
            key = self._pos_group_key(ext_id, name)
            if group_key and key != group_key:
                continue
            group = counts.setdefault(key, {
                'key': key, 'name': '', 'total': 0, 'paid': 0, 'pending': 0, 'visible': 0,
            })
            if name and not group['name']:
                group['name'] = name
            group['total'] += count
            if invoice_status == 'paid':
                group['paid'] += count
            elif invoice_status == 'pending':
                group['pending'] += count
            if self._pos_visible(invoice_status, status, include_paid):
                group['visible'] += count

        if include_paid:
            visible_domain = [
                '|', ('invoice_status', '=', 'pending'),
                '&', ('invoice_status', '=', 'paid'), ('status', '!=', 'COMPLETED'),
            ]
        else:
            visible_domain = [('invoice_status', '=', 'pending')]

        groups = []
        pending_ids = []
        for key, group in counts.items():
            if not group['visible']:
                continue
            records = self.search(
                base + self._pos_group_domain(key) + visible_domain,
                order=self._POS_DIALOG_ORDER, offset=offset, limit=limit,
            )
            reservations = records.read(self._POS_DIALOG_FIELDS)
            pending_ids += [r['id'] for r in reservations if r['invoice_status'] == 'pending']
            loaded = offset + len(reservations)
            groups.append(dict(
                group,
                name=group['name'] or '(sin servicio)',
                loaded=loaded,
                has_more=loaded < group['visible'],
                reservations=reservations,
            ))

        # Grupos ordenados por su reserva más próxima (como antes en el POS).
        def _first_key(group):
            first = group['reservations'][0] if group['reservations'] else {}
            return (
                str(first.get('reservation_date') or '9999-12-31'),
                first.get('reservation_time') or '99:99',
                group['name'],
            )
        groups.sort(key=_first_key)

        charge = {}
        if pending_ids:
            try:
                with self.env.cr.savepoint():
                    charge = self.get_pos_charge_info(pending_ids)
            except Exception:
                _logger.exception('[POS Reservas] No se pudieron calcular los datos de cobro')
                charge = None
        return {'groups': groups, 'charge': charge}

    # ─── POS: estado del servicio de la reserva ──────────────────────────────
    # Orden de "cercanía" a estar listo: si un servicio tiene varias variantes
    # se informa la mejor. Por producto, las fallas se priorizan
    # not_found > not_in_pos > not_homologated (ver _pos_product_status).
    _POS_SERVICE_STATUS_RANK = {'ready': 0, 'not_homologated': 1, 'not_in_pos': 2}

    @staticmethod
    def _pos_product_status(product):
        if not product:
            return 'not_found'
        if not product.available_in_pos:
            return 'not_in_pos'
        # siat_homologado: campo calculado de alpha_siat (product.template).
        if not product.siat_homologado:
            return 'not_homologated'
        return 'ready'

    @api.model
    def get_pos_service_status(self, reservation_ids):
        """Estado del servicio de cada reserva para cobrarla en el POS.

        Devuelve {reservation_id: {status, product_id, product_name, list_price,
        message}} en una sola llamada (un solo search de productos para todas).
        Sin sudo(): solo se aceptan reservas que el usuario ya puede ver.
        Se busca el producto con el mismo criterio de siempre
        (product_tmpl_id.rehalife_external_id = service_type_external_id,
        producto activo).
        """
        reservations = self.browse(reservation_ids or []).exists()
        ext_ids = list({
            r.service_type_external_id for r in reservations if r.service_type_external_id
        })

        best_by_ext = {}
        if ext_ids:
            products = self.env['product.product'].search(
                [('product_tmpl_id.rehalife_external_id', 'in', ext_ids)], order='id',
            )
            for product in products:
                ext_id = product.product_tmpl_id.rehalife_external_id
                current = best_by_ext.get(ext_id)
                rank = self._POS_SERVICE_STATUS_RANK[self._pos_product_status(product)]
                if not current or rank < self._POS_SERVICE_STATUS_RANK[self._pos_product_status(current)]:
                    best_by_ext[ext_id] = product

        messages = {
            'not_found': 'No existe un producto en Odoo para el servicio %s.',
            'not_in_pos': 'El servicio %s no está disponible en el Punto de Venta.',
            'not_homologated': 'El servicio %s no está homologado para SIAT.',
        }
        result = {}
        for reservation in reservations:
            product = best_by_ext.get(reservation.service_type_external_id) \
                or self.env['product.product']
            status = self._pos_product_status(product)
            service_name = (
                reservation.service_type_name
                or reservation.service_type_external_id
                or '(sin servicio)'
            )
            ready = status == 'ready'
            result[reservation.id] = {
                'status': status,
                'product_id': product.id if ready else False,
                'product_name': product.name or '',
                # Mismo precio de lista que usaba el cobro (sin cambios en montos).
                'list_price': product.list_price if ready else 0.0,
                'message': messages[status] % service_name if not ready else '',
            }
        return result
    # ─── POS: qué y cuánto se cobra por reserva (Pagos anticipados, Fase 3) ──
    @api.model
    def get_pos_charge_info(self, reservation_ids):
        """Datos de cobro de cada reserva para el diálogo "Reservas" del POS y
        para la validación del servidor (pos.order.line).

        Devuelve {reservation_id: {status, product_id, product_name,
        list_price, message, price_unit, chargeable, reason, enforce_price,
        modalidad, insurer_amount, coverage_pct, line_note}}.

        Base (particular): precio = precio de lista del producto del servicio;
        cobrable solo si el servicio está 'ready'. rehalife_seguros lo extiende
        para las reservas de seguro (copago del paciente). Con
        `enforce_price` = True la línea del POS debe tener exactamente
        `price_unit` (tolerancia 0.01), lo valida el servidor al pagar.
        """
        status = self.get_pos_service_status(reservation_ids)
        result = {}
        for rid, info in status.items():
            ready = info['status'] == 'ready'
            result[rid] = dict(
                info,
                price_unit=info['list_price'] if ready else 0.0,
                chargeable=ready,
                reason=info['message'],
                enforce_price=False,
                modalidad='particular',
                insurer_amount=0.0,
                coverage_pct=0.0,
                line_note='',
            )
        return result
