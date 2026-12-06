# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
import logging
from datetime import timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

STATUSES = [
    ("pending", "To send"),
    ("queued", "Queued"),
    ("sent", "Sent"),
    ("delivered", "Delivered"),
    ("read", "Read"),
    ("skipped", "Skipped"),
    ("failed", "Failed"),
]
SEND_ATTEMPTS = 3  # retries (5xx/timeout) reuse the same idempotency key
RETRY_MINUTES = (1, 5, 15)
STATUS_WINDOW_DAYS = 3


class LetsbotMessageLog(models.Model):
    """One WhatsApp message sent (or attempted) from Odoo through LetsBot.

    Rows in ``pending`` state are an outbox: automation rules and code queue
    them inside the business transaction and a cron delivers them after commit.
    """

    _name = "letsbot.message.log"
    _description = "LetsBot WhatsApp Message"
    _order = "id desc"
    _rec_name = "record_name"

    res_model = fields.Char("Document Model", readonly=True, index=True)
    res_id = fields.Integer("Document ID", readonly=True, index=True)
    record_name = fields.Char("Document", readonly=True)
    partner_id = fields.Many2one("res.partner", "Contact", readonly=True, index=True, ondelete="set null")
    recipient_name = fields.Char("Recipient", readonly=True)
    phone = fields.Char(readonly=True)
    template_slug = fields.Char("Template", readonly=True, index=True)
    language = fields.Char(readonly=True)
    channel_id = fields.Integer("LetsBot Number", default=0, readonly=True)
    variables_json = fields.Text("Variables", readonly=True)
    report_id = fields.Many2one("ir.actions.report", "PDF Report", readonly=True, ondelete="set null")
    status = fields.Selection(STATUSES, default="pending", required=True, readonly=True, index=True)
    reason = fields.Char(readonly=True)
    error_message = fields.Char("Error", readonly=True)
    origin = fields.Selection([("manual", "Send WhatsApp"), ("automation", "Server action"), ("code", "Code")],
                              default="manual", readonly=True)
    letsbot_message_id = fields.Integer("LetsBot Message ID", default=0, readonly=True, index=True)
    letsbot_log_id = fields.Integer("LetsBot Log ID", default=0, readonly=True)
    idempotency_key = fields.Char(readonly=True, index=True, copy=False)
    attempts = fields.Integer(default=0, readonly=True)
    next_attempt_at = fields.Datetime(default=fields.Datetime.now, readonly=True)
    sent_at = fields.Datetime(readonly=True)
    status_updated_at = fields.Datetime("Status Updated", readonly=True)
    user_id = fields.Many2one("res.users", "Sent By", readonly=True, default=lambda self: self.env.user,
                              ondelete="set null")
    company_id = fields.Many2one("res.company", readonly=True, index=True,
                                 default=lambda self: self.env.company)

    def action_open_record(self):
        self.ensure_one()
        if not self.res_model or self.res_model not in self.env or not self.res_id:
            return False
        return {"type": "ir.actions.act_window", "res_model": self.res_model, "res_id": self.res_id,
                "view_mode": "form", "target": "current"}

    def action_retry(self):
        """Re-queue failed rows with a fresh attempt counter (same idempotency key)."""
        rows = self.filtered(lambda log: log.status in ("failed", "pending"))
        rows.sudo().write({"status": "pending", "attempts": 0, "next_attempt_at": fields.Datetime.now(),
                           "error_message": False, "reason": False})
        self.env["letsbot.send.service"]._letsbot_trigger_send_cron()
        return True

    # ------------------------------------------------------------------
    # crons
    # ------------------------------------------------------------------
    @api.model
    def _cron_send_pending(self, limit=50, commit=False):
        """Deliver queued messages (server actions / code). ``commit=True`` from
        the scheduled action makes each delivery its own transaction."""
        logs = self.sudo().search([("status", "=", "pending"), ("next_attempt_at", "<=", fields.Datetime.now())],
                                  order="id asc", limit=limit)
        for log in logs:
            log._letsbot_deliver()
            if commit:
                self.env.cr.commit()
        return len(logs)

    def _letsbot_deliver(self):
        return self.env["letsbot.send.service"]._letsbot_deliver_logs(self)

    @api.model
    def _cron_refresh_status(self, batch=100, commit=False):
        """Pull delivery states (message.status) for recent messages."""
        service = self.env["letsbot.send.service"].sudo()
        try:
            service._letsbot_sync_send_bindings()
        except Exception:  # noqa: BLE001 - bindings are best effort
            _logger.exception("LetsBot: could not refresh the Send WhatsApp bindings")
        if self.env["ir.config_parameter"].sudo().get_param("letsbot_connector.status") != "connected":
            return 0
        since = fields.Datetime.now() - timedelta(days=STATUS_WINDOW_DAYS)
        logs = self.sudo().search([("status", "in", ("sent", "queued", "delivered")),
                                   ("letsbot_message_id", "!=", 0), ("create_date", ">=", since)], order="id asc")
        updated = 0
        for start in range(0, len(logs), batch):
            chunk = logs[start:start + batch]
            try:
                updated += chunk._letsbot_refresh_status()
            except Exception as exc:  # noqa: BLE001 - never break the cron
                _logger.info("LetsBot: status refresh failed: %s", exc)
                break
            if commit:
                self.env.cr.commit()
        return updated

    def _letsbot_refresh_status(self):
        by_id = {}
        for log in self:
            by_id.setdefault(log.letsbot_message_id, self.browse())
            by_id[log.letsbot_message_id] |= log
        if not by_id:
            return 0
        Api = self.env["letsbot.api"]
        updated = 0
        for company in self.company_id or self.env.company:
            company_logs = self.filtered(lambda log, c=company: log.company_id == c or not log.company_id)
            ids = sorted({log.letsbot_message_id for log in company_logs})
            if not ids:
                continue
            data = Api.with_company(company)._letsbot_call("message.status", {"ids": ids})
            for item in data.get("messages") or []:
                status = item.get("status")
                rows = by_id.get(item.get("id")) or self.browse()
                rows = rows.filtered(lambda log: log.status != status)
                if status in dict(STATUSES) and status != "pending" and rows:
                    rows.write({"status": status, "reason": item.get("reason") or False,
                                "status_updated_at": fields.Datetime.now()})
                    updated += len(rows)
        return updated

    @api.autovacuum
    def _gc_letsbot_message_logs(self):
        limit = fields.Datetime.now() - timedelta(days=180)
        self.sudo().search([("create_date", "<", limit)]).unlink()
