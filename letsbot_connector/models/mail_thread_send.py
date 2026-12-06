# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
from odoo import _, models
from odoo.exceptions import AccessError


class MailThreadLetsbotSend(models.AbstractModel):
    _inherit = "mail.thread"

    def letsbot_send_whatsapp(self, template_slug, values=None, language=None, report=None):
        """Queue a LetsBot WhatsApp template message for each record (server actions / code).

        The message is sent by a scheduled action right after the transaction
        commits, so this is safe inside automation rules::

            record.letsbot_send_whatsapp("order_ready", {"ORDER_NUMBER": record.name})

        :param str template_slug: LetsBot template slug
        :param dict values: {TOKEN: value}; missing tokens use the smart default mapping
        :param str language: template language code (default: recipient's language)
        :param report: ``ir.actions.report`` record, id or XML id of a PDF to attach
        :return: the queued ``letsbot.message.log`` records
        """
        if not self.env.su and not self.env.user.has_group("base.group_user"):
            raise AccessError(_("Only internal users can send WhatsApp messages."))
        if isinstance(report, str):
            report = self.env.ref(report)
        elif isinstance(report, int):
            report = self.env["ir.actions.report"].browse(report)
        service = self.env["letsbot.send.service"]
        logs = service._letsbot_queue(self, template_slug, language=language, values=values or {},
                                      report=report or None, origin="code")
        if logs.filtered(lambda log: log.status == "pending"):
            service._letsbot_trigger_send_cron()
        return logs
