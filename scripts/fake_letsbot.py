#!/usr/bin/env python3
"""Minimal *fake LetsBot* implementing LETSBOT-CONTRACT.md (stdlib only).

Dev and E2E tool, not production code. It shows the Laravel side what to do:

  POST /odoo/connect            pairing handoff -> {"redirect_url": ".../odoo/connect?code=..."}
  GET  /odoo/connect?code=...   "browser landing": verify key via JSON-RPC, confirm pairing in Odoo
  POST /odoo-webhook/<token>    verify X-LetsBot-Signature, log the event (410 for unknown tokens)
  POST /odoo-webhook/<token>/api  §D module API: account.info, templates.list, message.send, message.status
  GET  /_log                    JSON log of everything (for assertions)

Env: PORT (8765), PUBLIC_URL (http://lbhook:8765), ODOO_URL_OVERRIDE (rewrite base_url, e.g. http://lbodoo:8069)
"""
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("PORT", "8765"))
PUBLIC = os.environ.get("PUBLIC_URL", "http://lbhook:%d" % PORT)
ODOO_OVERRIDE = os.environ.get("ODOO_URL_OVERRIDE")
SEND_ENABLED = os.environ.get("FAKE_SEND_ENABLED", "1") == "1"
PENDING, CONNECTIONS, LOG = {}, {}, []
SENT = {}  # idempotency_key -> result (24 h dedupe in the real thing)
TEMPLATES = [
    {"slug": "order_ready", "name": "Order ready", "module": "custom", "languages": ["ar", "en"],
     "tokens": ["CUSTOMER_NAME", "ORDER_NUMBER"], "header": "document",
     "body": {"ar": "مرحبا {{CUSTOMER_NAME}}، طلبك {{ORDER_NUMBER}} جاهز.",
              "en": "Hi {{CUSTOMER_NAME}}, your order {{ORDER_NUMBER}} is ready."},
     "category": "UTILITY", "status": "approved", "sendable": True},
    {"slug": "draft_promo", "name": "Promo (draft)", "module": "custom", "languages": ["en"], "tokens": [],
     "header": "none", "body": {"en": "Promo"}, "category": "MARKETING", "status": "draft", "sendable": False},
]


def module_api(action, data):
    """Return (http_status, response dict) for one §D action (deterministic)."""
    if action == "account.info":
        return 200, {"ok": True, "data": {
            "enabled": SEND_ENABLED, "workspace": "Fake LetsBot", "inbox_url": PUBLIC + "/inbox",
            "numbers": [{"id": 3, "label": "Sales", "phone": "+966****0001", "official": True, "default": True}],
            "limits": {"per_minute": 30, "per_day": 1000, "max_document_bytes": 8388608, "max_batch": 50}}}
    if action == "templates.list":
        return 200, {"ok": True, "data": {"templates": TEMPLATES}}
    if action == "message.send":
        if not SEND_ENABLED:
            return 403, {"ok": False, "error": {"code": "send_disabled", "message": "Send from Odoo is off"}}
        key = data.get("idempotency_key")
        if not key or len(key) > 120 or not data.get("template") or not data.get("phone"):
            return 422, {"ok": False, "error": {"code": "invalid_request", "message": "missing fields"}}
        if key in SENT:
            return 200, {"ok": True, "data": SENT[key]}
        template = next((t for t in TEMPLATES if t["slug"] == data["template"]), None)
        if not template:
            return 422, {"ok": False, "error": {"code": "template_not_found", "message": "unknown template"}}
        doc = data.get("document") or {}
        if doc.get("content_base64"):
            import base64
            raw = base64.b64decode(doc["content_base64"])
            if not raw.startswith(b"%PDF-"):
                return 422, {"ok": False, "error": {"code": "document_invalid", "message": "not a PDF"}}
        digits = "".join(c for c in data["phone"] if c.isdigit())
        status = "sent" if template["sendable"] else "skipped"
        result = {"status": status, "reason": None if status == "sent" else "template_not_ready",
                  "message_id": 1000 + len(SENT) if status == "sent" else None, "log_id": 5000 + len(SENT),
                  "phone": "+" + digits[:3] + "****" + digits[-4:]}
        SENT[key] = result
        return 200, {"ok": True, "data": result}
    if action == "message.status":
        return 200, {"ok": True, "data": {"messages": [
            {"id": i, "status": "delivered", "reason": None, "updated_at": "2026-12-06T12:00:00Z"}
            for i in (data.get("ids") or [])[:100]]}}
    return 422, {"ok": False, "error": {"code": "unknown_action", "message": action}}


