# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
import time

from odoo import models
from odoo.http import request

OTP_MFA_TYPE = "letsbot_otp"
OTP_URL = "/web/login/letsbot-otp"
# Set by the sign-up bridge once the new account's phone was verified, so the
# login that auth_signup runs right after the sign-up does not ask a 2nd code.
SIGNUP_VERIFIED_KEY = "letsbot_otp_signup_verified"


def _signup_just_verified(login):
    try:
        session = request.session if request else None
    except RuntimeError:  # no request bound
        session = None
    marker = session.get(SIGNUP_VERIFIED_KEY) if session is not None else None
    return bool(isinstance(marker, dict) and login and marker.get("login") == login
                and float(marker.get("until") or 0) > time.time())


class ResUsers(models.Model):
    _inherit = "res.users"

    def _letsbot_otp_required(self):
        """True when this user's interactive login needs a WhatsApp code.

        Off unless the master + login switches are on. Never for the
        superuser/default admin, never when another 2FA method (TOTP) is on.
        """
        self.ensure_one()
        Otp = self.env["letsbot.otp"].sudo()
        if not Otp._otp_enabled("login"):
            return False
        user = self.sudo()
        if Otp._otp_login_exempt(user):
            return False
        if "totp_enabled" in user._fields and user.totp_enabled:
            return False
        if _signup_just_verified(user.login):
            return False
        return bool(Otp._otp_user_phone(user))

    def _mfa_type(self):
        result = super()._mfa_type()
        if result is not None:
            return result  # TOTP (or any other installed 2FA) keeps precedence
        if len(self) == 1 and self._letsbot_otp_required():
            return OTP_MFA_TYPE
        return None

    def _mfa_url(self):
        result = super()._mfa_url()
        if result is not None:
            return result
        if self._mfa_type() == OTP_MFA_TYPE:
            return OTP_URL
        return None
