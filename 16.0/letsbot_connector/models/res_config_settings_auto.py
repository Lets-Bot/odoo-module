# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Settings → LetsBot WhatsApp: automatic PoS receipts and appointment reminders (OFF by default)."""
from odoo import _, api, fields, models
from odoo.exceptions import UserError

from . import letsbot_tools as lt
from .letsbot_auto_send import DEFAULT_REMINDER_HOURS, MAX_REMINDER_HOURS

P = lt.PARAM_PREFIX


class ResConfigSettingsAuto(models.TransientModel):
    _inherit = "res.config.settings"

    letsbot_pos_receipt = fields.Boolean(
        "Send the receipt by WhatsApp after payment", config_parameter=P + "pos_receipt",
        groups="base.group_system",
        help="Point of Sale: a paid order with a customer phone gets this WhatsApp template "
             "(sent within a few minutes, never blocks the PoS).")
    letsbot_pos_receipt_template = fields.Char(
        "Receipt template", config_parameter=P + "pos_receipt_template", groups="base.group_system",
        help="Slug of the LetsBot template, e.g. pos_receipt. Tokens such as CUSTOMER_NAME, ORDER_NUMBER, "
             "RECEIPT_NUMBER, TOTAL and DATE are filled from the order.")
    letsbot_pos_receipt_pdf = fields.Boolean("Attach the receipt PDF", groups="base.group_system")
    letsbot_appointment_reminder = fields.Boolean(
        "Appointment reminders by WhatsApp", config_parameter=P + "appointment_reminder",
        groups="base.group_system",
        help="Calendar: customer attendees with a phone get this WhatsApp template before the appointment, "
             "once per appointment. Cancelled and past appointments are skipped.")
    letsbot_appointment_template = fields.Char(
        "Reminder template", config_parameter=P + "appointment_template", groups="base.group_system",
        help="Slug of the LetsBot template, e.g. appointment_reminder. Tokens: CUSTOMER_NAME, APPOINTMENT_NAME, "
             "DATE, TIME, LOCATION, MEETING_LINK, COMPANY_NAME.")
    letsbot_appointment_hours = fields.Integer(
        "Hours before the appointment", config_parameter=P + "appointment_hours",
        default=DEFAULT_REMINDER_HOURS, groups="base.group_system")
    letsbot_pos_installed = fields.Boolean(compute="_compute_letsbot_auto_apps", groups="base.group_system")
    letsbot_calendar_installed = fields.Boolean(compute="_compute_letsbot_auto_apps", groups="base.group_system")

    @api.depends("company_id")
    def _compute_letsbot_auto_apps(self):
        for record in self:
            record.letsbot_pos_installed = "pos.order" in self.env
            record.letsbot_calendar_installed = "calendar.event" in self.env

    @api.model
    def get_values(self):
        res = super().get_values()
        value = self.env["ir.config_parameter"].sudo().get_param(P + "pos_receipt_pdf", "1")
        res["letsbot_pos_receipt_pdf"] = value not in ("0", "False", "false", "")
        return res

    def set_values(self):
        if not self.env.user.has_group("base.group_system"):
            return super().set_values()
        Params = self.env["ir.config_parameter"].sudo()
        was = {"pos_receipt": bool(Params.get_param(P + "pos_receipt")),
               "appointment_reminder": bool(Params.get_param(P + "appointment_reminder"))}
        for record in self:
            if record.letsbot_pos_receipt and not (record.letsbot_pos_receipt_template or "").strip():
                raise UserError(_("Enter the LetsBot template to send as the PoS receipt."))
            if record.letsbot_appointment_reminder and not (record.letsbot_appointment_template or "").strip():
                raise UserError(_("Enter the LetsBot template to send as the appointment reminder."))
            if record.letsbot_appointment_reminder and not 1 <= record.letsbot_appointment_hours <= MAX_REMINDER_HOURS:
                raise UserError(_("Hours before the appointment must be between 1 and %s.", MAX_REMINDER_HOURS))
        super().set_values()
        now = fields.Datetime.to_string(fields.Datetime.now())
        for record in self[:1]:
            Params.set_param(P + "pos_receipt_pdf", "1" if record.letsbot_pos_receipt_pdf else "0")
            for key, enabled, param in (
                    ("pos_receipt", record.letsbot_pos_receipt, P + "pos_receipt_enabled_at"),
                    ("appointment_reminder", record.letsbot_appointment_reminder, P + "appointment_enabled_at")):
                if enabled and not was[key]:
                    Params.set_param(param, now)  # nothing older than this switch is ever sent
                elif not enabled:
                    Params.set_param(param, False)
        return None
