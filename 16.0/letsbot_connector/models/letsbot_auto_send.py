# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Automatic WhatsApp messages (connector >= 1.3.0), both OFF by default:

* PoS receipt: a paid ``pos.order`` with a customer phone gets the template chosen in
  Settings (optionally with the receipt PDF), once per order.
* Appointment reminder: N hours before a ``calendar.event`` starts, each customer
  attendee with a phone gets the template, once per event/attendee/start time.

Nothing runs inside the PoS or the calendar transaction: one cron scans the
records, writes pending ``letsbot.message.log`` rows through
``letsbot.send.service`` and the existing send cron delivers them after commit.
Neither ``point_of_sale`` nor ``calendar`` is a dependency: each part is skipped
when its model is not installed.
"""
import logging
from datetime import timedelta

import pytz

from odoo import api, fields, models, tools

from . import letsbot_tools as lt

_logger = logging.getLogger(__name__)

P = lt.PARAM_PREFIX
POS_PAID_STATES = ("paid", "done", "invoiced")
POS_LOOKBACK_HOURS = 48  # cron downtime tolerance; older orders are never sent
POS_BATCH = 100
REMINDER_BATCH = 200
DEFAULT_REMINDER_HOURS = 24
MAX_REMINDER_HOURS = 14 * 24
CANCELLED_APPOINTMENT = ("cancelled", "cancel", "no_show")
POS_RECEIPT_REPORT = "letsbot_connector.action_report_letsbot_pos_receipt"
NAME_VALUE_TOKENS = ("CUSTOMER_NAME", "NAME", "CONTACT_NAME", "PARTNER_NAME", "CLIENT_NAME", "FIRST_NAME")


def _param_dt(value):
    if not value:
        return None
    try:
        return fields.Datetime.to_datetime(value)
    except (ValueError, TypeError):
        return None


class LetsbotMessageLogAuto(models.Model):
    _inherit = "letsbot.message.log"

    origin = fields.Selection(selection_add=[("pos_receipt", "PoS receipt"),
                                             ("appointment", "Appointment reminder")],
                              ondelete={"pos_receipt": "set default", "appointment": "set default"})


class LetsbotSendServiceAuto(models.AbstractModel):
    _inherit = "letsbot.send.service"

    @api.model
    def _letsbot_recipient(self, record):
        """Appointment reminders target one attendee per message (context key)."""
        partner_id = self.env.context.get("letsbot_recipient_partner_id")
        if partner_id and record and record._name == "calendar.event":
            partner = self.env["res.partner"].sudo().browse(partner_id).exists()
            if partner:
                return {"partner": partner, "name": partner.name or "",
                        "phone": self._letsbot_partner_phone(partner)}
        return super()._letsbot_recipient(record)


class LetsbotAutoSend(models.AbstractModel):
    _name = "letsbot.auto.send"
    _description = "LetsBot automatic WhatsApp messages (PoS receipts, appointment reminders)"

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_settings(self):
        Params = self.env["ir.config_parameter"].sudo()
        try:
            hours = int(Params.get_param(P + "appointment_hours") or DEFAULT_REMINDER_HOURS)
        except ValueError:
            hours = DEFAULT_REMINDER_HOURS
        return {
            "connected": Params.get_param(P + "status") == "connected",
            "pos": bool(Params.get_param(P + "pos_receipt")),
            "pos_template": (Params.get_param(P + "pos_receipt_template") or "").strip(),
            "pos_pdf": Params.get_param(P + "pos_receipt_pdf", "1") not in ("0", "False", "false", ""),
            "pos_enabled_at": _param_dt(Params.get_param(P + "pos_receipt_enabled_at")),
            "appointment": bool(Params.get_param(P + "appointment_reminder")),
            "appointment_template": (Params.get_param(P + "appointment_template") or "").strip(),
            "appointment_hours": max(1, min(hours, MAX_REMINDER_HOURS)),
            "appointment_enabled_at": _param_dt(Params.get_param(P + "appointment_enabled_at")),
        }

    @api.model
    def _letsbot_phone_domain(self, prefix):
        names = [f for f in ("mobile", "phone") if f in self.env["res.partner"]._fields]
        domain = []
        for index, name in enumerate(names):
            if index < len(names) - 1:
                domain.append("|")
            domain.append(("%s%s" % (prefix, name), "!=", False))
        return domain

    # ------------------------------------------------------------------
    # cron
    # ------------------------------------------------------------------
    @api.model
    def _cron_run(self, commit=False):
        """Queue due PoS receipts and appointment reminders. Never raises."""
        settings = self._letsbot_settings()
        if not settings["connected"]:
            return {"pos": 0, "appointment": 0}
        result = {}
        for key, method in (("pos", self._letsbot_queue_pos_receipts),
                            ("appointment", self._letsbot_queue_appointment_reminders)):
            try:
                with self.env.cr.savepoint():
                    result[key] = method(settings)
            except Exception:  # noqa: BLE001 - one feature must never break the other
                _logger.exception("LetsBot: automatic %s messages failed", key)
                result[key] = 0
            if commit:
                self.env.cr.commit()
        if any(result.values()):
            self.env["letsbot.send.service"]._letsbot_trigger_send_cron()
            if commit:
                self.env.cr.commit()
        return result

    # ------------------------------------------------------------------
    # PoS receipts
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_pos_candidates(self, settings, now=None):
        if "pos.order" not in self.env or not settings["pos"] or not settings["pos_template"]:
            return self.env["pos.order"] if "pos.order" in self.env else None
        enabled_at = settings["pos_enabled_at"]
        if not enabled_at:
            return self.env["pos.order"]
        now = now or fields.Datetime.now()
        since = max(enabled_at, now - timedelta(hours=POS_LOOKBACK_HOURS))
        Log = self.env["letsbot.message.log"].sudo()
        done = Log.search([("res_model", "=", "pos.order"), ("origin", "=", "pos_receipt"),
                           ("create_date", ">=", since - timedelta(days=1))]).mapped("res_id")
        domain = [("state", "in", POS_PAID_STATES), ("partner_id", "!=", False),
                  ("date_order", ">=", since), ("amount_total", ">=", 0)]
        domain += self._letsbot_phone_domain("partner_id.")
        if done:
            domain.append(("id", "not in", done))
        return self.env["pos.order"].sudo().search(domain, order="id asc", limit=POS_BATCH)

    @api.model
    def _letsbot_queue_pos_receipts(self, settings):
        orders = self._letsbot_pos_candidates(settings)
        if not orders:
            return 0
        service = self.env["letsbot.send.service"].sudo()
        report = self.env.ref(POS_RECEIPT_REPORT, raise_if_not_found=False) if settings["pos_pdf"] else None
        queued = 0
        for order in orders:
            values = {
                "RECEIPT_NUMBER": order.pos_reference or order.name or "",
                "ORDER_NUMBER": order.pos_reference or order.name or "",
            }
            service.with_company(order.company_id)._letsbot_queue(
                order, settings["pos_template"], values=values, report=report or None,
                origin="pos_receipt", run_key="pos_receipt")
            queued += 1
        return queued

    # ------------------------------------------------------------------
    # appointment reminders
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_reminder_events(self, settings, now=None):
        if "calendar.event" not in self.env:
            return None
        Event = self.env["calendar.event"].sudo()
        if not settings["appointment"] or not settings["appointment_template"] or \
                not settings["appointment_enabled_at"]:
            return Event
        now = now or fields.Datetime.now()
        offset = timedelta(hours=settings["appointment_hours"])
        # the reminder is due at start - offset: only reminders that became due after
        # the switch was turned on (no backlog for appointments already inside the window)
        not_before = max(now, settings["appointment_enabled_at"] + offset)
        domain = [("start", ">", not_before), ("start", "<=", now + offset)]
        if "appointment_status" in Event._fields:
            domain.append(("appointment_status", "not in", CANCELLED_APPOINTMENT))
        return Event.search(domain, order="start asc, id asc", limit=REMINDER_BATCH)

    @api.model
    def _letsbot_reminder_attendees(self, event):
        partners = self.env["res.partner"]
        for attendee in event.attendee_ids:
            partner = attendee.partner_id
            if not partner or attendee.state == "declined":
                continue
            if partner.user_ids.filtered(lambda u: not u.share):
                continue  # staff (organizer, internal attendees)
            if not self.env["letsbot.send.service"]._letsbot_partner_phone(partner):
                continue
            partners |= partner
        return partners

    @api.model
    def _letsbot_reminder_run_key(self, event, partner):
        return "appt:%s:%s" % (partner.id, fields.Datetime.to_datetime(event.start).strftime("%Y%m%d%H%M"))

    @api.model
    def _letsbot_reminder_values(self, event, partner):
        tz_name = partner.tz or (event.user_id.tz if event.user_id else None) or self.env.user.tz or "UTC"
        try:
            tz = pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            tz = pytz.utc
        start = pytz.utc.localize(fields.Datetime.to_datetime(event.start)).astimezone(tz)
        lang = partner.lang or None
        date_text = tools.format_date(self.env, start.date(), lang_code=lang)
        time_text = "" if event.allday else start.strftime("%H:%M")
        company = event.user_id.company_id if event.user_id else self.env.company
        values = {token: partner.name or "" for token in NAME_VALUE_TOKENS}
        values.update({
            "APPOINTMENT_NAME": event.name or "", "EVENT_NAME": event.name or "", "SUBJECT": event.name or "",
            "DATE": date_text, "APPOINTMENT_DATE": date_text,
            "TIME": time_text, "APPOINTMENT_TIME": time_text,
            "DATE_TIME": ("%s %s" % (date_text, time_text)).strip(),
            "LOCATION": event.location or "",
            "MEETING_LINK": (event.videocall_location or "") if "videocall_location" in event._fields else "",
            "COMPANY_NAME": (company or self.env.company).name or "",
            "STORE_NAME": (company or self.env.company).name or "",
        })
        return values

    @api.model
    def _letsbot_queue_appointment_reminders(self, settings):
        events = self._letsbot_reminder_events(settings)
        if not events:
            return 0
        Log = self.env["letsbot.message.log"].sudo()
        service = self.env["letsbot.send.service"].sudo()
        slug = settings["appointment_template"]
        existing = set(Log.search([("res_model", "=", "calendar.event"), ("res_id", "in", events.ids),
                                   ("origin", "=", "appointment")]).mapped("idempotency_key"))
        queued = 0
        for event in events:
            for partner in self._letsbot_reminder_attendees(event):
                run_key = self._letsbot_reminder_run_key(event, partner)
                key = service._letsbot_idempotency_key(event, slug, run_key)
                if key in existing:
                    continue
                company = event.user_id.company_id if event.user_id else self.env.company
                service.with_company(company).with_context(letsbot_recipient_partner_id=partner.id)._letsbot_queue(
                    event, slug, values=self._letsbot_reminder_values(event, partner),
                    origin="appointment", run_key=run_key)
                existing.add(key)
                queued += 1
        return queued
