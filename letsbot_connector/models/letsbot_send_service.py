# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
"""Shared logic for "Send WhatsApp (LetsBot)": the wizard, the server action
type and ``mail.thread.letsbot_send_whatsapp`` all go through this service.

Flow: ``_letsbot_queue`` resolves recipient + variables in the caller's
transaction and writes ``letsbot.message.log`` rows in state ``pending``
(no network I/O). ``_letsbot_deliver_logs`` then calls LetsBot
(``message.send``), either right away (wizard, user action) or from the
cron after commit (automation rules, code).
"""
import base64
import json
import logging
import re
import uuid
from datetime import date, datetime, timedelta
from hashlib import sha1

from markupsafe import Markup

from odoo import _, api, fields, models, tools
from odoo.tools.safe_eval import safe_eval, time as safe_time  # raw modules are refused by safe_eval

from .letsbot_api import LetsbotApiError
from .letsbot_message_log import RETRY_MINUTES, SEND_ATTEMPTS

_logger = logging.getLogger(__name__)

MAX_BATCH = 50
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
IDEMPOTENCY_MAX = 120
BINDING_MODELS = (
    "res.partner", "sale.order", "account.move", "stock.picking", "crm.lead", "purchase.order",
    "pos.order", "helpdesk.ticket", "project.task", "calendar.event", "hr.employee",
)
BINDING_PREFIX = "action_letsbot_send_"
PREFERRED_REPORTS = {
    "sale.order": ("sale.action_report_saleorder",),
    "account.move": ("account.account_invoices",),
    "stock.picking": ("stock.action_report_delivery",),
    "purchase.order": ("purchase.action_report_purchase_order",),
    "pos.order": (),
}
DATE_FIELDS = ("date_order", "invoice_date", "scheduled_date", "start", "date_deadline", "date")
NAME_TOKENS = {"CUSTOMER_NAME", "NAME", "CONTACT_NAME", "PARTNER_NAME", "CLIENT_NAME", "FIRST_NAME"}
NUMBER_TOKENS = {"ORDER_NUMBER", "INVOICE_NUMBER", "NUMBER", "REFERENCE", "ORDER_REF", "ORDER_ID",
                 "INVOICE_REF", "DOCUMENT_NUMBER", "TICKET_NUMBER", "REF"}
LINK_TOKENS = {"PORTAL_LINK", "PAYMENT_LINK", "LINK", "ORDER_LINK", "INVOICE_LINK", "URL"}
COMPANY_TOKENS = {"STORE_NAME", "COMPANY_NAME", "SHOP_NAME", "BUSINESS_NAME"}
TOKEN_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def mask_phone(phone):
    phone = (phone or "").strip()
    if len(phone) <= 6:
        return phone
    return phone[:4] + "*" * (len(phone) - 6) + phone[-2:]


