/** @odoo-module */
// Medición [POS-TIMING] en el navegador: cuánto tarda la sincronización de
// las órdenes con el servidor (sync_from_ui; al validar una venta con
// factura incluye la factura, el SIAT y las reservas). Solo console.debug:
// visible con el nivel "Detallado"/"Verbose" de la consola.
import { PosStore } from "@point_of_sale/app/store/pos_store";
import { patch } from "@web/core/utils/patch";

patch(PosStore.prototype, {
    async syncAllOrders(options = {}) {
        const t0 = performance.now();
        try {
            return await super.syncAllOrders(...arguments);
        } finally {
            const names = (options.orders || [])
                .map((order) => order.pos_reference || order.name)
                .filter(Boolean);
            console.debug(
                `[POS-TIMING] syncAllOrders${names.length ? " " + names.join(", ") : ""}: ${Math.round(
                    performance.now() - t0
                )} ms`
            );
        }
    },
});
