# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Sign-up phone verification over real HTTP (/web/signup, two steps)."""
import json
import re
from contextlib import contextmanager
from unittest.mock import patch

import requests

from odoo.tests import HttpCase, tagged

from odoo.addons.letsbot_connector.models import letsbot_tools as lt
from odoo.addons.letsbot_connector.tests.common import SECRET, WEBHOOK_URL, FakeResponse, Recorder

P = lt.PARAM_PREFIX
CSRF = re.compile(r'name="csrf_token"\s+value="([^"]+)"')
LOGIN = "new-customer@example.com"


@contextmanager
def letsbot(*responses):
    recorder = Recorder(*(responses or (FakeResponse(200, {"sent": True}),)))
    with patch.object(requests, "post", recorder):
        yield recorder


@tagged("post_install", "-at_install", "letsbot")
class TestSignupOtp(HttpCase):

    def setUp(self):
        super().setUp()
        Params = self.env["ir.config_parameter"].sudo()
        for key, value in (("status", "connected"), ("webhook_url", WEBHOOK_URL), ("webhook_secret", SECRET),
                           ("otp_enabled", "True"), ("otp_signup", "True")):
            Params.set_param(P + key, value)
        Params.set_param("auth_signup.invitation_scope", "b2c")
        self.Params = Params
        self.Users = self.env["res.users"].sudo().with_context(active_test=False)

    def _csrf(self, html):
        match = CSRF.search(html)
        self.assertTrue(match, "csrf token in page")
        return match.group(1)

    def _form(self, page, **extra):
        data = {"login": LOGIN, "name": "New Customer", "password": "Letsbot-Test-123!",
                "confirm_password": "Letsbot-Test-123!", "phone": "+966 50 123 4567",
                "csrf_token": self._csrf(page.text)}
        data.update(extra)
        return data

    def test_signup_requires_the_whatsapp_code(self):
        self.Params.set_param(P + "otp_login", "True")  # the login right after the sign-up must not ask again
        page = self.url_open("/web/signup")
        self.assertIn('name="phone"', page.text)
        with letsbot() as rec:
            step1 = self.url_open("/web/signup", data=self._form(page))
            self.assertEqual(len(rec.calls), 1, step1.text[-2500:])
            payload = json.loads(rec.calls[0]["data"])
            self.assertEqual(payload["purpose"], "signup")
            self.assertEqual(payload["phone"], "+966501234567")
            self.assertIn('name="letsbot_otp_code"', step1.text)
            self.assertFalse(self.Users.search_count([("login", "=", LOGIN)]), "no account before the code")

            code = payload["code"]
            wrong = self.url_open("/web/signup", data={
                "letsbot_otp_code": "000000" if code != "000000" else "111111", "csrf_token": self._csrf(step1.text)})
            self.assertIn("alert-danger", wrong.text)
            self.assertFalse(self.Users.search_count([("login", "=", LOGIN)]))

            done = self.url_open("/web/signup", data={"letsbot_otp_code": code, "csrf_token": self._csrf(wrong.text)})
            self.assertEqual(len(rec.calls), 1, "no second code after the sign-up (login step skipped)")
        self.assertEqual(done.status_code, 200)
        user = self.Users.search([("login", "=", LOGIN)])
        self.assertTrue(user, "account created after the code")
        partner = user.partner_id
        phone = partner.mobile if "mobile" in partner._fields and partner.mobile else partner.phone
        self.assertEqual(phone, "+966501234567")

    def test_invalid_phone_is_refused_before_any_send(self):
        page = self.url_open("/web/signup")
        with letsbot() as rec:
            response = self.url_open("/web/signup", data=self._form(page, phone="12"))
        self.assertFalse(rec.calls)
        self.assertIn("alert-danger", response.text)
        self.assertFalse(self.Users.search_count([("login", "=", LOGIN)]))

    def test_delivery_error_blocks_the_signup(self):
        page = self.url_open("/web/signup")
        with letsbot(FakeResponse(403, {"sent": False, "error": "otp_disabled"})):
            response = self.url_open("/web/signup", data=self._form(page))
        self.assertIn("alert-danger", response.text)
        self.assertFalse(self.Users.search_count([("login", "=", LOGIN)]))

    def test_switch_off_keeps_the_normal_signup(self):
        self.Params.set_param(P + "otp_signup", False)
        page = self.url_open("/web/signup")
        self.assertNotIn('name="phone"', page.text)
        with letsbot() as rec:
            data = self._form(page)
            data.pop("phone")
            self.url_open("/web/signup", data=data)
        self.assertFalse(rec.calls)
        self.assertTrue(self.Users.search_count([("login", "=", LOGIN)]))
