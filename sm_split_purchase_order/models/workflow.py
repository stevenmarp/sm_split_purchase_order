from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError
from odoo.tools import clean_context


def open_purchase(orders):
    orders.check_access("read")
    result = {"type": "ir.actions.act_window", "name": _("Purchase Orders"), "res_model": "purchase.order", "view_mode": "list,form", "domain": [("id", "in", orders.ids)], "context": {"create": False}}
    if len(orders) == 1:
        result.update({"view_mode": "form", "res_id": orders.id})
    return result


class PurchaseOrder(models.Model):
    _inherit = "purchase.order"

    sm_split_parent_id = fields.Many2one("purchase.order", string="Parent PO", readonly=True, copy=False, check_company=True, ondelete="set null")
    sm_split_child_ids = fields.One2many("purchase.order", "sm_split_parent_id", string="Split Purchase Orders", readonly=True)
    sm_split_child_count = fields.Integer(string="Split PO Count", compute="_compute_sm_split_children")

    @api.depends("sm_split_child_ids")
    def _compute_sm_split_children(self):
        for order in self:
            order.sm_split_child_count = len(order.sm_split_child_ids)

    def action_sm_open_split_children(self):
        self.ensure_one()
        self.check_access("read")
        return open_purchase(self.sm_split_child_ids)


class SplitPurchaseOrder(models.TransientModel):
    _name = "sm.purchase.split"
    _description = "Split Purchase Order"
    _check_company_auto = True

    order_id = fields.Many2one("purchase.order", string="Purchase Order", required=True, readonly=True, check_company=True)
    company_id = fields.Many2one("res.company", related="order_id.company_id")
    number_of_parts = fields.Integer(string="Number of split", required=True, default=2)
    result_ids = fields.Many2many("purchase.order", string="Split Result", readonly=True, copy=False)

    @api.model
    def default_get(self, names):
        values = super().default_get(names)
        ids = self.env.context.get("active_ids", [])
        if self.env.context.get("active_model") != "purchase.order" or len(ids) != 1:
            raise UserError(_("Select exactly one draft RFQ to split."))
        order = self.env["purchase.order"].browse(ids).exists()
        order.check_access("read")
        if not order or order.state not in ("draft", "sent"):
            raise UserError(_("Only draft or sent RFQs can be split."))
        values["order_id"] = order.id
        return values

    def action_split(self):
        self.ensure_one()
        if not self.env.user.has_group("purchase.group_purchase_user"):
            raise AccessError(_("You need Purchase access to split purchase orders."))
        self.check_access("write")
        self.env.cr.execute("SELECT id FROM sm_purchase_split WHERE id = %s FOR UPDATE", [self.id])
        self.invalidate_recordset()
        if self.result_ids:
            return open_purchase(self.result_ids)
        order = self.order_id
        order.check_access("write")
        self.env.cr.execute("SELECT id FROM purchase_order WHERE id = %s FOR UPDATE", [order.id])
        order.invalidate_recordset()
        order.check_access("write")
        if order.company_id not in self.env.companies:
            raise AccessError(_("Select an RFQ from your allowed companies."))
        if order.state not in ("draft", "sent") or order.order_line.invoice_lines or ("picking_ids" in order._fields and order.picking_ids):
            raise UserError(_("Only unprocessed draft or sent RFQs can be split."))
        products = order.order_line.filtered(lambda line: not line.display_type)
        if not 2 <= self.number_of_parts <= len(products):
            raise UserError(_("Number of split must be between two and the number of product lines, including the original RFQ."))
        lines = order.order_line.sorted(lambda line: (line.sequence, line.id))
        product_list = list(lines.filtered(lambda line: not line.display_type))
        size = len(products) // self.number_of_parts
        partitions = [[] for unused in range(self.number_of_parts)]
        product_index = 0
        for index, line in enumerate(lines):
            if line.display_type:
                next_products = [item for item in lines[index + 1:] if not item.display_type]
                anchor = product_list.index(next_products[0]) if next_products else len(product_list) - 1
            else:
                anchor = product_index
                product_index += 1
            part = min(anchor // size, self.number_of_parts - 1)
            partitions[part].append(line)
        with self.env.cr.savepoint():
            targets = []
            for unused in range(self.number_of_parts - 1):
                child = order.with_context(clean_context(self.env.context)).copy({"order_line": [], "state": "draft", "sm_split_parent_id": order.id, "origin": ", ".join(filter(None, [order.origin, order.name]))})
                targets.append(child)
            targets.append(order)
            for part, target in zip(partitions, targets):
                first = min(lines.ids.index(line.id) for line in part)
                sections = {}
                for previous in lines[:first]:
                    if previous.display_type == "line_section":
                        sections = {"line_section": previous}
                    elif previous.display_type == "line_subsection":
                        sections["line_subsection"] = previous
                for section in sections.values():
                    if not any(item.display_type == section.display_type for item in part):
                        section.with_context(clean_context(self.env.context)).copy({"order_id": target.id, "sequence": part[0].sequence - 1})
                for line in part:
                    if target == order:
                        continue
                    values = {"name": line.name, "sequence": line.sequence, "date_planned": line.date_planned, "price_unit": line.price_unit, "discount": line.discount, "product_qty": line.product_qty, "product_uom_id": line.product_uom_id.id, "tax_ids": [fields.Command.set(line.tax_ids.ids)], "analytic_distribution": line.analytic_distribution}
                    line.write({"order_id": target.id})
                    line.write(values)
            self.result_ids = [fields.Command.set([target.id for target in targets])]
        return open_purchase(self.result_ids)
