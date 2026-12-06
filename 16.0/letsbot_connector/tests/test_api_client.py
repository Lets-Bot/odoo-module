# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
import json

import requests

from odoo.tests import tagged

from odoo.addons.letsbot_connector.models.letsbot_api import LetsbotApiError

from .common import P, WEBHOOK_URL, FakeResponse, mock_post
from .send_common import LetsbotSendCase, fake_letsbot


@tagged("post_install", "-at_install", "letsbot")
class TestApiClient(LetsbotSendCase):

    def test_request_shape_and_signature(self):
        with fake_letsbot() as fake:
            data = self.env["letsbot.api"]._letsbot_call("account.info", {})
        self.assertTrue(data["enabled"])
        call = fake.calls[0]
        self.assertEqual(call["url"], WEBHOOK_URL + "/api")
        self.assertFalse(call["allow_redirects"])
        self.assertEqual(call["timeout"], 30)
        self.assertSigned(call)
        self.assertEqual(call["headers"]["X-LetsBot-Action"], "account.info")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertTrue(call["headers"]["User-Agent"].startswith("LetsBot-Odoo-Connector/"))
        body = call["body"]
        self.assertEqual(body["protocol"], 1)
        self.assertEqual(body["action"], "account.info")
        self.assertEqual(len(body["request_id"]), 36)
        self.assertEqual(body["odoo_user"]["id"], self.env.user.id)
        self.assertEqual(body["company"]["id"], self.env.company.id)
        self.assertEqual(body["data"], {})

    def test_not_connected(self):
        self.Params.set_param(P + "status", "revoked")
        with mock_post(AssertionError("must not call")) as rec:
            with self.assertRaises(LetsbotApiError) as cm:
                self.env["letsbot.api"]._letsbot_call("account.info", {})
        self.assertEqual(cm.exception.code, "not_connected")
        self.assertFalse(rec.calls)

    def _error(self, status, code, message="nope"):
        response = FakeResponse(status, {"ok": False, "error": {"code": code, "message": message}})
        with mock_post(response):
            with self.assertRaises(LetsbotApiError) as cm:
                self.env["letsbot.api"]._letsbot_call("message.send", {"x": 1})
        return cm.exception

    def test_error_mapping(self):
        exc = self._error(403, "send_disabled")
        self.assertEqual((exc.code, exc.http_status), ("send_disabled", 403))
        self.assertIn("Send from Odoo", str(exc.args[0]))
        self.assertTrue(exc.fatal)
        exc = self._error(410, "gone")
        self.assertIn("Reconnect", str(exc.args[0]))
        exc = self._error(429, "rate_limited")
        self.assertEqual(exc.code, "rate_limited")
        exc = self._error(422, "invalid_channel", "Channel 9 is not yours")
        self.assertEqual(exc.code, "invalid_channel")
        self.assertIn("Channel 9 is not yours", str(exc.args[0]))
        self.assertFalse(exc.retryable)
        exc = self._error(502, "whatever")
        self.assertEqual(exc.code, "server_error")
        self.assertTrue(exc.retryable)

    def test_transport_errors(self):
        with mock_post(requests.Timeout("slow")):
            with self.assertRaises(LetsbotApiError) as cm:
                self.env["letsbot.api"]._letsbot_call("account.info")
        self.assertEqual(cm.exception.code, "timeout")
        self.assertTrue(cm.exception.retryable)
        with mock_post(requests.ConnectionError("down")):
            with self.assertRaises(LetsbotApiError) as cm:
                self.env["letsbot.api"]._letsbot_call("account.info")
        self.assertEqual(cm.exception.code, "network")
        with mock_post(FakeResponse(200, text="<html>")):
            with self.assertRaises(LetsbotApiError) as cm:
                self.env["letsbot.api"]._letsbot_call("account.info")
        self.assertEqual(cm.exception.code, "invalid_response")

    def test_cache(self):
        Api = self.env["letsbot.api"]
        with fake_letsbot() as fake:
            first = Api._letsbot_templates()
            second = Api._letsbot_templates()
            Api._letsbot_account_info()
        self.assertEqual(first, second)
        self.assertEqual(len(fake.actions("templates.list")), 1, "templates.list is cached")
        self.assertEqual(len(fake.actions("account.info")), 1)
        Api._letsbot_cache_clear()
        with fake_letsbot() as fake:
            Api._letsbot_templates()
        self.assertEqual(len(fake.actions("templates.list")), 1)

    def test_peer_signature(self):
        """The OTP feature calls _letsbot_call(action, data): keep the signature."""
        with fake_letsbot() as fake:
            self.env["letsbot.api"]._letsbot_call("templates.list", {})
        self.assertEqual(json.loads(fake.calls[0]["raw"])["action"], "templates.list")
