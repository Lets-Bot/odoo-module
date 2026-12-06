# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Client for the LetsBot module API (LETSBOT-CONTRACT.md §D).

Every call is a signed ``POST <webhook_url>/api`` that reuses the credentials
minted at pairing (no new secret). Use it only from user actions, server
actions or crons, never inside ``create``/``write`` overrides::

    data = self.env["letsbot.api"]._letsbot_call("templates.list", {})
"""
import json
import logging
import time
import uuid

import requests

from odoo import _, api, models, release
from odoo.exceptions import UserError

from . import letsbot_tools as lt

_logger = logging.getLogger(__name__)
P = lt.PARAM_PREFIX

API_TIMEOUT = 30  # seconds (contract §D)
MAX_BODY_BYTES = 12 * 1024 * 1024
CACHE_TTL = 60  # seconds
CACHED_ACTIONS = ("templates.list", "account.info")
# Errors that concern the whole connection, not one message: stop a batch.
FATAL_CODES = frozenset({"not_connected", "gone", "send_disabled", "unavailable", "bad_signature",
                         "rate_limited", "too_large_body"})
RETRYABLE_CODES = frozenset({"timeout", "network", "server_error"})

# (dbname, company_id, action) -> (expires_at, data); process-local, short TTL
_CACHE = {}


class LetsbotApiError(UserError):
    """A failed LetsBot module API call (shown to the user like a UserError)."""

    def __init__(self, code, message, http_status=0):
        super().__init__(message)
        self.code = code
        self.http_status = http_status

    @property
    def retryable(self):
        return self.code in RETRYABLE_CODES

    @property
    def fatal(self):
        return self.code in FATAL_CODES


class LetsbotApi(models.AbstractModel):
    _name = "letsbot.api"
    _description = "LetsBot Module API Client"

    # ------------------------------------------------------------------
    # errors
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_error_message(self, code, server_message=None, http_status=0):
        messages = {
            "not_connected": _("LetsBot is not connected. Connect it in Settings → LetsBot WhatsApp."),
            "send_disabled": _("Sending from Odoo is turned off. Turn it on in LetsBot → Odoo → Settings → "
                               "Send from Odoo."),
            "rate_limited": _("Too many WhatsApp messages were sent from Odoo in a short time. "
                              "Wait a minute and try again."),
            "gone": _("Odoo is no longer connected to LetsBot. Reconnect in Settings → LetsBot WhatsApp."),
            "unavailable": _("Your LetsBot workspace is not available right now (paused or not entitled)."),
            "bad_signature": _("LetsBot rejected the request signature. Reconnect in Settings → LetsBot WhatsApp."),
            "timeout": _("LetsBot did not answer in time. Try again."),
            "network": _("Could not reach LetsBot. Check the server's internet access and try again."),
            "too_large": _("The message is too large for LetsBot (the PDF may be too big)."),
            "too_large_body": _("The message is too large for LetsBot (the PDF may be too big)."),
            "template_not_found": _("This WhatsApp template no longer exists in LetsBot."),
            "invalid_phone": _("The phone number is not valid for WhatsApp."),
            "document_too_large": _("The PDF is larger than LetsBot accepts."),
            "invalid_response": _("LetsBot returned an invalid answer."),
        }
        if code in messages:
            return messages[code]
        if server_message:
            return _("LetsBot: %s", server_message)
        return _("LetsBot returned an error (HTTP %s).", http_status or "?")

    @api.model
    def _letsbot_raise(self, code, server_message=None, http_status=0):
        raise LetsbotApiError(code, self._letsbot_error_message(code, server_message, http_status), http_status)

    # ------------------------------------------------------------------
    # request
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_module_version(self):
        return self.env["letsbot.webhook.event"]._letsbot_module_version()

    @api.model
    def _letsbot_payload(self, action, data):
        user = self.env.user
        acting_id = self.env.context.get("letsbot_acting_user_id")
        if acting_id:
            user = self.env["res.users"].sudo().browse(acting_id).exists() or user
        company = self.env.company
        return {
            "protocol": lt.PROTOCOL_VERSION,
            "action": action,
            "request_id": str(uuid.uuid4()),
            "odoo_user": {"id": user.id, "name": user.name or "", "login": user.login or ""},
            "company": {"id": company.id, "name": company.name or "",
                        "country_code": company.country_id.code or None},
            "data": data or {},
        }

    @api.model
    def _letsbot_call(self, action, data=None, timeout=API_TIMEOUT):
        """Call a LetsBot module API action and return its ``data`` dict.

        :raises LetsbotApiError: (a ``UserError``) with ``code``/``http_status``
        """
        Params = self.env["ir.config_parameter"].sudo()
        url = Params.get_param(P + "webhook_url")
        secret = Params.get_param(P + "webhook_secret")
        if Params.get_param(P + "status") != "connected" or not url or not secret:
            self._letsbot_raise("not_connected")
        body = lt.dumps(self._letsbot_payload(action, data))
        if len(body) > MAX_BODY_BYTES:
            self._letsbot_raise("too_large_body")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "LetsBot-Odoo-Connector/%s (Odoo %s)" % (self._letsbot_module_version(), release.version),
            "X-LetsBot-Signature": lt.signature_header(secret, body),
            "X-LetsBot-Action": action,
            "X-Odoo-Database": self.env.cr.dbname,
        }
        endpoint = url.rstrip("/") + "/api"
        try:
            response = requests.post(endpoint, data=body, headers=headers, timeout=timeout, allow_redirects=False)
        except requests.Timeout:
            self._letsbot_raise("timeout")
        except requests.RequestException as exc:
            _logger.info("LetsBot API %s: network error %s", action, exc)
            self._letsbot_raise("network")
        status = response.status_code
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if status >= 500:
                self._letsbot_raise("server_error", None, status)
            self._letsbot_raise("invalid_response" if 200 <= status < 300 else "http_%s" % status, None, status)
        if 200 <= status < 300 and payload.get("ok"):
            result = payload.get("data")
            return result if isinstance(result, dict) else {}
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        code = error.get("code") or ("server_error" if status >= 500 else "http_%s" % status)
        if status >= 500 and code not in RETRYABLE_CODES:
            code = "server_error"
        _logger.info("LetsBot API %s failed: HTTP %s %s", action, status, code)
        self._letsbot_raise(code, error.get("message"), status)

    # ------------------------------------------------------------------
    # cached read actions (templates.list / account.info)
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_cache_key(self, action):
        return (self.env.cr.dbname, self.env.company.id, action)

    @api.model
    def _letsbot_call_cached(self, action, data=None, timeout=API_TIMEOUT, ttl=CACHE_TTL):
        if action not in CACHED_ACTIONS:
            return self._letsbot_call(action, data, timeout=timeout)
        key = self._letsbot_cache_key(action)
        hit = _CACHE.get(key)
        now = time.monotonic()
        if hit and hit[0] > now:
            return json.loads(hit[1])
        result = self._letsbot_call(action, data, timeout=timeout)
        _CACHE[key] = (now + ttl, json.dumps(result))
        return result

    @api.model
    def _letsbot_cache_clear(self):
        db = self.env.cr.dbname
        for key in [k for k in _CACHE if k[0] == db]:
            _CACHE.pop(key, None)

    @api.model
    def _letsbot_templates(self):
        return self._letsbot_call_cached("templates.list").get("templates") or []

    @api.model
    def _letsbot_account_info(self, timeout=API_TIMEOUT):
        return self._letsbot_call_cached("account.info", timeout=timeout)
