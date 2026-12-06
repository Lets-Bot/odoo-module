# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Sign-up phone verification (WhatsApp code delivered by LetsBot).

Two steps on /web/signup, only when the master + sign-up switches are on and
the visitor signs up without an invitation token:

1. The form (with a new phone field) is validated without creating anything;
   the pending values are kept in the session and a code is sent.
2. The visitor types the code; once verified the pending values are put back
   in the request and auth_signup's normal flow creates the account (the
   verified phone is written on the new contact).
"""
import logging
import time

from odoo import fields, http
from odoo.exceptions import UserError
from odoo.http import request
from odoo.addons.auth_signup.controllers.main import AuthSignupHome

from odoo.addons.letsbot_connector.models import letsbot_tools as lt
from odoo.addons.letsbot_connector.models.res_users import SIGNUP_VERIFIED_KEY

_logger = logging.getLogger(__name__)

PENDING_KEY = "letsbot_signup_pending"
KEPT_FIELDS = ("login", "name", "password", "confirm_password", "redirect", "lang",
               "country_id", "city", "email", "scope", "mode", "redirect_hostname")


class LetsbotSignupHome(AuthSignupHome):

    def get_auth_signup_qcontext(self):
        qcontext = super().get_auth_signup_qcontext()
        enabled = request.env["letsbot.otp"].sudo()._otp_enabled("signup")
        qcontext["letsbot_signup_otp"] = bool(enabled and not qcontext.get("token"))
        if qcontext["letsbot_signup_otp"]:
            qcontext.setdefault("phone", request.params.get("phone") or "")
        return qcontext

    @http.route()
    def web_auth_signup(self, *args, **kw):
        Otp = request.env["letsbot.otp"].sudo()
        if request.httprequest.method != "POST" or not Otp._otp_enabled("signup"):
            if request.httprequest.method == "GET":
                request.session.pop(PENDING_KEY, None)
            return super().web_auth_signup(*args, **kw)
        qcontext = self.get_auth_signup_qcontext()
        if qcontext.get("token") or "error" in qcontext or not qcontext.get("signup_enabled"):
            return super().web_auth_signup(*args, **kw)
        if "letsbot_otp_code" in kw or "letsbot_otp_resend" in kw:
            return self._letsbot_signup_step2(args, kw)
        return self._letsbot_signup_step1(qcontext, args, kw)

    # ------------------------------------------------------------------
    def _letsbot_signup_form(self, qcontext, error):
        qcontext = dict(qcontext, error=error)
        response = request.render("auth_signup.signup", qcontext)
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        return response

    def _letsbot_code_page(self, pending, error=None, info=None, can_verify=True):
        Otp = request.env["letsbot.otp"].sudo()
        response = request.render("letsbot_connector_signup.letsbot_signup_otp_form", {
            "error": error,
            "info": info,
            "phone_hint": lt.mask_phone(pending.get("phone")),
            "can_verify": can_verify,
            "code_length": Otp._otp_length(),
            "redirect": (pending.get("values") or {}).get("redirect"),
        })
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        return response

    def _letsbot_signup_step1(self, qcontext, args, kw):
        Otp = request.env["letsbot.otp"].sudo()
        login = (qcontext.get("login") or "").strip()
        if not login or not qcontext.get("name") or not qcontext.get("password"):
            return self._letsbot_signup_form(qcontext, Otp._otp_message("form_incomplete"))
        if qcontext.get("password") != qcontext.get("confirm_password"):
            return self._letsbot_signup_form(qcontext, Otp._otp_message("password_mismatch"))
        Users = request.env["res.users"].sudo().with_context(active_test=False)
        if Users.search_count([("login", "=", login)]):
            return self._letsbot_signup_form(qcontext, Otp._otp_message("login_taken"))
        phone = Otp._otp_normalize(kw.get("phone") or "", request.env.company)
        if not phone:
            return self._letsbot_signup_form(qcontext, Otp._otp_message("invalid_phone"))
        if not self._letsbot_recaptcha_ok():
            return self._letsbot_signup_form(qcontext, Otp._otp_message("recaptcha"))

        lang = request.env.lang
        record, failure = Otp._otp_issue("signup", phone, lang=lang)
        if failure and failure != "cooldown":
            if Otp._otp_can_fail_open(failure):
                _logger.warning("LetsBot sign-up code not delivered (%s); fail-open continues without "
                                "phone verification", failure)
                return super().web_auth_signup(*args, **kw)
            return self._letsbot_signup_form(qcontext, Otp._otp_message(failure))
        values = {key: qcontext.get(key) for key in KEPT_FIELDS if qcontext.get(key)}
        values["login"] = login
        pending = {"values": values, "phone": phone, "otp_id": record.id, "until": time.time() + 30 * 60}
        request.session[PENDING_KEY] = pending
        if failure == "cooldown":
            return self._letsbot_code_page(pending, error=Otp._otp_message(failure, record._otp_seconds_to_resend()))
        return self._letsbot_code_page(pending, info="sent")

    @staticmethod
    def _letsbot_recaptcha_ok():
        """16-18 return True/False; 19 returns None and raises UserError on a failed check."""
        try:
            return request.env["ir.http"]._verify_request_recaptcha_token("signup") is not False
        except UserError:
            return False

    def _letsbot_signup_step2(self, args, kw):
        Otp = request.env["letsbot.otp"].sudo()
        pending = request.session.get(PENDING_KEY)
        if not isinstance(pending, dict) or float(pending.get("until") or 0) < time.time():
            request.session.pop(PENDING_KEY, None)
            qcontext = self.get_auth_signup_qcontext()
            return self._letsbot_signup_form(qcontext, Otp._otp_message("signup_expired"))
        record = Otp.browse(pending.get("otp_id") or 0).exists()
        if kw.get("letsbot_otp_resend"):
            new, failure = Otp._otp_issue("signup", pending["phone"], lang=request.env.lang)
            if failure == "cooldown":
                return self._letsbot_code_page(pending, error=Otp._otp_message(failure, new._otp_seconds_to_resend()),
                                               can_verify=self._live(record))
            if failure:
                return self._letsbot_code_page(pending, error=Otp._otp_message(failure), can_verify=False)
            pending["otp_id"] = new.id
            request.session[PENDING_KEY] = pending
            return self._letsbot_code_page(pending, info="sent")
        if not record or record.purpose != "signup" or record.phone != pending.get("phone"):
            return self._letsbot_code_page(pending, error=Otp._otp_message("expired"), can_verify=False)
        failure = record._otp_verify(kw.get("letsbot_otp_code"))
        if failure:
            return self._letsbot_code_page(pending, error=Otp._otp_message(failure),
                                           can_verify=failure == "wrong_code")
        # verified: continue the normal sign-up with the pending values
        request.session.pop(PENDING_KEY, None)
        values = dict(pending.get("values") or {})
        request.params.update(values)
        request.params.pop("letsbot_otp_code", None)
        request.session[SIGNUP_VERIFIED_KEY] = {"login": values.get("login"), "until": time.time() + 300}
        request.session["letsbot_signup_phone"] = pending["phone"]
        try:
            return super().web_auth_signup(*args, **values)
        finally:
            request.session.pop(SIGNUP_VERIFIED_KEY, None)
            request.session.pop("letsbot_signup_phone", None)

    @staticmethod
    def _live(record):
        return bool(record) and record.state == "sent" and record.expires_at > fields.Datetime.now()

    def do_signup(self, qcontext):
        super().do_signup(qcontext)
        phone = request.session.get("letsbot_signup_phone")
        login = qcontext.get("login")
        if phone and login and not qcontext.get("token"):
            user = request.env["res.users"].sudo().search([("login", "=", login)], limit=1)
            if user:
                partner = user.partner_id
                fname = "mobile" if "mobile" in partner._fields else "phone"
                partner.write({fname: phone})
