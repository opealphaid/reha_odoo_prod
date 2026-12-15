# -*- coding: utf-8 -*-
import logging
import time
from datetime import date, datetime, timedelta
from odoo import models, fields, api
from odoo.exceptions import UserError, ValidationError

from .rehalife_sync_lock import buscar_para_crear, es_error_de_concurrencia

_logger = logging.getLogger(__name__)


def _faltantes_paciente(valor):
    """Etiquetas de los campos obligatorios de paciente vacíos. `valor(campo)`
    devuelve el valor (de un registro o de los vals a punto de escribirse):
    así la constraint y la sincronización usan la misma lista."""
    missing = []
    if not valor('rehalife_first_name'):
        missing.append('Nombre')
    if not valor('rehalife_last_name'):
        missing.append('Apellido Paterno')
    if not valor('email'):
        missing.append('Email')
    if not valor('vat'):
        missing.append('NIT/CI')
    if not valor('siat_tipo_documento_identidad_id'):
        missing.append('Tipo de Documento')
    if not valor('rehalife_city_id'):
        missing.append('Ciudad')
    return missing


def _parse_backend_date(value):
    """Convierte la fecha del backend a date. Acepta 'YYYY-MM-DD' y datetime ISO
    ('...T00:00:00', con milisegundos, 'Z' u offset). Devuelve False si no hay
    valor o no se puede parsear (nunca lanza excepcion)."""
    if not value:
        return False
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        _logger.warning('Rehalife: fecha invalida recibida del backend: %r', value)
        return False


