# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Second login step: a WhatsApp code delivered through LetsBot.

Mirrors auth_totp's ``/web/login/totp`` (same partial-session handling with
``session.pre_uid`` and ``session.finalize``) and works on 16.0 → 19.0.
"""
import logging

from odoo import fields, http
from odoo.http import request
from odoo.addons.web.controllers import home as web_home

from ..models import letsbot_tools as lt
from ..models.res_users import OTP_MFA_TYPE

_logger = logging.getLogger(__name__)

SESSION_KEY = "letsbot_otp_login_id"


class LetsbotOtpHome(web_home.Home):

    @http.route(
        "/web/login/letsbot-otp",
        type="http", auth="public", methods=["GET", "POST"], sitemap=False,
        website=True, multilang=False,  # website breaks the login layout (same as auth_totp)
    )
    def web_letsbot_otp(self, redirect=None, **kwargs):
        if request.session.uid:
            return request.redirect(self._login_redirect(request.session.uid, redirect=redirect))
        if not request.session.get("pre_uid"):
            return request.redirect("/web/login")

        user = request.env["res.users"].sudo().browse(request.session.get("pre_uid"))
        if not user.exists():
            return request.redirect("/web/login")
        if user._mfa_type() != OTP_MFA_TYPE:
            # another 2FA method applies (or the feature was just turned off):
            # never finalize from here, hand over to the right step
            url = user._mfa_url()
            return request.redirect(url if url and url != request.httprequest.path else "/web/login")

        Otp = request.env["letsbot.otp"].sudo().with_context(lang=user.lang or request.env.lang)
        current = Otp.browse(request.session.get(SESSION_KEY) or 0).exists()
        if current and (current.user_id != user or current.purpose != "login"):
            current = Otp.browse()
        error = info = None
        method = request.httprequest.method

        if method == "POST" and kwargs.get("otp_code") and not kwargs.get("resend"):
            if not current:
                error = Otp._otp_message("expired")
            else:
                failure = current._otp_verify(kwargs.get("otp_code"))
                if not failure:
                    request.session.pop(SESSION_KEY, None)
                    return self._letsbot_otp_finalize(redirect)
                error = Otp._otp_message(failure)
                if failure in ("too_many_attempts", "expired"):
                    request.session.pop(SESSION_KEY, None)
                    current = Otp.browse()
        elif (method == "POST" and kwargs.get("resend")) or (method == "GET" and not self._letsbot_otp_live(current)):
            phone = Otp._otp_user_phone(user)
            record, failure = Otp._otp_issue("login", phone, user=user, lang=user.lang)
            if failure == "cooldown":
                error = Otp._otp_message(failure, record._otp_seconds_to_resend())
                current = current or record
            elif failure:
                if Otp._otp_can_fail_open(failure):
                    _logger.warning("LetsBot login code not delivered (%s); fail-open lets user #%s in "
                                    "with the password only", failure, user.id)
                    request.session.pop(SESSION_KEY, None)
                    return self._letsbot_otp_finalize(redirect)
                error = Otp._otp_message(failure)
            else:
                request.session[SESSION_KEY] = record.id
                current = record
                info = "sent"

        # Crapy workaround for unupdatable Odoo Mobile App iOS (same as auth_totp)
        request.session.touch()
        response = request.render("letsbot_connector.letsbot_otp_login_form", {
            "user": user,
            "error": error,
            "info": info,
            "redirect": redirect,
            "phone_hint": lt.mask_phone(current.phone if current else Otp._otp_user_phone(user)),
            "can_verify": bool(self._letsbot_otp_live(current)),
            "code_length": Otp._otp_length(),
        })
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        return response

    @staticmethod
    def _letsbot_otp_live(record):
        return bool(record) and record.state == "sent" and record.expires_at > fields.Datetime.now()

    def _letsbot_otp_finalize(self, redirect):
        request.session.finalize(request.env)
        request.update_env(user=request.session.uid)
        request.update_context(**request.session.context)
        response = request.redirect(self._login_redirect(request.session.uid, redirect=redirect))
        request.session.touch()
        return response
