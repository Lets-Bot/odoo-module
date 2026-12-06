# Part of LetsBot Connector. See LICENSE file for full copyright and licensing details.
{
    "name": "LetsBot WhatsApp Sign-up Verification",
    "summary": "Bridge: verify the phone of new sign-ups with a WhatsApp code sent by LetsBot.",
    "version": "@@SERIES@@.1.2.0",
    "category": "Hidden",
    "author": "LetsBot",
    "website": "https://letsbot.net",
    "maintainer": "LetsBot",
    "support": "support@letsbot.net",
    "license": "LGPL-3",
    "depends": ["letsbot_connector", "auth_signup"],
    "data": [
        "views/signup_templates.xml",
    ],
    "installable": True,
    "application": False,
    "auto_install": True,
}
