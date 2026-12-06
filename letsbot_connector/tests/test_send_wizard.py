# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
import base64
import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import Form, tagged

from .common import FakeResponse
from .send_common import LetsbotSendCase, fake_letsbot

PDF = b"%PDF-1.4 fake pdf for tests"


@tagged("post_install", "-at_install", "letsbot")
class TestSendWizard(LetsbotSendCase):

    def _wizard(self, records, **vals):
        ctx = {"active_model": records._name, "active_ids": records.ids, "active_id": records[:1].id}
        Wizard = self.env["letsbot.send.wizard"].with_context(**ctx)
        defaults = Wizard.default_get(list(Wizard._fields))
        defaults.update(vals)
        return Wizard.create(defaults)

    def _logs(self, record):
        return self.env["letsbot.message.log"].search([("res_model", "=", record._name), ("res_id", "=", record.id)])

    def _patch_pdf(self):
        Report = type(self.env["ir.actions.report"])
        calls = []

        def fake_render(report_self, report_ref, res_ids=None, data=None):
            calls.append((report_ref, list(res_ids or [])))
            return PDF, "pdf"
        return patch.object(Report, "_render_qweb_pdf", fake_render), calls

    # ------------------------------------------------------------------
    def test_default_mapping(self):
        service = self.env["letsbot.send.service"]
        self.assertEqual(service._letsbot_default_source("res.partner", "CUSTOMER_NAME"), ":recipient_name")
        self.assertEqual(service._letsbot_default_source("res.partner", "ORDER_NUMBER"), "name")
        self.assertEqual(service._letsbot_default_source("res.partner", "STORE_NAME"), ":company_name")
        self.assertEqual(service._letsbot_default_source("res.partner", "SOMETHING_ELSE"), "")
        self.assertEqual(service._letsbot_default_source("res.partner", "ORDER_TOTAL"), "")
        self.assertEqual(service._letsbot_eval_source(self.partner, ":recipient_name"), "Reem")
        self.assertEqual(service._letsbot_eval_source(self.partner, "=Hello"), "Hello")
        self.assertEqual(service._letsbot_eval_source(self.partner, "country_id.name"), "")
        self.assertEqual(service._letsbot_eval_source(self.partner, "not a field"), "not a field")
        self.assertEqual(service._letsbot_eval_source(self.partner, ":company_name"), self.env.company.name)
        if "sale.order" in self.env:
            self.assertEqual(service._letsbot_default_source("sale.order", "ORDER_TOTAL"), "amount_total")
            self.assertEqual(service._letsbot_default_source("sale.order", "DATE"), "date_order")
            self.assertEqual(service._letsbot_default_source("sale.order", "PAYMENT_LINK"), ":portal_url")
        if "account.move" in self.env:
            self.assertEqual(service._letsbot_default_source("account.move", "AMOUNT_DUE"), "amount_residual")
            self.assertEqual(service._letsbot_default_source("account.move", "DUE_DATE"), "invoice_date_due")

    def test_recipient_resolution(self):
        service = self.env["letsbot.send.service"]
        self.assertEqual(service._letsbot_recipient(self.partner)["phone"], "+966 50 123 4567")
        if "mobile" in self.partner._fields:
            self.partner.mobile = "+966 55 000 0000"
            self.assertEqual(service._letsbot_recipient(self.partner)["phone"], "+966 55 000 0000",
                             "mobile wins over phone")
        if "sale.order" in self.env:
            order = self.env["sale.order"].create({"partner_id": self.partner.id})
            recipient = service._letsbot_recipient(order)
            self.assertEqual(recipient["partner"], self.partner)
            self.assertEqual(recipient["name"], "Reem")
        if "crm.lead" in self.env:
            lead = self.env["crm.lead"].create({"name": "Lead", "contact_name": "Omar", "phone": "+20 100 000 0000"})
            recipient = service._letsbot_recipient(lead)
            self.assertFalse(recipient["partner"])
            self.assertEqual((recipient["name"], recipient["phone"]), ("Omar", "+20 100 000 0000"))

    def test_wizard_defaults_and_send(self):
        with fake_letsbot() as fake:
            wizard = self._wizard(self.partner)
            self.assertEqual(wizard.template_id.slug, "order_ready", "first sendable template")
            self.assertTrue(wizard.can_send, wizard.warning)
            self.assertEqual(wizard.variable_ids.mapped("token"), ["CUSTOMER_NAME", "ORDER_NUMBER"])
            self.assertEqual(wizard.variable_ids[0].source, ":recipient_name")
            self.assertIn(wizard.language_id.code, ("ar", "en"))
            self.assertIn("Reem", wizard.body_preview)
            self.assertFalse(wizard.show_channel, "a single number: no channel choice")
            result = wizard.action_send()
        sends = fake.actions("message.send")
        self.assertEqual(len(sends), 1)
        self.assertSigned(sends[0])
        data = sends[0]["body"]["data"]
        self.assertEqual(data["template"], "order_ready")
        self.assertEqual(data["phone"], "+966 50 123 4567")
        self.assertEqual(data["partner"], {"id": self.partner.id, "name": "Reem"})
        self.assertEqual(data["variables"]["CUSTOMER_NAME"], "Reem")
        self.assertEqual(data["record"], {"model": "res.partner", "id": self.partner.id, "name": "Reem"})
        self.assertTrue(data["idempotency_key"].startswith("res.partner:%s:order_ready:" % self.partner.id))
        self.assertLessEqual(len(data["idempotency_key"]), 120)
        self.assertNotIn("document", data, "res.partner has no PDF report")
        log = self._logs(self.partner)
        self.assertEqual(log.status, "sent")
        self.assertEqual(log.letsbot_message_id, 101)
        self.assertEqual(log.origin, "manual")
        note = self.partner.message_ids.filtered(lambda m: "WhatsApp sent via LetsBot" in (m.body or ""))
        self.assertTrue(note, "chatter note posted")
        self.assertIn("+966****4567", note[0].body)
        self.assertEqual(result["tag"], "display_notification")
        self.assertEqual(result["params"]["type"], "success")

    def test_idempotency_key_stable_on_retry(self):
        with fake_letsbot() as fake:
            wizard = self._wizard(self.partner)
            wizard.action_send()
            # same run submitted again (double click / transaction retry): same wizard run_key
            again = self._wizard(self.partner, run_key=wizard.run_key)
            again.action_send()
            other = self._wizard(self.partner)
            other.action_send()
        keys = [c["body"]["data"]["idempotency_key"] for c in fake.actions("message.send")]
        self.assertEqual(keys[0], keys[1], "retry of the same run reuses the key")
        self.assertNotEqual(keys[0], keys[2], "a new run gets a new key")

    def test_send_retry_on_server_error_keeps_key(self):
        with fake_letsbot(send=FakeResponse(503, {"ok": False, "error": {"code": "x", "message": "busy"}})) as fake:
            wizard = self._wizard(self.partner)
            wizard.action_send()
        log = self._logs(self.partner)
        self.assertEqual(log.status, "pending", "5xx is retried by the cron")
        self.assertEqual(log.attempts, 1)
        log.next_attempt_at = "2000-01-01 00:00:00"
        with fake_letsbot() as fake2:
            self.env["letsbot.message.log"]._cron_send_pending()
        self.assertEqual(log.status, "sent")
        self.assertEqual(fake.actions("message.send")[0]["body"]["data"]["idempotency_key"],
                         fake2.actions("message.send")[0]["body"]["data"]["idempotency_key"])

    def test_no_phone_is_skipped_without_call(self):
        nophone = self.env["res.partner"].create({"name": "No Phone"})
        with fake_letsbot() as fake:
            wizard = self._wizard(nophone | self.partner)
            result = wizard.action_send()
        self.assertEqual(len(fake.actions("message.send")), 1)
        self.assertEqual(self._logs(nophone).status, "skipped")
        self.assertEqual(self._logs(nophone).reason, "no_phone")
        self.assertEqual(result["params"]["type"], "warning")

    def test_business_outcome_skipped(self):
        send = FakeResponse(200, {"ok": True, "data": {"status": "skipped", "reason": "outside_window",
                                                       "message_id": None, "log_id": 9, "phone": "+966****4567"}})
        with fake_letsbot(send=send):
            self._wizard(self.partner).action_send()
        log = self._logs(self.partner)
        self.assertEqual((log.status, log.reason), ("skipped", "outside_window"))

    def test_send_disabled_blocks(self):
        account = {"enabled": False, "numbers": []}
        with fake_letsbot(account=account) as fake:
            wizard = self._wizard(self.partner)
            self.assertFalse(wizard.can_send)
            self.assertIn("Send from Odoo", wizard.warning)
            with self.assertRaises(UserError):
                wizard.action_send()
        self.assertFalse(fake.actions("message.send"))

    def test_fatal_error_stops_batch(self):
        partners = self.partner | self.env["res.partner"].create({"name": "B", "phone": "+966500000002"})
        send = FakeResponse(410, {"ok": False, "error": {"code": "gone", "message": "gone"}})
        with fake_letsbot(send=send) as fake:
            self._wizard(partners).action_send()
        self.assertEqual(len(fake.actions("message.send")), 1, "the batch stops after a connection error")
        for partner in partners:
            self.assertEqual(self._logs(partner).status, "failed")

    def test_batch_cap(self):
        partners = self.env["res.partner"].create([{"name": "P%s" % i, "phone": "+9665000%05d" % i}
                                                   for i in range(51)])
        with fake_letsbot() as fake:
            wizard = self._wizard(partners)
            self.assertFalse(wizard.can_send)
            self.assertIn("50", wizard.warning)
            with self.assertRaises(UserError):
                wizard.action_send()
        self.assertFalse(fake.actions("message.send"))

    def test_channel_choice(self):
        account = dict(enabled=True, numbers=[
            {"id": 3, "label": "Sales", "phone": "+966****0001", "default": False},
            {"id": 4, "label": "Support", "phone": "+966****0002", "default": True}])
        with fake_letsbot(account=account) as fake:
            wizard = self._wizard(self.partner)
            self.assertTrue(wizard.show_channel)
            self.assertEqual(wizard.channel_id.code, "4")
            wizard.action_send()
        self.assertEqual(fake.actions("message.send")[0]["body"]["data"]["channel_id"], 4)

    def test_form_onchange(self):
        ctx = {"active_model": "res.partner", "active_ids": self.partner.ids, "active_id": self.partner.id}
        with fake_letsbot():
            form = Form(self.env["letsbot.send.wizard"].with_context(**ctx))
            self.assertEqual(len(form.variable_ids), 2)
            with form.variable_ids.edit(1) as line:
                line.source = "=X-42"
            self.assertIn("X-42", form.body_preview)
            wizard = form.save()
        self.assertEqual(wizard.variable_ids[1].source, "=X-42")

    def test_bindings(self):
        service = self.env["letsbot.send.service"]
        service._letsbot_sync_send_bindings()
        action = self.env.ref("letsbot_connector.action_letsbot_send_res_partner")
        self.assertEqual(action.res_model, "letsbot.send.wizard")
        self.assertEqual(action.binding_model_id.model, "res.partner")
        groups = action["group_ids" if "group_ids" in action._fields else "groups_id"]
        self.assertEqual(groups, self.env.ref("base.group_user"))
        if "sale.order" in self.env:
            self.assertTrue(self.env.ref("letsbot_connector.action_letsbot_send_sale_order", raise_if_not_found=False))
        if "helpdesk.ticket" not in self.env:
            self.assertFalse(self.env.ref("letsbot_connector.action_letsbot_send_helpdesk_ticket",
                                          raise_if_not_found=False))
        self.assertEqual(service._letsbot_sync_send_bindings(), 0, "idempotent")
        action.unlink()
        self.assertEqual(service._letsbot_sync_send_bindings(), 1, "re-created when missing")

    # ------------------------------------------------------------------
    # business models (skipped when the app is not installed)
    # ------------------------------------------------------------------
    def test_sale_order_pdf(self):
        if "sale.order" not in self.env:
            self.skipTest("sale not installed")
        order = self.env["sale.order"].create({"partner_id": self.partner.id})
        render, calls = self._patch_pdf()
        with fake_letsbot() as fake, render:
            wizard = self._wizard(order)
            self.assertEqual(wizard.report_id, self.env.ref("sale.action_report_saleorder"))
            self.assertTrue(wizard.attach_pdf, "document header template: PDF attached by default")
            self.assertEqual(wizard.variable_ids[1].source, "name")
            wizard.action_send()
        self.assertEqual(calls, [(wizard.report_id.id, [order.id])])
        data = fake.actions("message.send")[0]["body"]["data"]
        self.assertEqual(base64.b64decode(data["document"]["content_base64"]), PDF)
        self.assertTrue(data["document"]["filename"].endswith(".pdf"))
        self.assertEqual(data["variables"]["ORDER_NUMBER"], order.name)
        self.assertEqual(data["record"]["model"], "sale.order")
        log = self._logs(order)
        self.assertEqual(log.status, "sent")
        self.assertTrue(order.message_ids.filtered(lambda m: "WhatsApp sent via LetsBot" in (m.body or "")))

    def test_sale_order_amount_and_portal(self):
        if "sale.order" not in self.env or "product.product" not in self.env:
            self.skipTest("sale not installed")
        product = self.env["product.product"].create({"name": "Thing", "list_price": 10})
        order = self.env["sale.order"].create({"partner_id": self.partner.id,
                                               "order_line": [(0, 0, {"product_id": product.id})]})
        service = self.env["letsbot.send.service"]
        amount = service._letsbot_eval_source(order, "amount_total")
        self.assertIn(order.currency_id.symbol, amount)
        url = service._letsbot_eval_source(order, ":portal_url")
        self.assertTrue(url.startswith("http") and "access_token" in url, url)