def verify(secret, body, header, tolerance=300):
    parts = {}
    for item in (header or "").split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        ts = int(parts["t"][0])
    except (KeyError, ValueError):
        return False
    if abs(time.time() - ts) > tolerance:
        return False
    expected = hmac.new(secret.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, c) for c in parts.get("v1", []))


def jsonrpc(base, service, method, *args):
    req = urllib.request.Request(base + "/jsonrpc", data=json.dumps({
        "jsonrpc": "2.0", "method": "call", "id": 1,
        "params": {"service": service, "method": method, "args": list(args)}}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = urlsplit(self.path).path
        if path == "/odoo/connect":
            data = json.loads(raw)
            ok = data.get("protocol") == 1 and data.get("type") == "odoo.pairing" and len(data.get("key", "")) == 40
            if not ok:
                return self._send(422, {"error": "invalid handoff"})
            code = "pc_" + secrets.token_urlsafe(16)
            PENDING[code] = data  # NOTE: must NOT call Odoo here (key not committed yet)
            LOG.append({"kind": "handoff", "db": data["db"], "version": data["version"], "login": data["login"],
                        "key_expires_at": data["key_expires_at"], "company": data["company"]["name"]})
            return self._send(201, {"redirect_url": PUBLIC + "/odoo/connect?code=" + code})
        if path.startswith("/odoo-webhook/") and path.endswith("/api"):
            token = path[len("/odoo-webhook/"):-len("/api")]
            conn = CONNECTIONS.get(token)
            if not conn:
                return self._send(410, {"ok": False, "error": {"code": "gone", "message": "unknown token"}})
            if not verify(conn["secret"], raw, self.headers.get("X-LetsBot-Signature")):
                LOG.append({"kind": "api", "valid_signature": False})
                return self._send(401, {"ok": False, "error": {"code": "bad_signature", "message": "bad signature"}})
            body = json.loads(raw)
            data = body.get("data") or {}
            code, answer = module_api(body.get("action"), data)
            summary = {k: v for k, v in data.items() if k != "document"}
            if data.get("document"):
                summary["document"] = {"filename": data["document"].get("filename"),
                                       "bytes_base64": len(data["document"].get("content_base64") or "")}
            LOG.append({"kind": "api", "valid_signature": True, "action": body.get("action"),
                        "header_action": self.headers.get("X-LetsBot-Action"), "protocol": body.get("protocol"),
                        "odoo_user": body.get("odoo_user"), "company": body.get("company"), "data": summary,
                        "http": code, "answer": answer})
            return self._send(code, answer)
        if path.startswith("/odoo-webhook/"):
            token = path.rsplit("/", 1)[-1]
            conn = CONNECTIONS.get(token)
            if not conn:
                return self._send(410, {"error": "gone"})
            valid = verify(conn["secret"], raw, self.headers.get("X-LetsBot-Signature"))
            LOG.append({"kind": "webhook", "valid_signature": valid, "headers": {
                k: self.headers.get(k) for k in ("X-LetsBot-Event", "X-LetsBot-Delivery", "X-Odoo-Database")},
                "body": json.loads(raw)})
            return self._send(200 if valid else 401, {"ok": valid})
        self._send(404, {})

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/_log":
            return self._send(200, LOG)
        if url.path == "/odoo/connect":
            code = parse_qs(url.query).get("code", [""])[0]
            data = PENDING.pop(code, None)
            if not data:
                return self._send(404, {"error": "unknown code"})
            base = ODOO_OVERRIDE or data["base_url"]
            uid = jsonrpc(base, "common", "authenticate", data["db"], data["login"], data["key"], {}).get("result")
            token, secret = secrets.token_urlsafe(30), secrets.token_hex(32)
            CONNECTIONS[token] = {"secret": secret, "db": data["db"]}
            confirm = jsonrpc(base, "object", "execute_kw", data["db"], uid, data["key"], "letsbot.pairing",
                              "letsbot_confirm_pairing", [data["state"], PUBLIC + "/odoo-webhook/" + token, secret],
                              {"account_label": "Fake LetsBot", "conversation_url": PUBLIC + "/inbox?phone={phone}"})
            ping = jsonrpc(base, "object", "execute_kw", data["db"], uid, data["key"], "letsbot.pairing",
                           "letsbot_ping", [], {})
            LOG.append({"kind": "confirm", "uid": uid, "confirm": confirm, "ping": ping})
            return self._send(200, {"authenticated_uid": uid, "confirm": confirm, "return_url": data["return_url"]})
        self._send(404, {})

    def log_message(self, fmt, *args):
        print("fake-letsbot:", fmt % args, flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
