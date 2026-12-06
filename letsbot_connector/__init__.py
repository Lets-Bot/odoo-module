# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
from . import models
from . import wizard
from . import controllers


def post_init_hook(env, registry=None):
    # 17+: post_init_hook(env); 16.0: post_init_hook(cr, registry)
    if registry is not None:
        from odoo import SUPERUSER_ID, api
        env = api.Environment(env, SUPERUSER_ID, {})
    env["letsbot.send.service"].sudo()._letsbot_sync_send_bindings()
