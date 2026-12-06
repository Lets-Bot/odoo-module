# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
import json
import uuid

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError

from ..models.letsbot_api import LetsbotApiError
from ..models.letsbot_send_service import MAX_BATCH

LANG_NAMES = {"ar": "Arabic", "en": "English", "fr": "French", "es": "Spanish", "pt": "Portuguese",
              "de": "German", "tr": "Turkish", "ur": "Urdu", "hi": "Hindi", "id": "Indonesian"}


class LetsbotSendWizardTemplate(models.TransientModel):
    """One LetsBot template (from templates.list) offered by one wizard run."""

    _name = "letsbot.send.wizard.template"
    _description = "LetsBot WhatsApp Template (wizard)"
    _order = "sendable desc, name, id"

    run_key = fields.Char(index=True)
    slug = fields.Char(required=True)
    name = fields.Char(required=True)
    module = fields.Char()
    languages = fields.Char(help="Comma-separated language codes")
    tokens = fields.Char(help="Comma-separated variable tokens")
    header = fields.Char()
    body_json = fields.Text()
    status = fields.Char()
    sendable = fields.Boolean()


class LetsbotSendWizardChoice(models.TransientModel):
    """Language / LetsBot number options for one wizard run."""

    _name = "letsbot.send.wizard.choice"
    _description = "LetsBot Send Option (wizard)"
    _order = "sequence, id"

    run_key = fields.Char(index=True)
    kind = fields.Selection([("language", "Language"), ("channel", "Number")], required=True)
    template_id = fields.Many2one("letsbot.send.wizard.template", ondelete="cascade")
    code = fields.Char(required=True)
    name = fields.Char(required=True)
    sequence = fields.Integer(default=10)


class LetsbotSendWizardVariable(models.TransientModel):
    _name = "letsbot.send.wizard.variable"
    _description = "LetsBot Template Variable (wizard)"
    _order = "id"

    wizard_id = fields.Many2one("letsbot.send.wizard", required=True, ondelete="cascade")
    token = fields.Char(required=True)
    source = fields.Char(
        "Value", help="A field of the document (e.g. partner_id.name, amount_total), fixed text (=Hello), "
                      "or :recipient_name, :record_name, :portal_url, :company_name.")
    value_preview = fields.Char("Preview", compute="_compute_value_preview")

    @api.depends("source", "token")
    def _compute_value_preview(self):
        service = self.env["letsbot.send.service"]
        for line in self:
            record = line.wizard_id._letsbot_records()[:1]
            line.value_preview = service._letsbot_eval_source(record, line.source) if record else ""


