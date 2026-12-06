# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
import json
from unittest.mock import patch

import requests

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import mock_post
from .send_common import LetsbotSendCase, fake_letsbot


@tagged("post_install", "-at_install", "letsbot")
class TestServerAction(LetsbotSendCase):

    def _action(self, **vals):
        values = {
            "name": "WhatsApp order ready",
            "model_id": self.env["ir.model"]._get_id("res.partner"),
            "state": "letsbot_whatsapp",
            "letsbot_template_slug": "order_ready",
            "letsbot_variables": json.dumps({"ORDER_NUMBER": "=N-1"}),
        }
        values.update(vals)
        return self.env["ir.actions.server"].create(values)

    def _logs(self, record):
        return self.env["letsbot.message.log"].search([("res_model", "=", record._name), ("res_id", "=", record.id)])

    def test_state_exists(self):
        states = dict(self.env["ir.actions.server"]._fields["state"]._description_selection(self.env))
        self.assertIn("letsbot_whatsapp", states)
        runner, multi = self._action()._get_runner() if hasattr(self.env["ir.actions.server"], "_get_runner") \
            else (getattr(type(self.env["ir.actions.server"]), "_run_action_letsbot_whatsapp_multi"), True)
        self.assertTrue(runner and multi)

    def test_validation(self):
        with self.assertRaises(ValidationError):
            self._action(letsbot_template_slug=False)
        with self.assertRaises(ValidationError):
            self._action(letsbot_variables="not json")

    def test_run_queues_then_cron_sends(self):
        action = self._action()
        with mock_post(AssertionError("no network I/O inside the transaction")) as rec:
            action.with_context(active_model="res.partner", active_id=self.partner.id,
                                active_ids=self.partner.ids).run()
        self.assertFalse(rec.calls)
        log = self._logs(self.partner)
        self.assertEqual((log.status, log.origin), ("pending", "automation"))
        cron = self.env.ref("letsbot_connector.ir_cron_letsbot_message_send")
        self.assertTrue(self.env["ir.cron.trigger"].sudo().search([("cron_id", "=", cron.id)]), "cron triggered")
        with fake_letsbot() as fake:
            self.assertEqual(self.env["letsbot.message.log"]._cron_send_pending(), 1)
        self.assertEqual(log.status, "sent")
        data = fake.actions("message.send")[0]["body"]["data"]
        self.assertEqual(data["variables"]["ORDER_NUMBER"], "N-1")
        self.assertEqual(data["variables"]["CUSTOMER_NAME"], "Reem", "missing token filled by the default mapping")
        self.assertIn(data["language"], ("ar", "en"))
        self.assertTrue(self.partner.message_ids.filtered(lambda m: "WhatsApp sent via LetsBot" in (m.body or "")))

    def test_failure_never_raises(self):
        action = self._action()
        action.with_context(active_model="res.partner", active_id=self.partner.id, active_ids=self.partner.ids).run()
        log = self._logs(self.partner)
        with mock_post(requests.ConnectionError("down")):
            self.env["letsbot.message.log"]._cron_send_pending()
        self.assertEqual(log.status, "pending", "network errors are retried")
        self.assertEqual(log.attempts, 1)
        log.next_attempt_at = "2000-01-01 00:00:00"
        with fake_letsbot(send=ValueError("boom")), \
                mute_logger("odoo.addons.letsbot_connector.models.letsbot_send_service"):
            self.env["letsbot.message.log"]._cron_send_pending()
        self.assertEqual(log.status, "failed", "unexpected errors fail the row without raising")
        self.assertTrue(self.partner.message_ids.filtered(lambda m: "WhatsApp failed via LetsBot" in (m.body or "")))

    def test_queue_error_does_not_raise(self):
        action = self._action()
        Service = type(self.env["letsbot.send.service"])

        def boom(*args, **kwargs):
            raise RuntimeError("queue failure")
        with patch.object(Service, "_letsbot_queue", boom), \
                mute_logger("odoo.addons.letsbot_connector.models.ir_actions_server"):
            action.with_context(active_model="res.partner", active_id=self.partner.id,
                                active_ids=self.partner.ids).run()
        self.assertFalse(self._logs(self.partner), "an automation rule never rolls back because of WhatsApp")

    def test_mail_thread_helper(self):
        logs = self.partner.letsbot_send_whatsapp("order_ready", {"ORDER_NUMBER": "C-9"}, language="en")
        self.assertEqual((logs.status, logs.origin, logs.language), ("pending", "code", "en"))
        with fake_letsbot() as fake:
            logs._letsbot_deliver()
        data = fake.actions("message.send")[0]["body"]["data"]
        self.assertEqual(data["variables"]["ORDER_NUMBER"], "C-9")
        self.assertEqual(logs.status, "sent")

    def test_status_refresh(self):
        logs = self.partner.letsbot_send_whatsapp("order_ready", {"ORDER_NUMBER": "C-9"})
        with fake_letsbot() as fake:
            logs._letsbot_deliver()
            fake.status = {logs.letsbot_message_id: "read"}
            self.assertEqual(self.env["letsbot.message.log"]._cron_refresh_status(), 1)
        self.assertEqual(logs.status, "read")
        self.assertEqual(fake.actions("message.status")[0]["body"]["data"]["ids"], [logs.letsbot_message_id])
