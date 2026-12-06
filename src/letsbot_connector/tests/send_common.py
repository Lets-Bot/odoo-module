# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
import json
from contextlib import contextmanager
from unittest.mock import patch

import requests

from odoo.addons.letsbot_connector.models import letsbot_tools as lt

from .common import SECRET, FakeResponse, LetsbotCase

TEMPLATES = [
    {"slug": "order_ready", "name": "Order ready", "module": "custom", "languages": ["ar", "en"],
     "tokens": ["CUSTOMER_NAME", "ORDER_NUMBER"], "header": "document",
     "body": {"ar": "مرحبا {{CUSTOMER_NAME}} طلبك {{ORDER_NUMBER}}", "en": "Hi {{CUSTOMER_NAME}}, order {{ORDER_NUMBER}}"},
     "category": "UTILITY", "status": "approved", "sendable": True},
    {"slug": "promo", "name": "Promo", "module": "custom", "languages": ["en"], "tokens": [],
     "header": "none", "body": {"en": "Promo"}, "category": "MARKETING", "status": "pending", "sendable": False},
]
ACCOUNT = {"enabled": True, "workspace": "Acme", "inbox_url": "https://acme.letsbot.net/livechat",
           "numbers": [{"id": 3, "label": "Sales", "phone": "+966****0001", "official": True, "default": True}],
           "limits": {"per_minute": 30, "per_day": 1000, "max_document_bytes": 8388608, "max_batch": 50}}


class FakeLetsbotApi:
    """Stands in for requests.post: answers §D actions and records the calls."""

    def __init__(self, account=None, templates=None, send=None, status=None):
        self.account = account or dict(ACCOUNT)
        self.templates = TEMPLATES if templates is None else templates
        self.send = send  # FakeResponse, Exception or callable(body) -> FakeResponse
        self.status = status or {}
        self.calls = []
        self.next_id = 100

    def __call__(self, url, data=None, headers=None, timeout=None, allow_redirects=True, **kw):
        body = json.loads(data)
        self.calls.append({"url": url, "body": body, "raw": data, "headers": headers or {}, "timeout": timeout,
                           "allow_redirects": allow_redirects})
        action = body["action"]
        if action == "account.info":
            return FakeResponse(200, {"ok": True, "data": self.account})
        if action == "templates.list":
            return FakeResponse(200, {"ok": True, "data": {"templates": self.templates}})
        if action == "message.status":
            return FakeResponse(200, {"ok": True, "data": {"messages": [
                {"id": i, "status": self.status.get(i, "delivered"), "reason": None, "updated_at": None}
                for i in body["data"]["ids"]]}})
        if action == "message.send":
            send = self.send
            if callable(send) and not isinstance(send, (FakeResponse, Exception)):
                send = send(body)
            if isinstance(send, Exception):
                raise send
            if send is not None:
                return send
            self.next_id += 1
            return FakeResponse(200, {"ok": True, "data": {"status": "sent", "reason": None, "message_id": self.next_id,
                                                           "log_id": self.next_id + 5000, "phone": "+966****4567"}})
        return FakeResponse(422, {"ok": False, "error": {"code": "unknown_action", "message": "unknown"}})

    def actions(self, name=None):
        return [c for c in self.calls if name is None or c["body"]["action"] == name]


@contextmanager
def fake_letsbot(**kw):
    fake = FakeLetsbotApi(**kw)
    with patch.object(requests, "post", fake):
        yield fake


class LetsbotSendCase(LetsbotCase):

    def setUp(self):
        super().setUp()
        self._connect(models="sale.order")
        self.env["letsbot.api"]._letsbot_cache_clear()
        self.partner = self.env["res.partner"].create({"name": "Reem", "phone": "+966 50 123 4567"})

    def assertSigned(self, call):
        self.assertTrue(lt.verify_signature(SECRET, call["raw"], call["headers"]["X-LetsBot-Signature"]))