class LetsbotSendWizard(models.TransientModel):
    _name = "letsbot.send.wizard"
    _description = "Send WhatsApp (LetsBot)"

    run_key = fields.Char(default=lambda self: str(uuid.uuid4()), required=True)
    res_model = fields.Char("Document Model", required=True)
    res_ids_json = fields.Char("Document IDs", required=True, default="[]")
    record_count = fields.Integer(compute="_compute_record_count")
    template_id = fields.Many2one("letsbot.send.wizard.template", "Template",
                                  domain="[('run_key', '=', run_key)]")
    template_header = fields.Char(related="template_id.header")
    language_id = fields.Many2one(
        "letsbot.send.wizard.choice", "Language", compute="_compute_language_id", store=True, readonly=False,
        domain="[('run_key', '=', run_key), ('kind', '=', 'language'), ('template_id', '=', template_id)]")
    channel_id = fields.Many2one("letsbot.send.wizard.choice", "Send From",
                                 domain="[('run_key', '=', run_key), ('kind', '=', 'channel')]")
    show_channel = fields.Boolean()
    send_enabled = fields.Boolean(default=True)
    connection_error = fields.Char()
    variable_ids = fields.One2many("letsbot.send.wizard.variable", "wizard_id", "Variables",
                                   compute="_compute_variable_ids", store=True, readonly=False)
    has_reports = fields.Boolean(compute="_compute_has_reports")
    attach_pdf = fields.Boolean("Attach PDF", compute="_compute_attach_pdf", store=True, readonly=False)
    report_id = fields.Many2one("ir.actions.report", "PDF",
                                domain="[('model', '=', res_model), ('report_type', '=', 'qweb-pdf')]")
    recipient_preview = fields.Text("Recipients", compute="_compute_recipient_preview")
    body_preview = fields.Text("Message Preview", compute="_compute_body_preview")
    warning = fields.Text(compute="_compute_warning")
    can_send = fields.Boolean(compute="_compute_warning")

    # ------------------------------------------------------------------
    # defaults: load templates + account info once per wizard run
    # ------------------------------------------------------------------
    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        ctx = self.env.context
        model = res.get("res_model") or ctx.get("active_model")
        ids = ctx.get("active_ids") or ([ctx["active_id"]] if ctx.get("active_id") else [])
        if res.get("res_ids_json") and res["res_ids_json"] != "[]":
            ids = json.loads(res["res_ids_json"])
        if not model or model not in self.env or model == self._name:
            raise UserError(_("Open this action from a document (contact, order, invoice, ...)."))
        run_key = res.get("run_key") or str(uuid.uuid4())
        res.update({"res_model": model, "res_ids_json": json.dumps(list(ids)), "run_key": run_key})
        service = self.env["letsbot.send.service"]
        report = service._letsbot_default_report(model)
        if report and "report_id" in fields_list:
            res["report_id"] = report.id
        res.update(self._letsbot_load_options(run_key))
        return res

    @api.model
    def _letsbot_load_options(self, run_key):
        Api = self.env["letsbot.api"]
        vals = {"send_enabled": True, "connection_error": False, "show_channel": False}
        try:
            info = Api._letsbot_account_info()
            templates = Api._letsbot_templates()
        except LetsbotApiError as exc:
            vals.update({"connection_error": str(exc.args[0] if exc.args else exc), "send_enabled": False})
            return vals
        vals["send_enabled"] = bool(info.get("enabled", True))
        Template = self.env["letsbot.send.wizard.template"]
        Choice = self.env["letsbot.send.wizard.choice"]
        choices = []
        numbers = [n for n in info.get("numbers") or [] if isinstance(n, dict) and n.get("id")]
        if len(numbers) > 1:
            vals["show_channel"] = True
            for seq, number in enumerate(numbers):
                choice = Choice.create({
                    "run_key": run_key, "kind": "channel", "code": str(number["id"]), "sequence": seq,
                    "name": " ".join(filter(None, [number.get("label"), number.get("phone") and
                                                   "(%s)" % number["phone"]])) or str(number["id"])})
                if number.get("default") or "channel_id" not in vals:
                    vals["channel_id"] = choice.id
        default_template = False
        for item in templates:
            if not isinstance(item, dict) or not item.get("slug"):
                continue
            sendable = bool(item.get("sendable"))
            name = item.get("name") or item["slug"]
            if not sendable:
                name = "%s (%s)" % (name, item.get("status") or _("not ready"))
            template = Template.create({
                "run_key": run_key, "slug": item["slug"], "name": name, "module": item.get("module"),
                "languages": ",".join(item.get("languages") or []),
                "tokens": ",".join(item.get("tokens") or []),
                "header": item.get("header") or "none",
                "body_json": json.dumps(item.get("body") or {}, ensure_ascii=False),
                "status": item.get("status"), "sendable": sendable,
            })
            for seq, code in enumerate(item.get("languages") or []):
                choices.append({"run_key": run_key, "kind": "language", "template_id": template.id, "code": code,
                                "name": "%s (%s)" % (LANG_NAMES.get(code, code), code),
                                "sequence": seq})
            if sendable and not default_template:
                default_template = template.id
        if choices:
            Choice.create(choices)
        if default_template:
            vals["template_id"] = default_template
        return vals

    # ------------------------------------------------------------------
    # computes
    # ------------------------------------------------------------------
    def _letsbot_ids(self):
        try:
            ids = json.loads(self.res_ids_json or "[]")
        except ValueError:
            return []
        return [int(i) for i in ids if isinstance(i, int) or str(i).isdigit()]

    def _letsbot_records(self):
        if not self or not self.res_model or self.res_model not in self.env:
            return self.env["res.partner"]
        return self.env[self.res_model].browse(self._letsbot_ids()).exists()

    @api.depends("res_ids_json")
    def _compute_record_count(self):
        for wiz in self:
            wiz.record_count = len(wiz._letsbot_ids())

    @api.depends("res_model")
    def _compute_has_reports(self):
        service = self.env["letsbot.send.service"]
        for wiz in self:
            wiz.has_reports = bool(wiz.res_model and service._letsbot_reports(wiz.res_model))

    @api.depends("template_id")
    def _compute_language_id(self):
        Choice = self.env["letsbot.send.wizard.choice"]
        service = self.env["letsbot.send.service"]
        for wiz in self:
            options = Choice.search([("run_key", "=", wiz.run_key), ("kind", "=", "language"),
                                     ("template_id", "=", wiz.template_id._origin.id or wiz.template_id.id)]) \
                if wiz.template_id else Choice
            if not options:
                wiz.language_id = False
                continue
            recipient = service._letsbot_recipient(wiz._letsbot_records()[:1])
            code = service._letsbot_default_language(recipient, options.mapped("code"))
            wiz.language_id = options.filtered(lambda c: c.code == code)[:1] or options[:1]

    @api.depends("template_id")
    def _compute_variable_ids(self):
        service = self.env["letsbot.send.service"]
        for wiz in self:
            tokens = [t for t in (wiz.template_id.tokens or "").split(",") if t]
            wiz.variable_ids = [Command.clear()] + [
                Command.create({"token": token, "source": service._letsbot_default_source(wiz.res_model, token)})
                for token in tokens]

    @api.depends("template_id")
    def _compute_attach_pdf(self):
        for wiz in self:
            wiz.attach_pdf = wiz.template_id.header == "document" and bool(wiz.report_id)

    @api.depends("res_model", "res_ids_json")
    def _compute_recipient_preview(self):
        service = self.env["letsbot.send.service"]
        for wiz in self:
            records = wiz._letsbot_records()
            lines = []
            for record in records[:5]:
                recipient = service._letsbot_recipient(record)
                label = recipient["name"] or record.display_name
                lines.append("%s: %s" % (label, recipient["phone"] or _("no phone number, will be skipped")))
            if len(records) > 5:
                lines.append(_("… and %s more", len(records) - 5))
            wiz.recipient_preview = "\n".join(lines)

    @api.depends("template_id", "language_id", "variable_ids.source")
    def _compute_body_preview(self):
        service = self.env["letsbot.send.service"]
        for wiz in self:
            record = wiz._letsbot_records()[:1]
            if not wiz.template_id or not record:
                wiz.body_preview = False
                continue
            try:
                bodies = json.loads(wiz.template_id.body_json or "{}")
            except ValueError:
                bodies = {}
            body = bodies.get(wiz.language_id.code) or next(iter(bodies.values()), "") if bodies else ""
            variables = {line.token: service._letsbot_eval_source(record, line.source) for line in wiz.variable_ids}
            wiz.body_preview = service._letsbot_render_body(body, variables)

    @api.depends("template_id", "res_ids_json", "send_enabled", "connection_error")
    def _compute_warning(self):
        for wiz in self:
            warning = False
            if wiz.connection_error:
                warning = wiz.connection_error
            elif not wiz.send_enabled:
                warning = self.env["letsbot.api"]._letsbot_error_message("send_disabled")
            elif wiz.record_count > MAX_BATCH:
                warning = _("You can send to at most %(max)s records at once (%(count)s selected).",
                            max=MAX_BATCH, count=wiz.record_count)
            elif not wiz.template_id:
                warning = _("No WhatsApp template is ready. Create one in LetsBot → Notification templates → "
                            "Custom.") if not self.env["letsbot.send.wizard.template"].search_count(
                    [("run_key", "=", wiz.run_key)]) else False
            elif not wiz.template_id.sendable:
                warning = _("This template cannot be sent yet (status: %s). Pick an approved template.",
                            wiz.template_id.status or "-")
            wiz.warning = warning
            wiz.can_send = not warning and bool(wiz.template_id)

    # ------------------------------------------------------------------
    # send
    # ------------------------------------------------------------------
    def _letsbot_check_access(self, records):
        if hasattr(records, "check_access"):
            records.check_access("read")
        else:  # 17.0
            records.check_access_rights("read")
            records.check_access_rule("read")

    def action_send(self):
        self.ensure_one()
        if not self.can_send:
            raise UserError(self.warning or _("Choose a WhatsApp template."))
        records = self._letsbot_records()
        if not records:
            raise UserError(_("The selected documents no longer exist."))
        if len(records) > MAX_BATCH:
            raise UserError(_("You can send to at most %(max)s records at once (%(count)s selected).",
                              max=MAX_BATCH, count=len(records)))
        self._letsbot_check_access(records)
        service = self.env["letsbot.send.service"]
        sources = {line.token: line.source or "" for line in self.variable_ids}
        report = self.report_id if self.attach_pdf and self.report_id else None
        logs = service._letsbot_queue(
            records, self.template_id.slug, language=self.language_id.code or None, sources=sources,
            report=report, channel_id=int(self.channel_id.code) if self.channel_id.code else 0,
            origin="manual", run_key=self.run_key,
            languages=[c for c in (self.template_id.languages or "").split(",") if c])
        service._letsbot_deliver_logs(logs)
        return self._letsbot_summary(logs)

    def _letsbot_summary(self, logs):
        sent = logs.filtered(lambda log: log.status in ("sent", "queued", "delivered", "read"))
        retry = logs.filtered(lambda log: log.status == "pending")
        other = logs - sent - retry
        lines = [_("WhatsApp sent: %s", len(sent))]
        if retry:
            lines.append(_("Will retry shortly: %s", len(retry)))
        reasons = {}
        for log in other:
            reason = log.error_message or log.reason or log.status
            reasons.setdefault(reason, 0)
            reasons[reason] += 1
        for reason, count in reasons.items():
            lines.append(_("Not sent (%(reason)s): %(count)s", reason=reason, count=count))
        kind = "success" if not other and not retry else ("warning" if sent or retry else "danger")
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Send WhatsApp (LetsBot)"), "message": "\n".join(lines), "type": kind,
                       "sticky": kind != "success", "next": {"type": "ir.actions.act_window_close"}},
        }