class ResPartner(models.Model):
    _inherit = 'res.partner'

    es_paciente = fields.Boolean(string='Es Paciente', default=False, tracking=True)
    rehalife_first_name = fields.Char(string='Nombre', tracking=True)
    rehalife_last_name = fields.Char(string='Apellido Paterno', tracking=True)
    mother_last_name = fields.Char(string='Apellido Materno', tracking=True)
    birth_date = fields.Date(string='Fecha de Nacimiento', tracking=True)
    rehalife_city_id = fields.Many2one(
        comodel_name='rehalife.city', string='Ciudad', tracking=True,
    )
    rehalife_external_id = fields.Char(
        string='ID Externo Rehalife', copy=False, readonly=True, index=True,
    )
    rehalife_sync_state = fields.Selection(
        selection=[
            ('draft', 'No sincronizado'),
            ('synced', 'Sincronizado'),
            ('error', 'Error'),
        ],
        string='Estado Sync', default='draft', readonly=True,
    )
    rehalife_sync_error = fields.Text(string='Error de Sync', readonly=True)
    rehalife_last_sync = fields.Datetime(string='Ultima Sincronizacion', readonly=True)

    @api.onchange('rehalife_first_name', 'rehalife_last_name', 'mother_last_name')
    def _onchange_rehalife_name(self):
        if self.es_paciente:
            parts = [self.rehalife_first_name, self.rehalife_last_name, self.mother_last_name]
            full_name = ' '.join(p for p in parts if p)
            if full_name:
                self.name = full_name

    @api.onchange('es_paciente')
    def _onchange_es_paciente(self):
        if not self.es_paciente:
            self.rehalife_sync_state = 'draft'

    def _get_paciente_missing_fields(self):
        """Etiquetas de los campos obligatorios de paciente que estan vacios.
        Usado por la constraint y por la importacion desde el backend."""
        self.ensure_one()
        return _faltantes_paciente(lambda campo: self[campo])

    @api.constrains('es_paciente', 'email', 'vat',
                    'siat_tipo_documento_identidad_id',
                    'rehalife_first_name', 'rehalife_last_name', 'rehalife_city_id')
    def _check_paciente_required_fields(self):
        # La importacion desde el backend (fuente de verdad) no se bloquea;
        # los faltantes se registran en rehalife_sync_error.
        if self.env.context.get('skip_rehalife_sync'):
            return
        for rec in self:
            if rec.es_paciente:
                errors = rec._get_paciente_missing_fields()
                if errors:
                    raise ValidationError(
                        'Campos obligatorios para pacientes Rehalife:\n%s'
                        % '\n'.join('- %s' % e for e in errors)
                    )

    def _build_rehalife_payload(self, is_create=False):
        self.ensure_one()
        api_service = self.env['rehalife.api']
        admin_user_id = api_service._get_admin_user_id()

        payload = {
            'firstName': self.rehalife_first_name or '',
            'lastName': self.rehalife_last_name or '',
            'motherLastName': self.mother_last_name or '',
            'email': self.email or '',
            'phone': self.phone or '',
            'documentNumber': self.vat or '',
            'complemento': self.siat_complemento or '',
            'cityId': self.rehalife_city_id.external_id if self.rehalife_city_id else '',
            'userId': admin_user_id,
        }
        # Sin fecha se omite la clave. Ojo: en PUT el backend la borra igual
        # (omitida, "" o null); _sync_update protege ese caso.
        if self.birth_date:
            payload['birthDate'] = self.birth_date.isoformat()
        if is_create:
            payload['password'] = 'Alpha123!'
            payload['role'] = 'PATIENT'
        else:
            payload['status'] = self.active
        return payload

    def write(self, vals):
        result = super().write(vals)
        return result

    def unlink(self):
        api_service = self.env['rehalife.api']
        for record in self.filtered(lambda r: r.es_paciente and r.rehalife_external_id):
            try:
                api_service.delete_patient(record.rehalife_external_id)
            except UserError as e:
                raise UserError(
                    'No se pudo eliminar "%s" del backend:\n%s' % (record.name, e)
                )
        return super().unlink()

    def _sync_create(self):
        self.ensure_one()
        api_service = self.env['rehalife.api']
        try:
            payload = self._build_rehalife_payload(is_create=True)
            _logger.info('Rehalife: Creando paciente: %s', payload.get('email'))
            result = api_service.create_patient(payload)
            patient_data = result.get('data', {})
            ext_id = patient_data.get('id') if isinstance(patient_data, dict) else None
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

    def _sync_update(self):
        self.ensure_one()
        api_service = self.env['rehalife.api']
        try:
            payload = self._build_rehalife_payload(is_create=False)
            if not self.birth_date:
                # El PUT del backend reemplaza el registro completo: sin
                # birthDate borraria la fecha que tenga alla. Se consulta antes
                # y, si falla la consulta, NO se hace el PUT.
                try:
                    backend_data = api_service.get_patient(self.rehalife_external_id)
                except UserError as e:
                    raise UserError(
                        'No se actualizo el paciente en el backend: no se pudo '
                        'consultar su fecha de nacimiento actual (se evita '
                        'borrarla).\n%s' % e
                    )
                backend_birth = _parse_backend_date(backend_data.get('birthDate'))
                if backend_birth:
                    payload['birthDate'] = backend_birth.isoformat()
                    self.with_context(skip_rehalife_sync=True).write(
                        {'birth_date': backend_birth}
                    )
            _logger.info('Rehalife: Actualizando paciente %s payload: %s',
                         self.rehalife_external_id, payload)
            api_service.update_patient(self.rehalife_external_id, payload)
            self.env.cr.execute(
                """UPDATE res_partner SET
                    rehalife_sync_state = 'synced',
                    rehalife_sync_error = NULL,
                    rehalife_last_sync = NOW()
                WHERE id = %s""",
                (self.id,)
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

    def action_sync_rehalife(self):
        """Boton: Sincronizar / Actualizar en el backend Rehalife."""
        self.ensure_one()
        if not self.es_paciente:
            raise UserError('Este contacto no es un paciente Rehalife.')

        is_new = not self.rehalife_external_id

        if is_new:
            self._sync_create()
            titulo = 'Paciente creado'
            mensaje = 'El paciente fue enviado al backend Rehalife correctamente.'
        else:
            self._sync_update()
            titulo = 'Paciente actualizado'
            mensaje = 'Los datos del paciente fueron actualizados en el backend Rehalife.'

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': titulo,
                'message': mensaje,
                'type': 'success',
                'sticky': False,
            },
        }

    # ──────────────────────────────────────────────
    #  Backend → Odoo, un paciente (Fase 2, 2026-12)
    # ──────────────────────────────────────────────
    # Misma lógica para la sincronización manual (sync_patients_from_backend)
    # y para el paciente que llega con una reserva y no está en Odoo
    # (_rehalife_obtener_paciente).

    _NIT_PLACEHOLDER = '0000000'

    @api.model
    def _rehalife_tipos_documento(self):
        """{codigo_clasificador: id} de los tipos de documento SIAT activos."""
        tipos = self.env['alpha.siat.tipo.documento.identidad'].sudo().search(
            [('active', '=', True)]
        )
        return {t.codigo_clasificador: t.id for t in tipos}

    @staticmethod
    def _rehalife_valor_comparable(field, valor):
        """Normaliza un valor para comparar lo que hay en Odoo con lo que
        llega del backend ('' y False son lo mismo; un many2one es su id)."""
        if field.type == 'many2one':
            return valor.id if isinstance(valor, models.BaseModel) else (valor or False)
        if field.type in ('char', 'text', 'date'):
            return valor or False
        if field.type == 'boolean':
            return bool(valor)
        return valor

    @api.model
    def _rehalife_upsert_paciente_desde_backend(self, p, tipos_dict=None, cache=None):
        """Crea o actualiza el res.partner de un paciente con los datos de
        GET /users/{id} o /users/rol/PATIENT.

        - Busca incluyendo archivados (si no, creaba un duplicado del paciente
          archivado) y crea con bloqueo por external_id.
        - Se guarda aunque falten datos (skip_rehalife_sync); lo que falta queda
          en rehalife_sync_error. Sin documento, vat = "0000000" (vat es
          required en alpha_siat).
        - Si la ciudad no está en Odoo, la trae del backend.
        - Tipo de documento y complemento solo se fijan al crear o si el backend
          los manda: son datos de facturación que hoy viven solo en Odoo y una
          sincronización no debe borrarlos.
        - Archivado en Odoo y activo en el backend → se reactiva con un mensaje.
        - Al actualizar escribe SOLO los campos que cambiaron; si no cambió
          nada, no escribe (ni historial ni recálculos de res.partner).

        `cache` (sincronización masiva): {'partners': {ext_id: registro},
        'ciudades': {ext_id: id}} cargados una sola vez; evita una búsqueda por
        paciente. Sin cache (paciente que llega con una reserva) busca en la
        base.

        Devuelve (partner, accion, faltantes) con accion
        'created' | 'updated' | 'unchanged'.
        """
        ext_id = str(p.get('id') or '')
        if not ext_id:
            raise UserError('El paciente del backend no trae id.')
        if tipos_dict is None:
            tipos_dict = self._rehalife_tipos_documento()
        cache = cache or {}
        partners = cache.get('partners')
        ciudades = cache.get('ciudades')

        if partners is not None and ext_id in partners:
            existing = partners[ext_id]
        else:
            existing = buscar_para_crear(
                self.env, 'res.partner', 'rehalife_external_id', ext_id, 'partner')

        city_id = False
        city_data = p.get('city') or {}
        city_ext_id = city_data.get('id') if isinstance(city_data, dict) else None
        if city_ext_id:
            city_ext_id = str(city_ext_id)
            if ciudades is not None and city_ext_id in ciudades:
                city_id = ciudades[city_ext_id]
            else:
                city_id = self.env['rehalife.city']._rehalife_obtener_ciudad(city_ext_id).id or False
                if ciudades is not None and city_id:
                    ciudades[city_ext_id] = city_id

        first_name = p.get('firstName') or ''
        last_name = p.get('lastName') or ''
        mother_last = p.get('motherLastName') or ''
        full_name = ' '.join(x for x in [first_name, last_name, mother_last] if x)
        activo = p.get('status', True) is not False

        vals = {
            'es_paciente': True,
            'rehalife_external_id': ext_id,
            'rehalife_first_name': first_name,
            'rehalife_last_name': last_name,
            'mother_last_name': mother_last,
            'email': p.get('email') or False,
            'phone': p.get('phone') or False,
            'vat': p.get('documentNumber') or self._NIT_PLACEHOLDER,
            'birth_date': _parse_backend_date(p.get('birthDate')),
            'active': activo,
            'name': full_name or first_name or ext_id,
        }
        if city_id:
            vals['rehalife_city_id'] = city_id
        if not existing or p.get('documentTypeCode'):
            # Código del backend o CI (1) por defecto; nunca False (required).
            tipo_doc_id = tipos_dict.get(p.get('documentTypeCode') or 1) or tipos_dict.get(1)
            if tipo_doc_id:
                vals['siat_tipo_documento_identidad_id'] = tipo_doc_id
        if not existing or 'complemento' in p:
            vals['siat_complemento'] = p.get('complemento') or False

        def valor_final(campo):
            if campo in vals:
                return vals[campo]
            return existing[campo] if existing else False

        missing = _faltantes_paciente(valor_final)
        if valor_final('vat') == self._NIT_PLACEHOLDER and 'NIT/CI' not in missing:
            missing.append('NIT/CI')
        sync_error = ('Datos incompletos en backend: %s' % ', '.join(missing)) if missing else False

        ctx = {'skip_rehalife_sync': True}
        if not existing:
            vals.update({
                'rehalife_sync_error': sync_error,
                'rehalife_sync_state': 'synced',
                'rehalife_last_sync': fields.Datetime.now(),
            })
            partner = self.sudo().with_context(**ctx).create(vals)
            if partners is not None:
                partners[ext_id] = partner
            return partner, 'created', missing

        vals['rehalife_sync_error'] = sync_error
        vals['rehalife_sync_state'] = 'synced'
        cambios = {}
        for campo, nuevo in vals.items():
            field = existing._fields[campo]
            if (self._rehalife_valor_comparable(field, nuevo)
                    != self._rehalife_valor_comparable(field, existing[campo])):
                cambios[campo] = nuevo
        if not cambios:
            return existing, 'unchanged', missing

        reactivado = cambios.get('active') is True
        cambios['rehalife_last_sync'] = fields.Datetime.now()
        existing.with_context(**ctx).write(cambios)
        if reactivado:
            existing.message_post(body=(
                'Reactivado automáticamente: estaba archivado en Odoo pero el '
                'paciente sigue activo en el backend Rehalife.'
            ))
        return existing, 'updated', missing

    @api.model
    def _rehalife_obtener_paciente(self, patient_external_id):
        """res.partner del paciente de una reserva (Fase 2, P3-A).

        - Existe y está activo → se usa.
        - No existe → se pide al backend (GET /users/{id}) y se crea. Si el
          backend no responde o el paciente no existe allá, UserError: la
          reserva no se sincroniza.
        - Existe pero está archivado:
            * el backend lo devuelve (200) → se reactiva con un mensaje;
            * el backend responde 404 (fue borrado) → sigue archivado y la
              reserva se sincroniza igual;
            * el backend no responde → sigue archivado y la reserva se
              sincroniza igual (no se bloquea por la reactivación).
        """
        ext_id = str(patient_external_id or '')
        if not ext_id:
            raise UserError('La reserva no trae el id del paciente (patient_external_id).')

        partner = buscar_para_crear(
            self.env, 'res.partner', 'rehalife_external_id', ext_id, 'partner')
        if partner and partner.active:
            return partner

        api_service = self.env['rehalife.api']
        try:
            data = api_service.get_patient_or_none(ext_id)
        except UserError as e:
            if partner:
                _logger.warning(
                    'Rehalife: paciente %s archivado; no se pudo consultar el backend '
                    'para reactivarlo (%s). Se sincroniza la reserva igual.', ext_id, e)
                return partner
            raise UserError(
                'No se pudo traer al paciente %s desde el backend Rehalife: %s' % (ext_id, e)
            )

        if data is None:
            if partner:
                _logger.info(
                    'Rehalife: paciente %s archivado y borrado en el backend (404): '
                    'sigue archivado; la reserva se sincroniza igual.', ext_id)
                return partner
            raise UserError(
                'El paciente %s no existe en el backend Rehalife (fue borrado o el id '
                'es incorrecto); no se puede sincronizar su reserva.' % ext_id
            )

        if partner:
            partner.with_context(skip_rehalife_sync=True).write({'active': True})
            partner.message_post(body=(
                'Reactivado automáticamente: llegó una reserva suya y el paciente '
                'sigue activo en el backend Rehalife.'
            ))
            _logger.info('Rehalife: paciente %s reactivado por una reserva.', ext_id)
            return partner

        partner, _accion, missing = self._rehalife_upsert_paciente_desde_backend(data)
        partner.message_post(body=(
            'Creado automáticamente desde una reserva (no estaba en Odoo).'
            + (' Datos incompletos: %s.' % ', '.join(missing) if missing else '')
        ))
        _logger.info('Rehalife: paciente %s creado desde una reserva.', ext_id)
        return partner

    # Modos de la sincronización masiva (asistente "Sincronización Masiva").
    SYNC_PACIENTES_MODOS = [
        ('new', 'Solo nuevos'),
        ('recent', 'Creados en los últimos N días'),
        ('all', 'Actualizar todos'),
    ]

    @staticmethod
    def _rehalife_creado_desde(p, desde):
        """True si `createdAt` del backend ("2026-09-28T19:15:36.611136", sin
        zona; verificado por curl el 2026-12-15) es >= `desde`. Sin fecha
        legible, False."""
        texto = p.get('createdAt')
        if not texto:
            return False
        try:
            return datetime.fromisoformat(str(texto)[:19]) >= desde
        except (TypeError, ValueError):
            return False

    @api.model
    def sync_patients_from_backend(self, mode='all', recent_days=30):
        """Importa pacientes desde el backend (GET /users/rol/PATIENT, sin
        paginar ni filtrar: el backend no lo permite todavía).

        Modos:
        - 'new': crea solo los que no están en Odoo (por rehalife_external_id,
          incluidos archivados); no toca los existentes.
        - 'recent': solo los creados en el backend en los últimos
          `recent_days` días (filtrado en Odoo por `createdAt`); crea los
          que falten y actualiza los demás.
        - 'all': crea y actualiza todos.
        Al actualizar solo escribe lo que cambió.

        Los ids existentes, las ciudades y los tipos de documento se cargan
        una sola vez. Si el backend no responde, UserError antes de escribir
        nada.
        """
        inicio = time.monotonic()
        if mode not in dict(self.SYNC_PACIENTES_MODOS):
            raise UserError('Modo de sincronización de pacientes desconocido: %s' % mode)

        try:
            patients_data = self.env['rehalife.api'].get_patients()
        except UserError as e:
            raise UserError(
                'No se pudo traer la lista de pacientes del backend Rehalife; no se '
                'cambió nada en Odoo.\n%s' % e
            )

        Partner = self.sudo().with_context(active_test=False)
        dominio_ext = [('rehalife_external_id', '!=', False)]
        if mode == 'new':
            # Solo hacen falta los ids: los existentes no se tocan.
            existentes = {
                r['rehalife_external_id']
                for r in Partner.search_read(dominio_ext, ['rehalife_external_id'])
            }
            partners = {}
        else:
            # Registros completos: la lectura sale por lotes (prefetch).
            partners = {r.rehalife_external_id: r for r in Partner.search(dominio_ext)}
            existentes = set(partners)
        ciudades = {
            c['external_id']: c['id']
            for c in self.env['rehalife.city'].sudo().with_context(active_test=False)
            .search_read([('external_id', '!=', False)], ['external_id'])
        }
        cache = {'partners': partners, 'ciudades': ciudades}
        tipos_dict = self._rehalife_tipos_documento()

        desde = None
        if mode == 'recent':
            desde = datetime.now() - timedelta(days=max(int(recent_days or 0), 0))

        created = updated = unchanged = not_checked = skipped = incomplete = 0
        for p in patients_data:
            ext_id = p.get('id')
            if not ext_id:
                skipped += 1
                continue
            ext_id = str(ext_id)
            if mode == 'new' and ext_id in existentes:
                not_checked += 1
                continue
            if mode == 'recent' and not self._rehalife_creado_desde(p, desde):
                not_checked += 1
                continue

            # Savepoint por paciente: un error no aborta todo el lote
            try:
                with self.env.cr.savepoint():
                    _partner, accion, missing = self._rehalife_upsert_paciente_desde_backend(
                        p, tipos_dict, cache)
            except Exception as e:
                if es_error_de_concurrencia(e):
                    raise
                _logger.error('Rehalife sync: error importando paciente %s: %s', ext_id, e)
                skipped += 1
                continue

            if accion == 'created':
                created += 1
                existentes.add(ext_id)
            elif accion == 'updated':
                updated += 1
            else:
                unchanged += 1
            if missing and accion != 'unchanged':
                incomplete += 1

        seconds = round(time.monotonic() - inicio, 1)
        _logger.info(
            'Rehalife sync pacientes (%s): %d recibidos, %d creados, %d actualizados, '
            '%d sin cambios, %d no revisados, %d errores, %d incompletos, %.1f s.',
            mode, len(patients_data), created, updated, unchanged, not_checked,
            skipped, incomplete, seconds,
        )
        return {
            'mode': mode, 'received': len(patients_data),
            'created': created, 'updated': updated, 'unchanged': unchanged,
            'not_checked': not_checked, 'skipped': skipped, 'errors': skipped,
            'incomplete': incomplete, 'seconds': seconds,
        }

    @api.model
    def _rehalife_mensaje_sync_pacientes(self, result):
        """Texto del resultado para el asistente."""
        modo = dict(self.SYNC_PACIENTES_MODOS).get(result.get('mode'), result.get('mode'))
        lineas = [
            'Pacientes (%s): %d recibidos del backend en %.1f s.' % (
                modo, result.get('received', 0), result.get('seconds', 0.0)),
            '  Creados: %d' % result.get('created', 0),
            '  Actualizados: %d' % result.get('updated', 0),
            '  Sin cambios: %d' % result.get('unchanged', 0),
            '  Errores: %d' % result.get('errors', 0),
        ]
        if result.get('not_checked'):
            lineas.append('  No revisados (ya estaban en Odoo o fuera del rango): %d'
                          % result['not_checked'])
        if result.get('incomplete'):
            lineas.append('  Creados/actualizados con datos incompletos: %d' % result['incomplete'])
        return '\n'.join(lineas)
