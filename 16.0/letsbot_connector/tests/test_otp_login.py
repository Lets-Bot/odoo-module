# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Real HTTP login with the WhatsApp code step (/web/login/letsbot-otp)."""
import json
import re
from contextlib import contextmanager
from unittest.mock import patch

import requests

from odoo.tests import HttpCase, tagged

from odoo.addons.letsbot_connector.models import letsbot_tools as lt

from .common import SECRET, WEBHOOK_URL, FakeResponse, Recorder

P = lt.PARAM_PREFIX
PASSWORD = "Letsbot-Test-123!"
CSRF = re.compile(r'name="csrf_token"\s+value="([^"]+)"')


@contextmanager
def letsbot(*responses):
    """Mock LetsBot for the server thread (requests.post) without touching url_open (Session.request)."""
    recorder = Recorder(*(responses or (FakeResponse(200, {"sent": True}),)))
    with patch.object(requests, "post", recorder):
        yield recorder


@tagged("post_install", "-at_install", "letsbot")
class TestOtpLogin(HttpCase):

    def setUp(self):
        super().setUp()
        Params = self.env["ir.config_parameter"].sudo()
        for key, value in (("status", "connected"), ("webhook_url", WEBHOOK_URL), ("webhook_secret", SECRET),
                           ("otp_enabled", "True"), ("otp_login", "True")):
            Params.set_param(P + key, value)
        self.Params = Params
        self.user = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Otp Portal", "login": "otp-login@example.com", "password": PASSWORD,
        })
        self.user.partner_id.phone = "+966501234567"

    # -- helpers ---------------------------------------------------------------
    def _csrf(self, html):
        match = CSRF.search(html)
        self.assertTrue(match, "csrf token in page")
        return match.group(1)

    def _password_step(self, login=None, password=PASSWORD):
        page = self.url_open("/web/login")
        return self.url_open("/web/login", data={
            "login": login or self.user.login, "password": password, "csrf_token": self._csrf(page.text),
        }, allow_redirects=False)

    def _session_uid(self):
        response = self.url_open("/web/session/get_session_info", data=json.dumps({}),
                                 headers={"Content-Type": "application/json"})
        return (response.json().get("result") or {}).get("uid")

    # -- tests -----------------------------------------------------------------
    def test_login_needs_the_whatsapp_code(self):
        with letsbot() as rec:
            response = self._password_step()
            self.assertIn(response.status_code, (302, 303))
            self.assertIn("/web/login/letsbot-otp", response.headers["Location"])
            self.assertFalse(self._session_uid(), "not logged in before the code")
            page = self.url_open("/web/login/letsbot-otp")
            self.assertEqual(len(rec.calls), 1)
            self.assertIn("…4567", page.text)
            self.assertIn('name="otp_code"', page.text)
            # refreshing the page does not send a second code
            page = self.url_open("/web/login/letsbot-otp")
            self.assertEqual(len(rec.calls), 1)
            code = json.loads(rec.calls[0]["data"])["code"]
            self.assertNotIn(code, page.text)

            wrong = self.url_open("/web/login/letsbot-otp", data={
                "otp_code": "000000" if code != "000000" else "111111", "csrf_token": self._csrf(page.text)})
            self.assertIn("alert-danger", wrong.text)
            self.assertFalse(self._session_uid())

            ok = self.url_open("/web/login/letsbot-otp", data={
                "otp_code": code, "csrf_token": self._csrf(wrong.text)}, allow_redirects=False)
            self.assertIn(ok.status_code, (302, 303))
        self.assertEqual(self._session_uid(), self.user.id)

    def test_fail_closed_by_default(self):
        with letsbot(FakeResponse(409, {"sent": False, "error": "no_template"})):
            self._password_step()
            page = self.url_open("/web/login/letsbot-otp")
        self.assertIn("alert-danger", page.text)
        self.assertNotIn('name="otp_code"', page.text)
        self.assertFalse(self._session_uid())

    def test_fail_open_when_the_admin_allows_it(self):
        self.Params.set_param(P + "otp_fail_open", "True")
        with letsbot(requests.ConnectionError("down")):
            self._password_step()
            response = self.url_open("/web/login/letsbot-otp", allow_redirects=False)
        self.assertIn(response.status_code, (302, 303))
        self.assertEqual(self._session_uid(), self.user.id)

    def test_feature_off_means_password_only(self):
        self.Params.set_param(P + "otp_enabled", False)
        with letsbot() as rec:
            response = self._password_step()
        self.assertNotIn("letsbot-otp", response.headers.get("Location", ""))
        self.assertFalse(rec.calls)
        self.assertEqual(self._session_uid(), self.user.id)

    def test_page_never_finalizes_another_2fa(self):
        if "totp_secret" not in self.user._fields:
            self.skipTest("auth_totp not installed")
        self.user.sudo().totp_secret = "JBSWY3DPEHPK3PXP"
        with letsbot() as rec:
            response = self._password_step()
            self.assertIn("/web/login/totp", response.headers["Location"])
            bypass = self.url_open("/web/login/letsbot-otp", allow_redirects=False)
        self.assertIn(bypass.status_code, (302, 303))
        self.assertIn("/web/login/totp", bypass.headers["Location"])
        self.assertFalse(rec.calls)
        self.assertFalse(self._session_uid())

    def test_without_partial_session_redirects_to_login(self):
        response = self.url_open("/web/login/letsbot-otp", allow_redirects=False)
        self.assertIn(response.status_code, (302, 303))
        self.assertIn("/web/login", response.headers["Location"])
