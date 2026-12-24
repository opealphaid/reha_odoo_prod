/** @odoo-module **/

// Teclado del POS: solo los administradores del POS cambian precio o
// descuento de una línea. Los cajeros cobran siempre con los precios
// configurados.
//
// Independiente de la configuración del POS: no mira manual_discount ni
// restrict_price_control (esas opciones pueden seguir apagadas). Sí respeta
// lo que ya restringe el core: un administrador con manual_discount apagado
// sigue sin ver "%".
//
// Administrador = el cajero conectado tiene _role "manager":
//   - sin pos_hr: el usuario pertenece al grupo de gerente del POS
//     (pos.config.group_pos_manager_id, por defecto
//     point_of_sale.group_pos_manager), lo calcula res.users._load_pos_data;
//   - con pos_hr: el empleado está ligado a un usuario de ese grupo o está en
//     "Empleados con acceso de gerente" (advanced_employee_ids), lo calcula
//     hr.employee._load_pos_data.
//
// Las líneas de reservas y copagos no pasan por aquí: reservation_button.js
// las crea con pos.models["pos.order.line"].create() con su price_unit y
// price_type "manual", sin usar el teclado.

import { patch } from "@web/core/utils/patch";
import { AlertDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { PosStore } from "@point_of_sale/app/store/pos_store";
import { ProductScreen } from "@point_of_sale/app/screens/product_screen/product_screen";
import { OrderSummary } from "@point_of_sale/app/screens/product_screen/order_summary/order_summary";
import { ControlButtons } from "@point_of_sale/app/screens/product_screen/control_buttons/control_buttons";

const RESTRICTED_MODES = ["discount", "price"];

const DENIED = {
    title: "Acción no permitida",
    body:
        "Solo un administrador del POS puede cambiar el precio o el descuento. " +
        "Se cobra con el precio configurado.",
};

patch(PosStore.prototype, {
    /** True si el cajero conectado es administrador del POS. */
    rehalifeCanEditPrices() {
        return this.get_cashier()?._role === "manager";
    },

    // El core usa esto para el botón "Precio" (y pos_hr en setLinePrice).
    cashierHasPriceControlRights() {
        return super.cashierHasPriceControlRights(...arguments) && this.rehalifeCanEditPrices();
    },

    // Numpad "%" y códigos de barras de descuento (product_screen.js).
    async setDiscountFromUI(line, val) {
        if (!this.rehalifeCanEditPrices()) {
            this.dialog.add(AlertDialog, DENIED);
            return;
        }
        return await super.setDiscountFromUI(...arguments);
    },

    // Al cambiar de cajero (pos_hr) no queda el teclado en un modo prohibido.
    set_cashier() {
        const result = super.set_cashier(...arguments);
        if (RESTRICTED_MODES.includes(this.numpadMode) && !this.rehalifeCanEditPrices()) {
            this.numpadMode = "quantity";
        }
        return result;
    },
});

patch(ProductScreen.prototype, {
    getNumpadButtons() {
        const buttons = super.getNumpadButtons(...arguments);
        if (this.pos.rehalifeCanEditPrices()) {
            return buttons;
        }
        // Deshabilitados (no ocultos): la grilla del teclado es fija y quitar
        // botones la descuadra. Es el mismo aspecto que usa el core.
        return buttons.map((button) =>
            RESTRICTED_MODES.includes(button.value) ? { ...button, disabled: true } : button
        );
    },

    onNumpadClick(buttonValue) {
        if (RESTRICTED_MODES.includes(buttonValue) && !this.pos.rehalifeCanEditPrices()) {
            return;
        }
        return super.onNumpadClick(...arguments);
    },
});

patch(OrderSummary.prototype, {
    async updateSelectedOrderline() {
        if (
            RESTRICTED_MODES.includes(this.pos.numpadMode) &&
            !this.pos.rehalifeCanEditPrices()
        ) {
            this.numberBuffer.reset();
            this.pos.numpadMode = "quantity";
            this.dialog.add(AlertDialog, DENIED);
            return;
        }
        return await super.updateSelectedOrderline(...arguments);
    },

    async setLinePrice(line, price) {
        if (!this.pos.rehalifeCanEditPrices()) {
            this.dialog.add(AlertDialog, DENIED);
            return;
        }
        return await super.setLinePrice(...arguments);
    },
});

// Botón "Descuento" global de pos_discount (si está instalado). rehalife_o18
// no depende de pos_discount, así que el orden de los patches no está
// garantizado: se envuelve el método en la instancia, ya resuelto.
patch(ControlButtons.prototype, {
    setup() {
        super.setup(...arguments);
        const clickDiscount = this.clickDiscount;
        if (typeof clickDiscount === "function") {
            this.clickDiscount = async (...args) => {
                if (!this.pos.rehalifeCanEditPrices()) {
                    this.dialog.add(AlertDialog, DENIED);
                    return;
                }
                return await clickDiscount.apply(this, args);
            };
        }
    },
});
