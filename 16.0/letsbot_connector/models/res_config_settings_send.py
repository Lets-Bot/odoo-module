# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Settings → LetsBot WhatsApp: "Send from Odoo" status, message log link, bindings refresh."""
import logging
import time

from odoo import _, api, fields, models

from .letsbot_api import LetsbotApiError

_logger = logging.getLogger(__name__)
SETTINGS_TIMEOUT = 4  # seconds: never block the settings page
_FAILED = {}  # dbname -> monotonic time of the last failed account.info (skip retries for 60 s)


class ResConfigSettingsSend(models.TransientModel):
    _inherit = "res.config.settings"

    letsbot_send_state = fields.Selection(
        [("enabled", "Enabled in LetsBot"), ("disabled", "Disabled in LetsBot"), ("unknown", "Unknown")],
        "Send from Odoo", compute="_compute_letsbot_send_state", groups="base.group_system")
    letsbot_message_count = fields.Integer("WhatsApp Messages", compute="_compute_letsbot_send_state",
                                           groups="base.group_system")

    @api.depends("company_id")
    def _compute_letsbot_send_state(self):
        Params = self.env["ir.config_parameter"].sudo()
        state = "unknown"
        db = self.env.cr.dbname
        if Params.get_param("letsbot_connector.status") == "connected" and \
                time.monotonic() - _FAILED.get(db, -1e9) > 60:
            try:
                info = self.env["letsbot.api"]._letsbot_account_info(timeout=SETTINGS_TIMEOUT)
                state = "enabled" if info.get("enabled") else "disabled"
            except LetsbotApiError as exc:
                state = "disabled" if exc.code == "send_disabled" else "unknown"
                _FAILED[db] = time.monotonic()
            except Exception:  # noqa: BLE001 - never break the settings page
                _logger.exception("LetsBot: account.info failed")
                _FAILED[db] = time.monotonic()
        count = self.env["letsbot.message.log"].sudo().search_count([])
        for record in self:
            record.letsbot_send_state = state
            record.letsbot_message_count = count

    def set_values(self):
        super().set_values()
        if self.env.user.has_group("base.group_system"):
            try:
                self.env["letsbot.send.service"].sudo()._letsbot_sync_send_bindings()
            except Exception:  # noqa: BLE001
                _logger.exception("LetsBot: could not refresh the Send WhatsApp bindings")

    def action_letsbot_open_messages(self):
        return self.env["ir.actions.act_window"]._for_xml_id("letsbot_connector.action_letsbot_message_log")

    def action_letsbot_refresh_send(self):
        self.env["letsbot.api"]._letsbot_cache_clear()
        _FAILED.pop(self.env.cr.dbname, None)
        changed = self.env["letsbot.send.service"].sudo()._letsbot_sync_send_bindings()
        params = {"type": "success", "title": _("LetsBot"), "sticky": False,
                  "message": _("Send WhatsApp buttons are up to date (%s changed).", changed)}
        if changed:
            params["next"] = {"type": "ir.actions.client", "tag": "reload"}
        return {"type": "ir.actions.client", "tag": "display_notification", "params": params}
