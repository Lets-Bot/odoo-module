# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
from . import models
from . import wizard


def post_init_hook(env):
    env["letsbot.send.service"].sudo()._letsbot_sync_send_bindings()