class LetsbotSendService(models.AbstractModel):
    _name = "letsbot.send.service"
    _description = "LetsBot WhatsApp Send Service"

    # ------------------------------------------------------------------
    # recipients
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_partner_phone(self, partner):
        for fname in ("mobile", "phone"):
            if fname in partner._fields and partner[fname]:
                return partner[fname]
        return ""

    @api.model
    def _letsbot_recipient(self, record):
        """Return ``{"partner": res.partner, "name": str, "phone": str}`` for one record."""
        Partner = self.env["res.partner"]
        empty = {"partner": Partner, "name": "", "phone": ""}
        if not record:
            return empty
        model = record._name
        if model == "res.partner":
            return {"partner": record, "name": record.name or "", "phone": self._letsbot_partner_phone(record)}
        if model == "hr.employee":
            phone = ""
            for fname in ("mobile_phone", "work_phone"):
                if fname in record._fields and record[fname]:
                    phone = record[fname]
                    break
            return {"partner": Partner, "name": record.name or "", "phone": phone}
        if model == "calendar.event" and "partner_ids" in record._fields:
            attendees = record.partner_ids.filtered(lambda p: not p.user_ids)
            partner = attendees[:1]
            if partner:
                return {"partner": partner, "name": partner.name or "",
                        "phone": self._letsbot_partner_phone(partner)}
            return empty
        partner = Partner
        field = record._fields.get("partner_id")
        if field is not None and field.type == "many2one" and field.comodel_name == "res.partner":
            partner = record.partner_id
        if partner:
            phone = self._letsbot_partner_phone(partner)
            if not phone and model == "crm.lead":
                phone = self._letsbot_lead_phone(record)
            return {"partner": partner, "name": partner.name or "", "phone": phone}
        if model == "crm.lead":
            name = ""
            for fname in ("contact_name", "partner_name", "name"):
                if fname in record._fields and record[fname]:
                    name = record[fname]
                    break
            return {"partner": Partner, "name": name, "phone": self._letsbot_lead_phone(record)}
        return empty

    @api.model
    def _letsbot_lead_phone(self, lead):
        for fname in ("mobile", "phone"):
            if fname in lead._fields and lead[fname]:
                return lead[fname]
        return ""

    @api.model
    def _letsbot_default_language(self, recipient, languages=None):
        lang = (recipient.get("partner").lang if recipient.get("partner") else "") or self.env.user.lang or ""
        code = (lang or "ar").split("_")[0].lower()
        if languages:
            if code in languages:
                return code
            return "ar" if "ar" in languages else languages[0]
        return code or "ar"

    # ------------------------------------------------------------------
    # variables
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_has_portal(self, record):
        return hasattr(record, "get_portal_url") and "access_url" in record._fields

    @api.model
    def _letsbot_default_source(self, model, token):
        """Smart default mapping: token name -> source expression.

        Sources: ``field.path`` | ``=literal`` | ``:recipient_name`` | ``:record_name`` |
        ``:portal_url`` | ``:company_name`` | ``""``
        """
        Model = self.env[model] if model in self.env else None
        fields_ = Model._fields if Model is not None else {}
        token = (token or "").upper()
        if token in NAME_TOKENS:
            return ":recipient_name"
        if token in NUMBER_TOKENS:
            return "name" if "name" in fields_ else ":record_name"
        if token == "AMOUNT_DUE" or token == "AMOUNT_RESIDUAL":
            return "amount_residual" if "amount_residual" in fields_ else ""
        if "TOTAL" in token or token == "AMOUNT":
            return "amount_total" if "amount_total" in fields_ else ""
        if token == "DUE_DATE":
            return "invoice_date_due" if "invoice_date_due" in fields_ else ""
        if token in LINK_TOKENS:
            return ":portal_url" if Model is not None and self._letsbot_has_portal(Model) else ""
        if token in COMPANY_TOKENS:
            return ":company_name"
        if token in ("TRACKING_NUMBER", "TRACKING_REF"):
            return "carrier_tracking_ref" if "carrier_tracking_ref" in fields_ else ""
        if token in ("DATE", "ORDER_DATE", "INVOICE_DATE"):
            for fname in DATE_FIELDS:
                if fname in fields_:
                    return fname
        return ""

    @api.model
    def _letsbot_format(self, record, field, value, lang=None):
        if value is False or value is None:
            return ""
        if isinstance(value, models.BaseModel):
            return ", ".join(value.mapped("display_name"))
        ftype = field.type if field is not None else None
        if ftype == "monetary":
            currency_field = None
            if hasattr(field, "get_currency_field"):
                currency_field = field.get_currency_field(record)
            currency_field = currency_field or getattr(field, "currency_field", None) or "currency_id"
            currency = record[currency_field] if currency_field in record._fields else self.env.company.currency_id
            return tools.format_amount(self.env, value, currency or self.env.company.currency_id, lang_code=lang)
        if ftype == "selection":
            return dict(field._description_selection(self.env)).get(value, value) or ""
        if ftype == "boolean":
            return _("Yes") if value else _("No")
        if isinstance(value, datetime):
            return tools.format_datetime(self.env, value, dt_format="short", lang_code=lang)
        if isinstance(value, date):
            return tools.format_date(self.env, value, lang_code=lang)
        if isinstance(value, float):
            return ("%.2f" % value).rstrip("0").rstrip(".")
        return str(value)

    @api.model
    def _letsbot_field_path(self, record, path, lang=None):
        """Read ``a.b.c`` on record. Returns None when the path is not a field path."""
        current = record[:1]
        field = None
        parts = path.split(".")
        for index, name in enumerate(parts):
            field = current._fields.get(name)
            if field is None:
                return None
            if index < len(parts) - 1:
                if field.type not in ("many2one", "one2many", "many2many"):
                    return None
                current = current[name][:1]
        if not current:
            return ""
        return self._letsbot_format(current, field, current[field.name], lang=lang)

    @api.model
    def _letsbot_portal_url(self, record):
        if not self._letsbot_has_portal(record):
            return ""
        path = record.get_portal_url()
        if path.startswith("http"):
            return path
        return record.get_base_url().rstrip("/") + path

    @api.model
    def _letsbot_eval_source(self, record, source, recipient=None, lang=None):
        source = (source or "").strip()
        if not source:
            return ""
        if source.startswith("="):
            return source[1:]
        if source.startswith(":"):
            key = source[1:]
            if key == "recipient_name":
                recipient = recipient or self._letsbot_recipient(record)
                return recipient.get("name") or ""
            if key == "record_name":
                return record.display_name or ""
            if key == "company_name":
                company = record.company_id if "company_id" in record._fields and record.company_id else None
                return (company or self.env.company).name or ""
            if key == "portal_url":
                try:
                    return self._letsbot_portal_url(record)
                except Exception:  # noqa: BLE001 - a missing link must not block the message
                    _logger.info("LetsBot: no portal URL for %s", record)
                    return ""
            return ""
        value = self._letsbot_field_path(record, source, lang=lang)
        return source if value is None else value  # not a field path: literal text

    @api.model
    def _letsbot_resolve_variables(self, record, sources, recipient=None, lang=None):
        recipient = recipient or self._letsbot_recipient(record)
        return {token: self._letsbot_eval_source(record, src, recipient, lang=lang) for token, src in (sources or {}).items()}

    @api.model
    def _letsbot_render_body(self, body, variables):
        return TOKEN_RE.sub(lambda m: variables.get(m.group(1), m.group(0)) or m.group(0), body or "")

    # ------------------------------------------------------------------
    # PDF
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_reports(self, model):
        return self.env["ir.actions.report"].sudo().search(
            [("model", "=", model), ("report_type", "=", "qweb-pdf")], order="id")

    @api.model
    def _letsbot_default_report(self, model):
        for xmlid in PREFERRED_REPORTS.get(model, ()):
            report = self.env.ref(xmlid, raise_if_not_found=False)
            if report and report._name == "ir.actions.report" and report.model == model:
                return report
        return self._letsbot_reports(model)[:1]

    @api.model
    def _letsbot_render_pdf(self, report, record):
        """Return ``{"filename", "content_base64"}`` or raise ``LetsbotApiError``."""
        try:
            content, _fmt = self.env["ir.actions.report"].sudo()._render_qweb_pdf(report.id, [record.id])
        except Exception as exc:  # noqa: BLE001 - report errors become a send failure
            _logger.info("LetsBot: PDF %s for %s failed: %s", report.report_name, record, exc)
            raise LetsbotApiError("document_error", _("The PDF could not be generated: %s", exc)) from exc
        if not content or not content.startswith(b"%PDF-"):
            raise LetsbotApiError("document_error", _("The PDF could not be generated."))
        if len(content) > MAX_DOCUMENT_BYTES:
            raise LetsbotApiError("document_too_large", _("The PDF is larger than LetsBot accepts."))
        name = ""
        if report.print_report_name:
            try:
                name = safe_eval(report.print_report_name, {"object": record, "time": safe_time})
            except Exception:  # noqa: BLE001
                name = ""
        name = re.sub(r"[\\/:*?\"<>|]+", "_", name or record.display_name or "document").strip() or "document"
        return {"filename": name if name.lower().endswith(".pdf") else name + ".pdf",
                "content_base64": base64.b64encode(content).decode("ascii")}

    # ------------------------------------------------------------------
    # queue + deliver
    # ------------------------------------------------------------------
    @api.model
    def _letsbot_idempotency_key(self, record, slug, run_key):
        key = "%s:%s:%s:%s" % (record._name, record.id, slug, run_key)
        if len(key) > IDEMPOTENCY_MAX:
            key = "%s:%s:%s:%s" % (record._name[:40], record.id, sha1(slug.encode()).hexdigest()[:12], run_key)
        return key[:IDEMPOTENCY_MAX]

    @api.model
    def _letsbot_queue(self, records, slug, language=None, sources=None, values=None, report=None,
                       channel_id=0, origin="manual", run_key=None, languages=None):
        """Write one pending ``letsbot.message.log`` per record (no network I/O).

        :param sources: {TOKEN: source expression}, resolved now against each record
        :param values: {TOKEN: literal value}, applied over ``sources``
        :param run_key: shared by all records of one user action; a retry of the
                        same run reuses it, so LetsBot does not send twice
        """
        Log = self.env["letsbot.message.log"].sudo()
        logs = Log.browse()
        if not slug:
            return logs
        run_key = run_key or str(uuid.uuid4())
        report = report.sudo() if report else self.env["ir.actions.report"]
        user = self.env.user
        vals_list = []
        for record in records:
            recipient = self._letsbot_recipient(record)
            lang = language or self._letsbot_default_language(recipient, languages)
            partner_lang = recipient["partner"].lang if recipient["partner"] else None
            variables = self._letsbot_resolve_variables(record, sources or {}, recipient, lang=partner_lang)
            variables.update({k: "" if v in (None, False) else str(v) for k, v in (values or {}).items()})
            company = record.company_id if "company_id" in record._fields and record.company_id else self.env.company
            vals = {
                "res_model": record._name,
                "res_id": record.id,
                "record_name": (record.display_name or "")[:250],
                "partner_id": recipient["partner"].id or False,
                "recipient_name": recipient["name"],
                "phone": recipient["phone"],
                "template_slug": slug,
                "language": lang,
                "channel_id": channel_id or 0,
                "variables_json": json.dumps(variables, ensure_ascii=False),
                "report_id": report.id or False,
                "origin": origin,
                "idempotency_key": self._letsbot_idempotency_key(record, slug, run_key),
                "user_id": user.id,
                "company_id": company.id,
                "status": "pending",
            }
            if not recipient["phone"]:
                vals.update({"status": "skipped", "reason": "no_phone",
                             "error_message": _("No mobile or phone number on the recipient.")})
            vals_list.append(vals)
        logs = Log.create(vals_list) if vals_list else logs
        for log in logs.filtered(lambda lg: lg.status == "skipped"):
            self._letsbot_post_note(log)
        return logs

    @api.model
    def _letsbot_trigger_send_cron(self):
        cron = self.env.ref("letsbot_connector.ir_cron_letsbot_message_send", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    @api.model
    def _letsbot_send_data(self, log, record):
        variables = json.loads(log.variables_json or "{}")
        data = {
            "template": log.template_slug,
            "language": log.language or None,
            "phone": log.phone,
            "country_code": log.company_id.country_id.code or None,
            "partner": {"id": log.partner_id.id, "name": log.partner_id.name or ""} if log.partner_id else
                       ({"id": None, "name": log.recipient_name} if log.recipient_name else None),
            "variables": variables,
            "channel_id": log.channel_id or None,
            "record": {"model": log.res_model, "id": log.res_id, "name": log.record_name or ""},
            "idempotency_key": log.idempotency_key,
        }
        if log.report_id and record:
            data["document"] = self._letsbot_render_pdf(log.report_id, record)
        return data

    @api.model
    def _letsbot_deliver_logs(self, logs):
        """Send pending logs now. Never raises; returns the logs."""
        fatal = None
        for log in logs.sudo():
            if log.status != "pending":
                continue
            if fatal is not None:
                self._letsbot_apply_error(log, fatal)
                continue
            try:
                with self.env.cr.savepoint():
                    error = self._letsbot_deliver_one(log)
            except Exception as exc:  # noqa: BLE001 - never break a batch / automation
                _logger.exception("LetsBot: unexpected error while sending %s", log.idempotency_key)
                error = LetsbotApiError("send_error", _("Unexpected error: %s", exc))
                self._letsbot_apply_error(log, error)
            if error is not None and error.fatal:
                fatal = error
        return logs

    def _letsbot_deliver_one(self, log):
        """Deliver one log. Returns the LetsbotApiError on failure (already applied), else None."""
        record = self.env[log.res_model].sudo().browse(log.res_id).exists() if log.res_model in self.env else None
        Api = self.env["letsbot.api"].with_company(log.company_id or self.env.company).with_context(
            letsbot_acting_user_id=log.user_id.id or False)
        try:
            data = self._letsbot_send_data(log, record)
            if record:
                self._letsbot_fill_default_tokens(Api, data, record)
            result = Api._letsbot_call("message.send", data)
        except LetsbotApiError as exc:
            self._letsbot_apply_error(log, exc)
            return exc
        status = result.get("status") if result.get("status") in ("sent", "skipped", "failed", "queued") else "failed"
        log.write({
            "status": status,
            "reason": result.get("reason") or False,
            "error_message": False,
            "letsbot_message_id": int(result.get("message_id") or 0),
            "letsbot_log_id": int(result.get("log_id") or 0),
            "attempts": log.attempts + 1,
            "sent_at": fields.Datetime.now(),
            "status_updated_at": fields.Datetime.now(),
        })
        self._letsbot_post_note(log, masked=result.get("phone"))
        return None

    @api.model
    def _letsbot_fill_default_tokens(self, api_model, data, record):
        """Queued messages (server action / code) may not list every template token:
        fill the missing ones with the smart default mapping. Best effort."""
        try:
            templates = api_model._letsbot_templates()
        except LetsbotApiError:
            return
        template = next((t for t in templates if t.get("slug") == data["template"]), None)
        if not template:
            return
        variables = data["variables"]
        missing = [t for t in template.get("tokens") or [] if t not in variables]
        if missing:
            recipient = self._letsbot_recipient(record)
            lang = recipient["partner"].lang if recipient["partner"] else None
            for token in missing:
                source = self._letsbot_default_source(record._name, token)
                variables[token] = self._letsbot_eval_source(record, source, recipient, lang=lang)
        languages = template.get("languages") or []
        if languages and data.get("language") not in languages:
            data["language"] = "ar" if "ar" in languages else languages[0]

    @api.model
    def _letsbot_apply_error(self, log, error):
        attempts = log.attempts + 1
        retry = (error.retryable or error.code == "rate_limited") and attempts < SEND_ATTEMPTS
        vals = {"attempts": attempts, "error_message": str(error.args[0] if error.args else error)[:250],
                "reason": error.code}
        if retry:
            vals["next_attempt_at"] = fields.Datetime.now() + timedelta(minutes=RETRY_MINUTES[attempts - 1])
            log.write(vals)
            self._letsbot_trigger_send_cron()
            return
        vals["status"] = "failed"
        log.write(vals)
        self._letsbot_post_note(log)

    @api.model
    def _letsbot_post_note(self, log, masked=None):
        if log.res_model not in self.env or not log.res_id:
            return
        record = self.env[log.res_model].sudo().browse(log.res_id).exists()
        if not record or not hasattr(record, "message_post"):
            return
        phone = masked or mask_phone(log.phone)
        if log.status in ("sent", "queued", "delivered", "read"):
            body = Markup("<p>%s</p>") % _("WhatsApp sent via LetsBot: %(template)s → %(phone)s",
                                           template=log.template_slug, phone=phone)
        elif log.status == "skipped":
            body = Markup("<p>%s</p>") % _("WhatsApp not sent (skipped) via LetsBot: %(template)s → %(phone)s "
                                           "(%(reason)s)", template=log.template_slug, phone=phone or "-",
                                           reason=log.error_message or log.reason or "-")
        else:
            body = Markup("<p>%s</p>") % _("WhatsApp failed via LetsBot: %(template)s → %(phone)s (%(reason)s)",
                                           template=log.template_slug, phone=phone or "-",
                                           reason=log.error_message or log.reason or "-")
        author = log.user_id.partner_id if log.user_id and not log.user_id._is_public() else None
        kwargs = {"body": body, "message_type": "comment", "subtype_xmlid": "mail.mt_note"}
        if author:
            kwargs["author_id"] = author.id
        try:
            with self.env.cr.savepoint():
                record.with_context(mail_notrack=True, letsbot_no_webhook=True).message_post(**kwargs)
        except Exception:  # noqa: BLE001 - the chatter note is informative only
            _logger.exception("LetsBot: could not post the chatter note on %s", record)

    # ------------------------------------------------------------------
    # "Send WhatsApp (LetsBot)" action bindings
    # ------------------------------------------------------------------
    def _register_hook(self):
        """Apps installed after this module (e.g. -i sale,letsbot_connector installs us
        first) reload the registry: add their "Send WhatsApp (LetsBot)" action then."""
        super()._register_hook()
        try:
            module = self.env["ir.module.module"].sudo().search(
                [("name", "=", "letsbot_connector"), ("state", "=", "installed")], limit=1)
            if module:
                with self.env.cr.savepoint():
                    self.sudo()._letsbot_sync_send_bindings()
        except Exception:  # noqa: BLE001 - never block the registry load
            _logger.warning("LetsBot: could not refresh the Send WhatsApp bindings", exc_info=True)

    @api.model
    def _letsbot_sync_send_bindings(self):
        """Create/remove the contextual action on every supported model that is installed.

        Run at install (post_init_hook), on settings save, from the Refresh button
        and by the status cron, so apps installed later get the action too.
        """
        IMD = self.env["ir.model.data"].sudo()
        Act = self.env["ir.actions.act_window"].sudo()
        IrModel = self.env["ir.model"].sudo()
        group = self.env.ref("base.group_user")
        groups_field = "group_ids" if "group_ids" in Act._fields else "groups_id"
        changed = 0
        for model in BINDING_MODELS:
            name = BINDING_PREFIX + model.replace(".", "_")
            data = IMD.search([("module", "=", "letsbot_connector"), ("name", "=", name)], limit=1)
            action = Act.browse(data.res_id).exists() if data else Act
            ir_model = IrModel.search([("model", "=", model)], limit=1) if model in self.env else IrModel
            if not ir_model:
                if action:
                    action.unlink()
                    changed += 1
                if data.exists():
                    data.unlink()
                continue
            vals = {
                "name": _("Send WhatsApp (LetsBot)"),
                "res_model": "letsbot.send.wizard",
                "view_mode": "form",
                "target": "new",
                "binding_model_id": ir_model.id,
                "binding_view_types": "list,form",
                groups_field: [(6, 0, group.ids)],
            }
            if action:
                if action.binding_model_id != ir_model or action.res_model != "letsbot.send.wizard":
                    action.write(vals)
                    changed += 1
                continue
            action = Act.create(vals)
            changed += 1
            if data:
                data.write({"res_id": action.id, "model": "ir.actions.act_window"})
            else:
                IMD.create({"module": "letsbot_connector", "name": name, "model": "ir.actions.act_window",
                            "res_id": action.id, "noupdate": True})
        return changed
