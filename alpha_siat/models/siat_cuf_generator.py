import logging
from datetime import datetime
from odoo import models, api
from odoo.exceptions import UserError

from .siat_fechas import BOLIVIA_TZ

_logger = logging.getLogger(__name__)


class SiatCufGenerator(models.AbstractModel):
    _name = "alpha.siat.cuf.generator"
    _description = "SIAT CUF Generator - Generador de Código Único de Factura"

    @api.model
    def completar_ceros(self, cadena, longitud):

        cadena_str = str(cadena)
        while len(cadena_str) < longitud:
            cadena_str = "0" + cadena_str

        _logger.info(f"   Completando ceros: '{cadena}' -> '{cadena_str}' (longitud: {len(cadena_str)})")
        return cadena_str

    @api.model
    def calcular_modulo_11(self, cadena, num_dig=1, lim_mult=9, x10=False):

        _logger.info(f"   Calculando Módulo 11 para cadena: {cadena}")
        _logger.info(f"   Longitud de cadena: {len(cadena)} caracteres")

        if not x10:
            num_dig = 1

        cadena_trabajo = cadena

        for n in range(1, num_dig + 1):
            suma = 0
            mult = 2

            for i in range(len(cadena_trabajo) - 1, -1, -1):
                digito = int(cadena_trabajo[i])
                suma += mult * digito
                _logger.debug(f"      Pos {i}: dígito={digito}, mult={mult}, suma parcial={suma}")

                mult += 1
                if mult > lim_mult:
                    mult = 2

            _logger.info(f"   Suma total: {suma}")

            if x10:
                dig = ((suma * 10) % 11) % 10
            else:
                dig = suma % 11

            _logger.info(f"   Dígito calculado: {dig}")

            if dig == 10:
                cadena_trabajo += "1"
                _logger.info(f"   Dígito era 10, se reemplaza por: 1")
            elif dig == 11:
                cadena_trabajo += "0"
                _logger.info(f"   Dígito era 11, se reemplaza por: 0")
            else:
                cadena_trabajo += str(dig)
                _logger.info(f"   Dígito verificador: {dig}")

        # Retornar solo los últimos num_dig dígitos
        resultado = cadena_trabajo[-num_dig:]
        _logger.info(f"   Módulo 11 resultado: {resultado}")
        return resultado

    @api.model
    def convertir_base16(self, cadena):
        """
        Convierte una cadena numérica a Base 16 (hexadecimal)

        :param cadena: Cadena numérica en base 10
        :return: Cadena en base 16 (hexadecimal en mayúsculas)
        """
        _logger.info(f"   Convirtiendo a Base 16: {cadena}")

        # Convertir a entero y luego a hexadecimal
        numero = int(cadena)
        hex_resultado = hex(numero)[2:].upper()  # [2:] para quitar el '0x'

        _logger.info(f"   Base 16 resultado: {hex_resultado}")
        return hex_resultado

    @api.model
    def generar_cuf(self, company_id=None, numero_factura=1, fecha_hora_emision=None, sucursal=None,
                    cufd_record=None):
        """Genera el CUF.

        :param cufd_record: alpha.siat.cufd que va en el XML de la factura
            (el que ya resolvió el llamador). El código de control del CUF
            sale de ESE registro: no se vuelve a buscar ni se pide uno al SIAT.
        """

        _logger.info("=" * 80)
        _logger.info("INICIANDO GENERACIÓN DE CUF (Código Único de Factura)")
        _logger.info("=" * 80)

        # Obtener la compañía
        if company_id:
            company = self.env['res.company'].browse(company_id)
        else:
            company = self.env.company

        if not company:
            raise UserError("No se pudo obtener la compañía para generar el CUF")

        _logger.info(f"Compañía: {company.name}")

        # Obtener configuración SIAT
        config = company.siat_config_id or self.env['alpha.siat.config'].search([], limit=1)
        if not config:
            raise UserError("No se encontró configuración SIAT. Configure primero el sistema.")

        _logger.info(f"Configuración SIAT: {config.name}")

        if sucursal is None:
            sucursal = self.env['alpha.siat.sucursal'].get_default_sucursal(company)
        _logger.info(f"Sucursal SIAT: {sucursal.name} (Suc. {sucursal.codigo_sucursal} / PDV {sucursal.codigo_punto_venta})")

        nit_raw = (company.vat or '').strip()
        if not nit_raw:
            raise UserError(f"La compañía '{company.name}' no tiene NIT configurado")

        nit_limpio = ''.join(filter(str.isdigit, nit_raw))
        nit = self.completar_ceros(nit_limpio, 13)

        if fecha_hora_emision:
            now = fecha_hora_emision
            _logger.info(f"Usando fecha/hora proporcionada: {now}")
        else:
            # Hora de Bolivia explícita (no la zona del sistema operativo)
            now = datetime.now(BOLIVIA_TZ)
            _logger.info(f"Usando fecha/hora actual (Bolivia): {now}")

        fecha_hora = now.strftime("%Y%m%d%H%M%S%f")[:-3]  # yyyyMMddHHmmssSSS
        _logger.info(f"Fecha/Hora formateada para CUF: {fecha_hora}")

        sucursal_raw = sucursal.codigo_sucursal or 0
        sucursal_str = self.completar_ceros(sucursal_raw, 4)


        modalidad = config.modalidad or '1'


        tipo_emision = '1'  # 1 = Online

        tipo_factura = '1'  # 1 = Factura con Derecho a Crédito Fiscal

        tipo_documento_sector_raw = 1  # 1 = Factura Compra Venta
        tipo_documento_sector = self.completar_ceros(tipo_documento_sector_raw, 2)


        numero_factura_formateado = self.completar_ceros(numero_factura, 10)


        pos_raw = sucursal.codigo_punto_venta or 0
        pos = self.completar_ceros(pos_raw, 4)


        cadena_sin_verificador = (
                nit +
                fecha_hora +
                sucursal_str +
                modalidad +
                tipo_emision +
                tipo_factura +
                tipo_documento_sector +
                numero_factura_formateado +
                pos
        )

        _logger.info(f"Cadena sin verificador: {cadena_sin_verificador} (longitud: {len(cadena_sin_verificador)})")

        if len(cadena_sin_verificador) != 53:
            raise UserError(f"ERROR: La cadena debe tener 53 caracteres, tiene {len(cadena_sin_verificador)}")


        digito_verificador = self.calcular_modulo_11(cadena_sin_verificador, num_dig=1, lim_mult=9, x10=False)

        _logger.info(f"Dígito verificador calculado: {digito_verificador}")

        cadena_con_verificador = cadena_sin_verificador + digito_verificador

        if len(cadena_con_verificador) != 54:
            raise UserError(
                f"ERROR: La cadena con verificador debe tener 54 caracteres, tiene {len(cadena_con_verificador)}")

        cadena_base16 = self.convertir_base16(cadena_con_verificador)

        _logger.info(f"Cadena en Base 16: {cadena_base16}")

        # Código de control del MISMO CUFD que va en el XML (antes se buscaba
        # otro con get_or_fetch_cufd, que podía llamar al SIAT, y si fallaba se
        # usaba "CODIGOCONTROLTEMPORAL": la factura salía con un CUF inválido).
        if not cufd_record:
            raise UserError(
                "No se puede generar el CUF: falta el CUFD de la factura.")
        cufd_record.ensure_one()
        if (int(cufd_record.codigo_sucursal or 0) != int(sucursal.codigo_sucursal or 0)
                or int(cufd_record.codigo_punto_venta or 0) != int(sucursal.codigo_punto_venta or 0)):
            raise UserError(
                "No se puede generar el CUF: el CUFD (Suc. %s / PDV %s) no corresponde a la "
                "sucursal %s (Suc. %s / PDV %s)." % (
                    cufd_record.codigo_sucursal, cufd_record.codigo_punto_venta, sucursal.display_name,
                    sucursal.codigo_sucursal, sucursal.codigo_punto_venta))
        codigo_control = (cufd_record.codigo_control or '').strip()
        if not codigo_control:
            raise UserError(
                "El CUFD vigente de la sucursal %s no tiene código de control, así que no se "
                "puede generar el CUF y la factura no se envía al SIAT.\n\n"
                "Genere un nuevo CUFD en SIAT Bolivia > Sucursales > %s > botón 'Obtener CUFD'."
                % (sucursal.display_name, sucursal.display_name))
        _logger.info(f"Código de Control CUFD: {codigo_control}")

        cuf_final = cadena_base16 + codigo_control

        _logger.info(f"\nCUF GENERADO: {cuf_final}")
        _logger.info(f"Longitud: {len(cuf_final)} caracteres")
        _logger.info("=" * 80)

        return {
            'cuf': cuf_final,
            'nit': nit,
            'fecha_hora': fecha_hora,
            'sucursal': sucursal_str,
            'sucursal_id': sucursal.id,
            'modalidad': modalidad,
            'tipo_emision': tipo_emision,
            'tipo_factura': tipo_factura,
            'tipo_documento_sector': tipo_documento_sector,
            'numero_factura': numero_factura_formateado,
            'pos': pos,
            'digito_verificador': digito_verificador,
            'base16': cadena_base16,
            'codigo_control': codigo_control
        }