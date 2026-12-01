/** @odoo-module */
import { OrderReceipt } from "@point_of_sale/app/screens/receipt_screen/receipt/order_receipt";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";
import { onWillStart, onWillUpdateProps } from "@odoo/owl";

// Caché por orden (pos_reference) de la respuesta de get_receipt_siat_data.
// El recibo se renderiza varias veces (pantalla, impresión, reimpresión):
// solo la primera vez va al servidor.
const SIAT_CACHE = new Map();

// Si el servidor no responde en este tiempo, el recibo se muestra sin datos
// SIAT (no se cachea, el siguiente render vuelve a intentar).
const RPC_TIMEOUT_MS = 8000;

function applySiatData(data, cached) {
    data.siat_info = cached.siat_info || null;
    data.custom_qr_code = cached.qr_image || null;
    data.monto_letras = cached.monto_letras || null;
    data.siat_pendiente = Boolean(cached.siat_pendiente);
}

patch(OrderReceipt.prototype, {
    setup() {
        super.setup();
        this.orm = useService("orm");
        // onWillStart: los datos llegan ANTES del primer render, así que la
        // impresión (renderer.toHtml, que espera el render) ya los incluye,
        // también al reimprimir desde la lista de órdenes.
        onWillStart(() => this.loadSiatData(this.props.data));
        // La pantalla del recibo arma props.data de nuevo en cada render
        // (pos.orderExportForPrinting): sin esto se perderían los datos SIAT.
        // Con la caché ya llena no hay RPC.
        onWillUpdateProps((nextProps) => this.loadSiatData(nextProps.data));
    },

    async loadSiatData(data) {
        const orderName = data?.name;
        if (!orderName) {
            return;
        }

        // 1) Caché ANTES de cualquier RPC
        if (SIAT_CACHE.has(orderName)) {
            applySiatData(data, SIAT_CACHE.get(orderName));
            return;
        }

        // 2) UNA sola RPC con todo lo que imprime el recibo
        const t0 = performance.now();
        let result;
        try {
            result = await Promise.race([
                this.orm.call("pos.order", "get_receipt_siat_data", [orderName]),
                new Promise((_, reject) =>
                    setTimeout(() => reject(new Error("timeout")), RPC_TIMEOUT_MS)
                ),
            ]);
        } catch (error) {
            console.warn("[RECEIPT] Datos SIAT no disponibles para", orderName, error);
            return;
        } finally {
            console.debug(
                `[POS-TIMING] recibo ${orderName}: get_receipt_siat_data ${Math.round(
                    performance.now() - t0
                )} ms`
            );
        }

        const cached = {
            siat_info: result?.has_siat ? result.siat_info : null,
            qr_image: result?.has_siat ? result.qr_image : null,
            monto_letras: result?.has_siat ? result.monto_letras : null,
            // Con factura pedida pero todavía sin CUF: sin QR, texto corto
            siat_pendiente: Boolean(result?.found && !result.has_siat && result.to_invoice),
        };
        applySiatData(data, cached);

        // Solo se cachea lo definitivo: la orden existe en el servidor y no
        // está pendiente de SIAT (si lo está, al reimprimir se vuelve a pedir
        // por si ya se reenvió).
        if (result?.found && !cached.siat_pendiente) {
            SIAT_CACHE.set(orderName, cached);
        }
    },
});
