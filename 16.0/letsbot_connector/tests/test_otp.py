# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""WhatsApp verification codes: generation, hashing, limits, delivery contract (§D)."""
import json
import logging
from datetime import timedelta

import requests

from odoo import fields
from odoo.tests import tagged

from odoo.addons.letsbot_connector.models import letsbot_tools as lt

from .common import SECRET, WEBHOOK_URL, FakeResponse, LetsbotCase, mock_post

P = lt.PARAM_PREFIX
PHONE = "+966501234567"


def enable_otp(params, login=True, signup=True, fail_open=False):
    params.set_param(P + "otp_enabled", "True")
    params.set_param(P + "otp_login", "True" if login else False)
    params.set_param(P + "otp_signup", "True" if signup else False)
    params.set_param(P + "otp_fail_open", "True" if fail_open else False)


def sent_code(recorder, index=-1):
    return json.loads(recorder.calls[index]["data"])["code"]


def other_code(code):
    return "000000" if code != "000000" else "111111"


@tagged("post_install", "-at_install", "letsbot")
class TestOtp(LetsbotCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Otp = cls.env["letsbot.otp"].sudo()
        cls.user = cls.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Otp User", "login": "otp-user@example.com", "password": "Letsbot-Test-123!",
        })
        cls.user.partner_id.phone = "+966 50 123 4567"

    def _age_sends(self):
        self.Otp.search([]).write({"sent_at": fields.Datetime.now() - timedelta(minutes=2)})

    # -- pure helpers ------------------------------------------------------
    def test_normalize_phone(self):
        n = lt.normalize_phone
        self.assertEqual(n("+966 50 123 4567"), PHONE)
        self.assertEqual(n("00966501234567", "966"), PHONE)
        self.assertEqual(n("966501234567", "966"), PHONE)
        self.assertEqual(n("0501234567", "966"), PHONE)
        self.assertEqual(n("050-123-4567", "966"), PHONE)
        self.assertEqual(n("501234567", "966"), PHONE)
        self.assertEqual(n("+20 100 123 4567", "966"), "+201001234567")
        self.assertEqual(n("01001234567", "20"), "+201001234567")
        for bad in (None, "", "abc", "+12", "+0501234567", "1" * 20):
            self.assertIsNone(n(bad, "966"), bad)
        self.assertIsNone(n("0501234567"), "a national number needs the company country")
        self.assertEqual(lt.mask_phone(PHONE), "…4567")

    def test_user_phone_uses_company_country(self):
        saudi = self.env.ref("base.sa")
        self.user.company_id.country_id = saudi
        self.user.partner_id.phone = "0501234567"
        if "mobile" in self.user.partner_id._fields:
            self.user.partner_id.mobile = False
        self.assertEqual(self.Otp._otp_user_phone(self.user), PHONE)

    def test_defaults_are_off(self):
        self.assertFalse(self.Otp._otp_enabled("login"))
        self.assertFalse(self.Otp._otp_enabled("signup"))
        self.assertFalse(self.Otp._otp_fail_open())
        self.assertIsNone(self.user._mfa_type())
        self.assertIsNone(self.user._mfa_url())
        settings = self.env["res.config.settings"].create({})
        self.assertFalse(settings.letsbot_otp_enabled)
        self.assertFalse(settings.letsbot_otp_login)
        self.assertFalse(settings.letsbot_otp_signup)
        self.assertFalse(settings.letsbot_otp_fail_open)

    def test_settings_write_params(self):
        settings = self.env["res.config.settings"].create({
            "letsbot_otp_enabled": True, "letsbot_otp_login": True, "letsbot_otp_signup": False})
        settings.execute()
        self.assertTrue(self.Otp._otp_enabled("login"))
        self.assertFalse(self.Otp._otp_enabled("signup"))
        self.Params.set_param(P + "otp_enabled", False)
        self.assertFalse(self.Otp._otp_enabled("login"), "master switch wins")

    # -- delivery contract ------------------------------------------------
    def test_issue_posts_signed_contract_and_never_stores_the_code(self):
        self._connect()
        with mock_post(FakeResponse(200, {"sent": True})) as rec, \
                self.assertLogs("odoo.addons.letsbot_connector", level=logging.INFO) as logs:
            record, error = self.Otp._otp_issue("login", PHONE, user=self.user, lang="ar_001")
        self.assertFalse(error)
        self.assertEqual(record.state, "sent")
        call = rec.calls[0]
        self.assertEqual(call["url"], WEBHOOK_URL + "/otp")
        self.assertEqual(call["timeout"], 5)
        self.assertFalse(call["allow_redirects"])
        self.assertTrue(lt.verify_signature(SECRET, call["data"], call["headers"]["X-LetsBot-Signature"]))
        self.assertEqual(call["headers"]["X-LetsBot-Event"], "odoo.otp")
        payload = json.loads(call["data"])
        self.assertEqual(set(payload), {"protocol", "type", "phone", "code", "purpose", "lang", "ttl_minutes"})
        self.assertEqual(payload["protocol"], 1)
        self.assertEqual(payload["type"], "odoo.otp")
        self.assertEqual(payload["phone"], PHONE)
        self.assertEqual(payload["purpose"], "login")
        self.assertEqual(payload["lang"], "ar_001")
        self.assertEqual(payload["ttl_minutes"], 5)
        self.assertRegex(payload["code"], r"^\d{6}$")
        code = payload["code"]
        # never stored, never logged
        self.assertNotIn("code", record._fields)
        self.assertNotEqual(record.code_hash, code)
        self.assertNotEqual(record.salt, code)
        self.assertEqual(len(record.code_hash), 64)
        self.assertNotEqual(record.code_hash, lt.hash_token(code))
        output = "\n".join(logs.output)
        self.assertNotIn(code, output)
        self.assertNotIn("501234567", output)
        self.assertIn("…4567", output)
        self.assertLessEqual(record.expires_at, fields.Datetime.now() + timedelta(minutes=5, seconds=1))

    def test_verify_right_wrong_single_use(self):
        self._connect()
        with mock_post(FakeResponse(200, {"sent": True})) as rec:
            record, error = self.Otp._otp_issue("login", PHONE, user=self.user)
        self.assertFalse(error)
        code = sent_code(rec)
        self.assertEqual(record._otp_verify(other_code(code)), "wrong_code")
        self.assertEqual(record.attempts, 1)
        self.assertFalse(record._otp_verify(" %s " % code), "spaces are ignored")
        self.assertEqual(record.state, "used")
        self.assertEqual(record._otp_verify(code), "expired", "single use")

    def test_max_attempts_locks_the_code(self):
        self._connect()
        with mock_post(FakeResponse(200, {"sent": True})) as rec:
            record, _error = self.Otp._otp_issue("login", PHONE, user=self.user)
        code = sent_code(rec)
        for _i in range(4):
            self.assertEqual(record._otp_verify(other_code(code)), "wrong_code")
        self.assertEqual(record._otp_verify(other_code(code)), "too_many_attempts")
        self.assertEqual(record.state, "cancelled")
        self.assertEqual(record._otp_verify(code), "expired", "locked after 5 attempts")

    def test_expired_code(self):
        self._connect()
        with mock_post(FakeResponse(200, {"sent": True})) as rec:
            record, _error = self.Otp._otp_issue("login", PHONE, user=self.user)
        record.write({"expires_at": fields.Datetime.now() - timedelta(seconds=1)})
        self.assertEqual(record._otp_verify(sent_code(rec)), "expired")

    def test_cooldown_and_hourly_cap(self):
        self._connect()
        with mock_post(FakeResponse(200, {"sent": True})) as rec:
            first, error = self.Otp._otp_issue("login", PHONE, user=self.user)
            again, error2 = self.Otp._otp_issue("login", PHONE, user=self.user)
        self.assertFalse(error)
        self.assertEqual(error2, "cooldown")
        self.assertEqual(again, first)
        self.assertGreater(first._otp_seconds_to_resend(), 50)
        self.assertEqual(len(rec.calls), 1, "no second send during the cooldown")
        # a new code cancels the previous one
        self._age_sends()
        with mock_post(FakeResponse(200, {"sent": True})):
            _second, error = self.Otp._otp_issue("login", PHONE, user=self.user)
        self.assertFalse(error)
        self.assertEqual(first.state, "cancelled")
        # hourly cap per number
        for _i in range(lt.OTP_MAX_SENDS_PER_HOUR):
            self.Otp.create({"phone": PHONE, "purpose": "signup", "code_hash": "x" * 64, "state": "cancelled",
                             "expires_at": fields.Datetime.now(),
                             "sent_at": fields.Datetime.now() - timedelta(minutes=5)})
        with mock_post(FakeResponse(200, {"sent": True})) as rec:
            _r, error = self.Otp._otp_issue("signup", PHONE)
        self.assertEqual(error, "too_many_sends")
        self.assertFalse(rec.calls)

    def test_letsbot_errors_are_mapped(self):
        self._connect()
        cases = [
            (FakeResponse(403, {"sent": False, "error": "otp_disabled"}), "otp_disabled"),
            (FakeResponse(409, {"sent": False, "error": "no_template"}), "no_template"),
            (FakeResponse(429, {"sent": False, "error": "rate_limited"}), "rate_limited"),
            (FakeResponse(502, {"sent": False, "error": "send_failed"}), "send_failed"),
            (FakeResponse(401, {"ok": False}), "unauthorized"),
            (FakeResponse(500, None, text="boom"), "http_error"),
            (requests.ConnectionError("down"), "network"),
        ]
        for response, expected in cases:
            self.Otp.search([]).unlink()
            with mock_post(response):
                record, error = self.Otp._otp_issue("login", PHONE, user=self.user)
            self.assertEqual(error, expected)
            self.assertEqual(record.state, "failed")
            self.assertTrue(self.Otp._otp_message(error))
        # a failed send does not start the cooldown
        with mock_post(FakeResponse(200, {"sent": True})):
            _record, error = self.Otp._otp_issue("login", PHONE, user=self.user)
        self.assertFalse(error)
        self.Otp.search([]).unlink()
        with mock_post(FakeResponse(410, {"ok": False})):
            _record, error = self.Otp._otp_issue("login", PHONE, user=self.user)
        self.assertEqual(error, "gone")
        self.assertEqual(self.Params.get_param(P + "status"), "revoked")

    def test_not_connected_sends_nothing(self):
        with mock_post(FakeResponse(200, {"sent": True})) as rec:
            _record, error = self.Otp._otp_issue("login", PHONE, user=self.user)
        self.assertEqual(error, "not_connected")
        self.assertFalse(rec.calls)

    def test_fail_open_only_for_delivery_errors(self):
        self.assertFalse(self.Otp._otp_can_fail_open("network"), "default: fail closed")
        enable_otp(self.Params, fail_open=True)
        self.assertTrue(self.Otp._otp_can_fail_open("network"))
        self.assertTrue(self.Otp._otp_can_fail_open("no_template"))
        for error in ("rate_limited", "cooldown", "too_many_sends", "wrong_code", False):
            self.assertFalse(self.Otp._otp_can_fail_open(error), error)

    # -- login (2-step) -----------------------------------------------------
    def test_mfa_only_when_switches_on_and_phone(self):
        enable_otp(self.Params, login=False)
        self.assertIsNone(self.user._mfa_url())
        enable_otp(self.Params, login=True)
        self.assertEqual(self.user._mfa_type(), "letsbot_otp")
        self.assertEqual(self.user._mfa_url(), "/web/login/letsbot-otp")
        self.user.partner_id.phone = False
        if "mobile" in self.user.partner_id._fields:
            self.user.partner_id.mobile = False
        self.assertIsNone(self.user._mfa_url(), "no phone: password only")

    def test_admin_and_superuser_never_asked(self):
        enable_otp(self.Params)
        admin = self.env.ref("base.user_admin")
        admin.partner_id.phone = PHONE
        self.assertIsNone(admin._mfa_type())
        self.assertIsNone(self.env["res.users"].browse(1)._mfa_type())

    def test_totp_keeps_precedence(self):
        enable_otp(self.Params)
        if "totp_secret" not in self.user._fields:
            self.skipTest("auth_totp not installed")
        self.user.sudo().totp_secret = "JBSWY3DPEHPK3PXP"
        self.assertEqual(self.user._mfa_type(), "totp")
        self.assertEqual(self.user._mfa_url(), "/web/login/totp")

    def test_cleanup_cron(self):
        old = self.Otp.create({"phone": PHONE, "purpose": "login", "code_hash": "x" * 64,
                               "expires_at": fields.Datetime.now()})
        self.env.cr.execute("UPDATE letsbot_otp SET create_date = now() - interval '2 days' WHERE id = %s",
                            [old.id])
        self.env.invalidate_all() if hasattr(self.env, "invalidate_all") else old.invalidate_cache()
        fresh = self.Otp.create({"phone": PHONE, "purpose": "login", "code_hash": "y" * 64,
                                 "expires_at": fields.Datetime.now()})
        self.assertEqual(self.Otp._cron_cleanup(), 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(self.env.ref("letsbot_connector.ir_cron_letsbot_otp_cleanup"))
