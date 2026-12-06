# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Server action type "Send WhatsApp (LetsBot)" (usable in automation rules)."""
import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class IrActionsServer(models.Model):
    _inherit = "ir.actions.server"

    state = fields.Selection(selection_add=[("letsbot_whatsapp", "Send WhatsApp (LetsBot)")],
                             ondelete={"letsbot_whatsapp": "cascade"})
    letsbot_template_slug = fields.Char(
        "WhatsApp Template", help="Slug of the LetsBot template (LetsBot → Notification templates → Custom), "
                                  "e.g. order_ready.")
    letsbot_language = fields.Char(
        "Template Language", help="Language code of the template (e.g. ar, en). Leave empty to use the "
                                  "recipient's language.")
    letsbot_variables = fields.Text(
        "Template Variables",
        help='JSON object {"TOKEN": "source"}. A source is a field path (partner_id.name, amount_total), '
             '"=fixed text", or :recipient_name, :record_name, :portal_url, :company_name. '
             "Tokens left out use the smart default mapping.")
    letsbot_report_id = fields.Many2one(
        "ir.actions.report", "Attach PDF", ondelete="set null",
        domain="[('model', '=', model_name), ('report_type', '=', 'qweb-pdf')]",
        help="Optional PDF report attached to the message (e.g. the quotation or invoice).")

    @api.constrains("state", "letsbot_template_slug", "letsbot_variables")
    def _check_letsbot_whatsapp(self):
        for action in self.filtered(lambda a: a.state == "letsbot_whatsapp"):
            if not (action.letsbot_template_slug or "").strip():
                raise ValidationError(_("Choose the LetsBot WhatsApp template to send."))
            action._letsbot_variable_sources()

    def _letsbot_variable_sources(self):
        self.ensure_one()
        if not (self.letsbot_variables or "").strip():
            return {}
        try:
            sources = json.loads(self.letsbot_variables)
        except ValueError as exc:
            raise ValidationError(_("Template Variables must be a JSON object: %s", exc)) from exc
        if not isinstance(sources, dict) or not all(isinstance(v, str) for v in sources.values()):
            raise ValidationError(_('Template Variables must be a JSON object like {"CUSTOMER_NAME": "partner_id.name"}.'))
        return {str(k).upper(): v for k, v in sources.items()}

    def _letsbot_queue_records(self, records):
        """Queue one message per record. Never raises (automation rules must not roll back)."""
        self.ensure_one()
        service = self.env["letsbot.send.service"]
        try:
            with self.env.cr.savepoint():
                sources = self._letsbot_variable_sources()
                slug = self.letsbot_template_slug.strip()
                logs = service._letsbot_queue(
                    records, slug, language=(self.letsbot_language or "").strip() or None,
                    sources=sources, report=self.letsbot_report_id, origin="automation")
                if logs.filtered(lambda log: log.status == "pending"):
                    service._letsbot_trigger_send_cron()
                return logs
        except Exception:  # noqa: BLE001
            _logger.exception("LetsBot: server action %s could not queue WhatsApp messages for %s", self.id, records)
            return self.env["letsbot.message.log"]

    def _run_action_letsbot_whatsapp_multi(self, eval_context=None):
        eval_context = eval_context or {}
        records = eval_context.get("records") or eval_context.get("record")
        if not records:
            model = self.model_id.model
            ids = self.env.context.get("active_ids") or (
                [self.env.context["active_id"]] if self.env.context.get("active_id") else [])
            if model in self.env and ids:
                records = self.env[model].browse(ids)
        if records:
            self._letsbot_queue_records(records.exists())
        return False
