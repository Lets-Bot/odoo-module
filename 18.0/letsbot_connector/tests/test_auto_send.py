# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import P, mock_post
from .send_common import LetsbotSendCase, fake_letsbot

PDF = b"%PDF-1.4 fake receipt for tests"
REPORT = "letsbot_connector.action_report_letsbot_pos_receipt"


@tagged("post_install", "-at_install", "letsbot")
class TestAutoSend(LetsbotSendCase):

    def setUp(self):
        super().setUp()
        self.Auto = self.env["letsbot.auto.send"]
        self.Log = self.env["letsbot.message.log"]
        self.now = fields.Datetime.now()
        if "pos.order" in self.env:  # demo PoS orders are paid "now": keep them out of the window
            self.env.cr.execute("UPDATE pos_order SET date_order = date_order - interval '30 days'")
            self.env["pos.order"].invalidate_model(["date_order"])

    # helpers -----------------------------------------------------------
    def _enable_pos(self, template="order_ready", pdf=True, enabled_at=None):
        self.Params.set_param(P + "pos_receipt", "True")
        self.Params.set_param(P + "pos_receipt_template", template)
        self.Params.set_param(P + "pos_receipt_pdf", "1" if pdf else "0")
        self.Params.set_param(P + "pos_receipt_enabled_at",
                              fields.Datetime.to_string(enabled_at or self.now))  # demo orders are older

    def _enable_appointments(self, template="order_ready", hours=2, enabled_at=None):
        self.Params.set_param(P + "appointment_reminder", "True")
        self.Params.set_param(P + "appointment_template", template)
        self.Params.set_param(P + "appointment_hours", str(hours))
        self.Params.set_param(P + "appointment_enabled_at",
                              fields.Datetime.to_string(enabled_at or self.now - timedelta(hours=1)))

    def _need(self, model):
        if model not in self.env:
            self.skipTest("%s is not installed" % model)

    def _pos_order(self, partner, state="paid", total=10.0, **vals):
        self._need("pos.order")
        if not getattr(self, "_session", None):
            config = self.env["pos.config"].create({"name": "LetsBot test shop"})
            self._session = self.env["pos.session"].create({"config_id": config.id, "user_id": self.env.uid})
            self._product = self.env["product.product"].create({"name": "Coffee", "list_price": 10})
        line = {"product_id": self._product.id, "qty": 1, "price_unit": total, "price_subtotal": total,
                "price_subtotal_incl": total}
        if "full_product_name" in self.env["pos.order.line"]._fields:
            line["full_product_name"] = "Coffee"
        order = self.env["pos.order"].create(dict({
            "session_id": self._session.id, "partner_id": partner.id if partner else False,
            "amount_tax": 0, "amount_total": total, "amount_paid": total, "amount_return": 0,
            "lines": [(0, 0, line)]}, **vals))
        if state != "draft":
            order.write({"state": state})
        return order

    def _event(self, partners, start, **vals):
        self._need("calendar.event")
        return self.env["calendar.event"].with_context(no_mail_to_attendees=True).create(dict({
            "name": "Consultation", "start": start, "stop": start + timedelta(hours=1),
            "partner_ids": [(6, 0, partners.ids)], "location": "Riyadh office"}, **vals))

    def _logs(self, record):
        return self.Log.search([("res_model", "=", record._name), ("res_id", "=", record.id)])

    def _patch_pdf(self):
        Report = type(self.env["ir.actions.report"])
        calls = []

        def fake_render(report_self, report_ref, res_ids=None, data=None):
            calls.append((report_ref, list(res_ids or [])))
            return PDF, "pdf"
        return patch.object(Report, "_render_qweb_pdf", fake_render), calls

    # settings -----------------------------------------------------------
    def test_off_by_default(self):
        settings = self.Auto._letsbot_settings()
        self.assertFalse(settings["pos"])
        self.assertFalse(settings["appointment"])
        self.assertEqual(settings["appointment_hours"], 24)
        self.assertTrue(settings["pos_pdf"], "the receipt PDF is attached once the feature is on")
        if "pos.order" in self.env:
            self._pos_order(self.partner)
        if "calendar.event" in self.env:
            self._event(self.partner, self.now + timedelta(hours=1))
        with mock_post(AssertionError("no network I/O")) as rec:
            self.assertEqual(self.Auto._cron_run(), {"pos": 0, "appointment": 0})
        self.assertFalse(rec.calls)
        self.assertFalse(self.Log.search([("origin", "in", ("pos_receipt", "appointment"))]))
        self.assertTrue(self.env.ref("letsbot_connector.ir_cron_letsbot_auto_send").active)

    def test_settings_switch_records_enabled_at_and_requires_template(self):
        Settings = self.env["res.config.settings"]
        with self.assertRaises(UserError):
            Settings.create({"letsbot_pos_receipt": True}).execute()
        with self.assertRaises(UserError):
            Settings.create({"letsbot_appointment_reminder": True, "letsbot_appointment_template": "x",
                             "letsbot_appointment_hours": 0}).execute()
        Settings.create({"letsbot_pos_receipt": True, "letsbot_pos_receipt_template": "pos_receipt",
                         "letsbot_pos_receipt_pdf": False, "letsbot_appointment_reminder": True,
                         "letsbot_appointment_template": "appointment_reminder",
                         "letsbot_appointment_hours": 3}).execute()
        settings = self.Auto._letsbot_settings()
        self.assertTrue(settings["pos"] and settings["appointment"])
        self.assertEqual((settings["pos_template"], settings["appointment_template"]),
                         ("pos_receipt", "appointment_reminder"))
        self.assertFalse(settings["pos_pdf"])
        self.assertEqual(settings["appointment_hours"], 3)
        self.assertTrue(settings["pos_enabled_at"] and settings["appointment_enabled_at"])
        first = self.Params.get_param(P + "pos_receipt_enabled_at")
        self.Params.set_param(P + "pos_receipt_enabled_at", "2020-01-01 00:00:00")
        values = Settings.default_get(list(Settings._fields))
        Settings.create(values).execute()
        self.assertEqual(self.Params.get_param(P + "pos_receipt_enabled_at"), "2020-01-01 00:00:00",
                         "saving again keeps the original switch time")
        self.assertTrue(first)
        values.update({"letsbot_pos_receipt": False, "letsbot_appointment_reminder": False})
        Settings.create(values).execute()
        self.assertFalse(self.Params.get_param(P + "pos_receipt_enabled_at"))
        self.assertFalse(self.Params.get_param(P + "appointment_enabled_at"))

    def test_disconnected_does_nothing(self):
        self._enable_pos()
        self._enable_appointments()
        self.Params.set_param(P + "status", "revoked")
        self.assertEqual(self.Auto._cron_run(), {"pos": 0, "appointment": 0})

    # PoS receipts -------------------------------------------------------
    def test_pos_receipt_queued_once_then_sent_with_pdf(self):
        self._need("pos.order")
        self._enable_pos()
        order = self._pos_order(self.partner)
        with mock_post(AssertionError("no network I/O while queueing")) as rec:
            self.assertEqual(self.Auto._cron_run()["pos"], 1)
            self.assertEqual(self.Auto._cron_run()["pos"], 0, "once per order")
        self.assertFalse(rec.calls)
        log = self._logs(order)
        self.assertEqual(len(log), 1)
        self.assertEqual((log.status, log.origin, log.template_slug), ("pending", "pos_receipt", "order_ready"))
        self.assertEqual(log.partner_id, self.partner)
        self.assertEqual(log.report_id, self.env.ref(REPORT))
        self.assertEqual(log.idempotency_key, "pos.order:%s:order_ready:pos_receipt" % order.id)
        cron = self.env.ref("letsbot_connector.ir_cron_letsbot_message_send")
        self.assertTrue(self.env["ir.cron.trigger"].sudo().search([("cron_id", "=", cron.id)]), "send cron triggered")
        patcher, calls = self._patch_pdf()
        with patcher, fake_letsbot() as fake:
            self.assertEqual(self.Log._cron_send_pending(), 1)
        self.assertEqual(log.status, "sent")
        data = fake.actions("message.send")[0]["body"]["data"]
        self.assertEqual(data["phone"], "+966 50 123 4567")
        self.assertEqual(data["record"]["model"], "pos.order")
        self.assertEqual(data["variables"]["CUSTOMER_NAME"], "Reem")
        self.assertEqual(data["variables"]["ORDER_NUMBER"], order.pos_reference or order.name)
        self.assertTrue(data["document"]["filename"].startswith("Receipt"), data["document"]["filename"])
        self.assertTrue(data["document"]["filename"].endswith(".pdf"))
        self.assertEqual(calls[0][1], [order.id])

    def test_pos_receipt_without_pdf(self):
        self._need("pos.order")
        self._enable_pos(pdf=False)
        order = self._pos_order(self.partner)
        self.Auto._cron_run()
        self.assertFalse(self._logs(order).report_id)

    def test_pos_receipt_skips(self):
        self._need("pos.order")
        self._enable_pos()
        no_phone = self.env["res.partner"].create({"name": "No phone"})
        draft = self._pos_order(self.partner, state="draft")
        walk_in = self._pos_order(False)
        phoneless = self._pos_order(no_phone)
        refund = self._pos_order(self.partner, total=-10.0)
        old = self._pos_order(self.partner)
        old.write({"date_order": self.now - timedelta(hours=3)})  # paid before the switch
        self.assertEqual(self.Auto._cron_run()["pos"], 0)
        for order in (draft, walk_in, phoneless, refund, old):
            self.assertFalse(self._logs(order), order)

    def test_pos_receipt_report_renders(self):
        self._need("pos.order")
        order = self._pos_order(self.partner)
        html = self.env["ir.actions.report"]._render_qweb_html(REPORT, order.ids)[0]
        html = html.decode() if isinstance(html, bytes) else html
        self.assertIn("Coffee", html)
        self.assertIn(order.pos_reference or order.name, html)

    # appointment reminders ------------------------------------------------
    def test_appointment_reminder_per_attendee_once(self):
        self._need("calendar.event")
        self._enable_appointments(hours=2)
        sara = self.env["res.partner"].create({"name": "Sara", "phone": "+966 55 000 1111", "lang": "en_US"})
        no_phone = self.env["res.partner"].create({"name": "No phone"})
        declined = self.env["res.partner"].create({"name": "Declined", "phone": "+966 55 000 2222"})
        staff = self.env.ref("base.user_admin").partner_id
        event = self._event(self.partner | sara | no_phone | declined | staff, self.now + timedelta(minutes=90))
        event.attendee_ids.filtered(lambda a: a.partner_id == declined).write({"state": "declined"})
        with mock_post(AssertionError("no network I/O while queueing")) as rec:
            self.assertEqual(self.Auto._cron_run()["appointment"], 2)
            self.assertEqual(self.Auto._cron_run()["appointment"], 0, "once per event and attendee")
        self.assertFalse(rec.calls)
        logs = self._logs(event)
        self.assertEqual(set(logs.mapped("partner_id").ids), {self.partner.id, sara.id})
        self.assertEqual(set(logs.mapped("origin")), {"appointment"})
        sara_log = logs.filtered(lambda lg: lg.partner_id == sara)
        self.assertEqual(sara_log.phone, "+966 55 000 1111")
        with fake_letsbot() as fake:
            self.assertEqual(self.Log._cron_send_pending(), 2)
        sent = {c["body"]["data"]["phone"]: c["body"]["data"] for c in fake.actions("message.send")}
        self.assertEqual(sent["+966 55 000 1111"]["variables"]["CUSTOMER_NAME"], "Sara")
        self.assertEqual(sent["+966 50 123 4567"]["variables"]["CUSTOMER_NAME"], "Reem")
        self.assertEqual(sent["+966 55 000 1111"]["variables"]["LOCATION"], "Riyadh office")
        self.assertTrue(sent["+966 55 000 1111"]["variables"]["TIME"])
        self.assertNotIn("document", sent["+966 55 000 1111"])
        # moved to another time inside the window: a new reminder for the new time
        event.write({"start": self.now + timedelta(minutes=100), "stop": self.now + timedelta(minutes=160)})
        self.assertEqual(self.Auto._cron_run()["appointment"], 2)

    def test_appointment_reminder_skips(self):
        self._need("calendar.event")
        self._enable_appointments(hours=2)
        far = self._event(self.partner, self.now + timedelta(hours=5))
        past = self._event(self.partner, self.now - timedelta(minutes=10))
        cancelled = self._event(self.partner, self.now + timedelta(minutes=90))
        cancelled.write({"active": False})
        self.assertEqual(self.Auto._cron_run()["appointment"], 0)
        for event in (far, past, cancelled):
            self.assertFalse(self._logs(event), event)

    def test_appointment_due_before_switch_not_sent(self):
        self._need("calendar.event")
        # reminder for an appointment in 90 min was due 30 min ago, the switch went on 10 min ago
        self._enable_appointments(hours=2, enabled_at=self.now - timedelta(minutes=10))
        event = self._event(self.partner, self.now + timedelta(minutes=90))
        self.assertEqual(self.Auto._cron_run()["appointment"], 0)
        self.assertFalse(self._logs(event))
