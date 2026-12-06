# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""WhatsApp verification codes for logins and sign-ups (LETSBOT-CONTRACT.md §D).

Everything that makes a code safe lives here, in Odoo: generation, hashing
(the plain code is never stored), expiry, attempts, resend cooldown and the
per-number hourly cap. LetsBot only delivers the message through the
merchant's WhatsApp number.
"""
import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import timedelta

import requests

from odoo import _, api, fields, models, release, SUPERUSER_ID

from . import letsbot_tools as lt

_logger = logging.getLogger(__name__)
P = lt.PARAM_PREFIX

# Delivery errors that may fall back to password-only when the admin allows it
# (letsbot_connector.otp_fail_open). Rate limits never do: an attacker could
# trigger them on purpose.
FAIL_OPEN_ERRORS = frozenset({
    "not_connected", "network", "http_error", "otp_disabled", "no_template",
    "no_channel", "send_failed", "unauthorized", "gone", "invalid",
})


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


class LetsbotOtp(models.Model):
    _name = "letsbot.otp"
    _description = "LetsBot WhatsApp Verification Code"
    _order = "id desc"

    user_id = fields.Many2one("res.users", ondelete="cascade", index=True, readonly=True)
    partner_id = fields.Many2one("res.partner", ondelete="cascade", readonly=True)
    phone = fields.Char(required=True, index=True, readonly=True)
    purpose = fields.Selection([("login", "Login"), ("signup", "Sign-up")], required=True, readonly=True)
    salt = fields.Char(required=True, readonly=True, default=lambda self: secrets.token_hex(8))
    code_hash = fields.Char(required=True, readonly=True)
    expires_at = fields.Datetime(required=True, readonly=True, index=True)
    # explicit default: 17.0 stores NULL otherwise
    attempts = fields.Integer(default=0, readonly=True)
    sent_at = fields.Datetime(readonly=True, index=True)
    state = fields.Selection(
        [("pending", "Pending"), ("sent", "Sent"), ("failed", "Not delivered"),
         ("used", "Used"), ("cancelled", "Cancelled")],
        default="pending", required=True, readonly=True, index=True)
    error = fields.Char(readonly=True)

    # ------------------------------------------------------------------
    # configuration
    # ------------------------------------------------------------------
    @api.model
    def _otp_param(self, key, default=None):
        return self.env["ir.config_parameter"].sudo().get_param(P + key, default)

    @api.model
    def _otp_int(self, key, default, low, high):
        try:
            value = int(self._otp_param(key, default) or default)
        except (TypeError, ValueError):
            value = default
        return max(low, min(value, high))

    @api.model
    def _otp_length(self):
        return self._otp_int("otp_length", lt.OTP_LENGTH, 4, 8)

    @api.model
    def _otp_ttl(self):
        return self._otp_int("otp_ttl_minutes", lt.OTP_TTL_MINUTES, 1, 30)

    @api.model
    def _otp_max_attempts(self):
        return self._otp_int("otp_max_attempts", lt.OTP_MAX_ATTEMPTS, 1, 10)

    @api.model
    def _otp_cooldown(self):
        return self._otp_int("otp_resend_cooldown", lt.OTP_RESEND_COOLDOWN, 10, 600)

    @api.model
    def _otp_enabled(self, purpose):
        """Master switch + the switch of ``purpose`` (login | signup)."""
        if not _truthy(self._otp_param("otp_enabled")):
            return False
        return _truthy(self._otp_param("otp_" + purpose))

    @api.model
    def _otp_fail_open(self):
        return _truthy(self._otp_param("otp_fail_open"))

    @api.model
    def _otp_calling_code(self, company=None):
        company = company or self.env.company
        country = company.country_id or company.partner_id.country_id
        return country.phone_code if country else None

    @api.model
    def _otp_normalize(self, raw, company=None):
        return lt.normalize_phone(raw, self._otp_calling_code(company))

    @api.model
    def _otp_user_phone(self, user):
        """E.164 phone of ``user`` (mobile first when the series has it) or None."""
        partner = user.sudo().partner_id
        for fname in ("mobile", "phone"):
            if fname in partner._fields and partner[fname]:
                phone = self._otp_normalize(partner[fname], user.sudo().company_id)
                if phone:
                    return phone
        return None

    # ------------------------------------------------------------------
    # hashing
    # ------------------------------------------------------------------
    @api.model
    def _otp_hash(self, salt, purpose, phone, code):
        secret = self.env["ir.config_parameter"].sudo().get_param("database.secret") or ""
        message = "letsbot_connector.otp:%s:%s:%s:%s" % (salt, purpose, phone, code)
        return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------
    # issue + deliver
    # ------------------------------------------------------------------
    @api.model
    def _otp_issue(self, purpose, phone, user=None, partner=None, lang=None):
        """Create a code for ``phone`` and have LetsBot deliver it.

        :return: ``(record, error_code)``; error_code is False on success.
                 Local errors: ``invalid_phone``, ``cooldown``, ``too_many_sends``.
        """
        assert purpose in lt.OTP_PURPOSES
        if not phone or not phone.startswith("+"):
            return self.browse(), "invalid_phone"
        now = fields.Datetime.now()
        Otp = self.sudo()
        target = [("purpose", "=", purpose)]
        target += [("user_id", "=", user.id)] if user else [("phone", "=", phone)]
        last = Otp.search(target + [("sent_at", "!=", False), ("state", "!=", "failed")],
                          order="sent_at desc", limit=1)
        if last and last.sent_at > now - timedelta(seconds=self._otp_cooldown()):
            return last, "cooldown"
        hourly = Otp.search_count([("phone", "=", phone), ("sent_at", ">", now - timedelta(hours=1))])
        if hourly >= lt.OTP_MAX_SENDS_PER_HOUR:
            return self.browse(), "too_many_sends"
        # only the latest code of a target is valid
        Otp.search(target + [("state", "in", ("pending", "sent"))]).write({"state": "cancelled"})

        length = self._otp_length()
        code = str(secrets.randbelow(10 ** length)).zfill(length)
        salt = secrets.token_hex(8)
        record = Otp.create({
            "user_id": user.id if user else False,
            "partner_id": (partner or (user.partner_id if user else self.env["res.partner"])).id or False,
            "phone": phone,
            "purpose": purpose,
            "salt": salt,
            "code_hash": self._otp_hash(salt, purpose, phone, code),
            "expires_at": now + timedelta(minutes=self._otp_ttl()),
            "sent_at": now,
        })
        error = self._otp_deliver(phone, code, purpose, lang)
        record.write({"state": "failed" if error else "sent", "error": error or False})
        _logger.info("LetsBot verification code (%s) for %s: %s", purpose, lt.mask_phone(phone), error or "sent")
        return record, error

    @api.model
    def _otp_deliver(self, phone, code, purpose, lang=None):
        """POST the code to LetsBot (signed like the webhooks). Returns an error code or False.

        The code is never logged and never stored in clear.
        """
        Params = self.env["ir.config_parameter"].sudo()
        url = Params.get_param(P + "webhook_url")
        secret = Params.get_param(P + "webhook_secret")
        if Params.get_param(P + "status") != "connected" or not url or not secret:
            return "not_connected"
        payload = {
            "protocol": lt.PROTOCOL_VERSION,
            "type": "odoo.otp",
            "phone": phone,
            "code": code,
            "purpose": purpose,
            "lang": lang or self.env.lang or "en_US",
            "ttl_minutes": self._otp_ttl(),
        }
        body = lt.dumps(payload)
        Events = self.env["letsbot.webhook.event"].sudo()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "LetsBot-Odoo-Connector/%s (Odoo %s)" % (Events._letsbot_module_version(), release.version),
            "X-LetsBot-Signature": lt.signature_header(secret, body),
            "X-LetsBot-Event": "odoo.otp",
            "X-LetsBot-Delivery": str(uuid.uuid4()),
            "X-Odoo-Database": self.env.cr.dbname,
        }
        try:
            response = requests.post(url.rstrip("/") + "/otp", data=body, headers=headers,
                                     timeout=lt.OTP_HTTP_TIMEOUT, allow_redirects=False)
        except requests.RequestException as exc:
            _logger.warning("LetsBot verification code not delivered (network): %s", type(exc).__name__)
            return "network"
        try:
            answer = response.json()
        except ValueError:
            answer = None
        answer = answer if isinstance(answer, dict) else {}
        if 200 <= response.status_code < 300 and answer.get("sent") is True:
            return False
        if response.status_code == 410:
            Params.set_param(P + "status", "revoked")
            return "gone"
        if response.status_code == 401:
            return "unauthorized"
        error = answer.get("error")
        if isinstance(error, str) and error.replace("_", "").isalnum() and len(error) <= 32:
            return error
        if response.status_code == 429:
            return "rate_limited"
        return "http_error"

    # ------------------------------------------------------------------
    # verify
    # ------------------------------------------------------------------
    def _otp_verify(self, code):
        """Check ``code`` against self. Returns an error code or False (verified, now used)."""
        self.ensure_one()
        record = self.sudo()
        if record.state != "sent":
            return "expired" if record.state in ("used", "cancelled") else "not_sent"
        if record.expires_at < fields.Datetime.now():
            record.write({"state": "cancelled"})
            return "expired"
        if record.attempts >= self._otp_max_attempts():
            record.write({"state": "cancelled"})
            return "too_many_attempts"
        code = "".join(ch for ch in str(code or "") if ch.isdigit())
        expected = record.code_hash
        given = self._otp_hash(record.salt, record.purpose, record.phone, code)
        attempts = record.attempts + 1
        if code and hmac.compare_digest(expected, given):
            record.write({"state": "used", "attempts": attempts})
            return False
        vals = {"attempts": attempts}
        if attempts >= self._otp_max_attempts():
            vals["state"] = "cancelled"
            record.write(vals)
            return "too_many_attempts"
        record.write(vals)
        return "wrong_code"

    def _otp_seconds_to_resend(self):
        if not self or not self.sent_at:
            return 0
        delta = self.sent_at + timedelta(seconds=self._otp_cooldown()) - fields.Datetime.now()
        return max(0, int(delta.total_seconds()))

    # ------------------------------------------------------------------
    # messages (translated in the env's language)
    # ------------------------------------------------------------------
    @api.model
    def _otp_message(self, error, seconds=0):
        messages = {
            "invalid_phone": _("Enter a valid mobile number with WhatsApp."),
            "no_phone": _("Your account has no mobile number. Ask your administrator to add one."),
            "cooldown": _("A code was just sent. You can request a new one in %s seconds.", seconds),
            "too_many_sends": _("Too many codes were requested for this number. Try again in an hour."),
            "rate_limited": _("Too many codes were requested. Wait a few minutes and try again."),
            "wrong_code": _("The code is not correct. Check the WhatsApp message and try again."),
            "too_many_attempts": _("Too many wrong codes. Request a new code."),
            "expired": _("This code has expired. Request a new code."),
            "not_sent": _("The code could not be sent. Request a new code."),
            "otp_disabled": _("WhatsApp verification codes are turned off in LetsBot. "
                              "Contact your administrator."),
            "no_template": _("No approved WhatsApp verification template is selected in LetsBot. "
                             "Contact your administrator."),
            "no_channel": _("No WhatsApp number is connected in LetsBot. Contact your administrator."),
            "not_connected": _("This database is not connected to LetsBot. Contact your administrator."),
            # sign-up form (letsbot_connector_signup)
            "form_incomplete": _("The form was not properly filled in."),
            "password_mismatch": _("Passwords do not match; please retype them."),
            "login_taken": _("Another user is already registered using this email address."),
            "recaptcha": _("Suspicious activity detected by Google reCaptcha."),
            "signup_expired": _("Your sign-up session expired. Fill in the form again."),
        }
        return messages.get(error) or _("The WhatsApp code could not be sent right now. "
                                        "Try again in a few minutes or contact your administrator.")

    @api.model
    def _otp_can_fail_open(self, error):
        return bool(error) and error in FAIL_OPEN_ERRORS and self._otp_fail_open()

    # ------------------------------------------------------------------
    # login helpers
    # ------------------------------------------------------------------
    @api.model
    def _otp_login_exempt(self, user):
        """Never ask the superuser or the default administrator (no lock-out on misconfiguration)."""
        admin = self.env.ref("base.user_admin", raise_if_not_found=False)
        return user.id == SUPERUSER_ID or (admin and user.id == admin.id)

    # ------------------------------------------------------------------
    # cleanup
    # ------------------------------------------------------------------
    @api.model
    def _cron_cleanup(self):
        limit = fields.Datetime.now() - timedelta(days=1)
        old = self.sudo().search([("create_date", "<", limit)])
        count = len(old)
        old.unlink()
        return count
