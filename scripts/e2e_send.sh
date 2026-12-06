#!/usr/bin/env bash
# Live end-to-end check of "Send WhatsApp from Odoo" (LETSBOT-CONTRACT.md §D) against REAL Odoo HTTP + cron
# and the fake LetsBot (scripts/fake_letsbot.py):
#   install -> pair -> letsbot.api templates.list/account.info -> wizard send with a real PDF (wkhtmltopdf)
#   -> server action queues -> cron (real Odoo cron thread) sends -> message.status refresh.
# Usage: scripts/e2e_send.sh 18      (network dev_default + service db; containers lbsend_odoo/lbsend_hook)
set -euo pipefail
MAJOR="${1:-18}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
NET="${LB_DOCKER_NETWORK:-dev_default}"
DB="${LB_E2E_DB:-lb_send_e2e${MAJOR}}"
IMG="odoo:${MAJOR}"
ODOO=lbsend_odoo
HOOK=lbsend_hook
ADDONS="/mnt/letsbot,/usr/lib/python3/dist-packages/odoo/addons"
DBARGS=(--db_host db --db_user odoo --db_password odoo)
INSTALL_EXTRA=(--without-demo=all)
[ "$MAJOR" -ge 19 ] && INSTALL_EXTRA=()
cleanup() { docker rm -f "$ODOO" "$HOOK" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup

shell() {
  docker run --rm -i --network "$NET" -v "$HERE/${MAJOR}.0:/mnt/letsbot:ro" --entrypoint odoo "$IMG" \
    shell "${DBARGS[@]}" --addons-path="$ADDONS" -d "$DB" --no-http --log-level=warn 2>/dev/null
}

echo "## 1. fresh DB with sale_management + letsbot_connector"
docker exec dev-db-1 dropdb -U odoo --if-exists "$DB"
docker run --rm --network "$NET" -v "$HERE/${MAJOR}.0:/mnt/letsbot:ro" --entrypoint odoo "$IMG" \
  "${DBARGS[@]}" --addons-path="$ADDONS" -d "$DB" -i sale_management,letsbot_connector \
  "${INSTALL_EXTRA[@]}" --stop-after-init --log-level=warn

echo "## 2. fake LetsBot + Odoo server (1 cron thread)"
docker run -d --name "$HOOK" --network "$NET" -v "$HERE/scripts:/s:ro" -e PUBLIC_URL="http://$HOOK:8765" \
  -e ODOO_URL_OVERRIDE="http://$ODOO:8069" --entrypoint python3 "$IMG" -u /s/fake_letsbot.py >/dev/null
docker run -d --name "$ODOO" --network "$NET" -v "$HERE/${MAJOR}.0:/mnt/letsbot:ro" --entrypoint odoo "$IMG" \
  "${DBARGS[@]}" --addons-path="$ADDONS" -d "$DB" --db-filter="^${DB}\$" --max-cron-threads=1 --workers=0 >/dev/null
for _ in $(seq 1 60); do
  docker exec "$HOOK" python3 -c "import urllib.request;urllib.request.urlopen('http://$ODOO:8069/web/login',timeout=2)" 2>/dev/null && break
  sleep 1
done

echo "## 3. pair"
REDIRECT=$(shell <<PY | grep '^REDIRECT=' | cut -d= -f2-
P = 'letsbot_connector.'
ICP = env['ir.config_parameter'].sudo()
ICP.set_param(P + 'connect_url', 'http://$HOOK:8765/odoo/connect')
ICP.set_param(P + 'allow_insecure_http', '1')
ICP.set_param('report.url', 'http://$ODOO:8069')
action = env['letsbot.pairing'].with_user(env.ref('base.user_admin')).action_start_pairing()
env.cr.commit()
print('REDIRECT=' + action['url'])
PY
)
docker exec "$HOOK" python3 -c "import urllib.request,sys;urllib.request.urlopen(sys.argv[1],timeout=60).read()" "$REDIRECT"

echo "## 4. module API + wizard send (real PDF) + server action"
shell <<'PY'
import json
P = 'letsbot_connector.'
admin = env.ref('base.user_admin')
print('status:', env['ir.config_parameter'].sudo().get_param(P + 'status'))
Api = env['letsbot.api'].with_user(admin)
print('templates.list:', [t['slug'] for t in Api._letsbot_call('templates.list', {})['templates']])
print('account.info enabled:', Api._letsbot_call('account.info', {})['enabled'])
print('bindings:', sorted(env['ir.actions.act_window'].search([('res_model', '=', 'letsbot.send.wizard')]).mapped('binding_model_id.model')))
partner = env['res.partner'].create({'name': 'E2E Reem', 'phone': '+966 50 123 4567'})
product = env['product.product'].create({'name': 'E2E product', 'list_price': 10})
so = env['sale.order'].create({'partner_id': partner.id, 'order_line': [(0, 0, {'product_id': product.id})]})
env.cr.commit()
W = env['letsbot.send.wizard'].with_user(admin).with_context(active_model='sale.order', active_ids=so.ids, active_id=so.id)
wiz = W.create(W.default_get(list(W._fields)))
print('wizard:', wiz.template_id.slug, wiz.language_id.code, 'pdf=%s' % wiz.attach_pdf, wiz.report_id.report_name)
print('preview:', wiz.body_preview)
res = wiz.action_send()
env.cr.commit()
print('notification:', res['params']['type'], res['params']['message'].replace('\n', ' | '))
log = env['letsbot.message.log'].search([('res_model', '=', 'sale.order'), ('res_id', '=', so.id)])
print('wizard log:', log.status, log.letsbot_message_id, log.idempotency_key)
action = env['ir.actions.server'].create({
    'name': 'E2E WhatsApp', 'model_id': env['ir.model']._get_id('sale.order'), 'state': 'letsbot_whatsapp',
    'letsbot_template_slug': 'order_ready', 'letsbot_variables': json.dumps({'ORDER_NUMBER': 'name'})})
action.with_context(active_model='sale.order', active_id=so.id, active_ids=so.ids).run()
env.cr.commit()
print('queued:', env['letsbot.message.log'].search_count([('status', '=', 'pending')]))
PY

echo "## 5. wait for the Odoo cron to send the queued message"
for _ in $(seq 1 60); do
  N=$(docker exec "$HOOK" python3 -c "import json,urllib.request;print(sum(1 for e in json.load(urllib.request.urlopen('http://localhost:8765/_log')) if e.get('action')=='message.send'))")
  [ "$N" -ge 2 ] && break
  sleep 2
done

echo "## 6. logs in Odoo + status refresh"
shell <<'PY'
Log = env['letsbot.message.log']
print('status refresh updated:', Log._cron_refresh_status())
env.cr.commit()
for log in Log.search([], order='id'):
    print(log.id, log.origin, log.res_model, log.res_id, log.template_slug, log.status, log.letsbot_message_id, log.reason or '')
so = env['sale.order'].search([], order='id desc', limit=1)
print('chatter notes:', len(so.message_ids.filtered(lambda m: 'WhatsApp sent via LetsBot' in (m.body or ''))))
PY

echo "## 7. fake LetsBot log"
docker exec "$HOOK" python3 -c "
import json,urllib.request
log=json.load(urllib.request.urlopen('http://localhost:8765/_log'))
api=[e for e in log if e['kind']=='api']
for e in api:
    print('api', e.get('action'), 'valid=%s' % e['valid_signature'], 'http=%s' % e.get('http'), json.dumps(e.get('data'), ensure_ascii=False)[:300])
bad=[e for e in api if not e['valid_signature']]
sends=[e for e in api if e.get('action')=='message.send' and e.get('answer',{}).get('ok')]
docs=[e for e in sends if (e['data'].get('document') or {}).get('bytes_base64')]
print('RESULT: %d api calls, %d invalid signatures, %d sends ok, %d with PDF' % (len(api), len(bad), len(sends), len(docs)))
"
