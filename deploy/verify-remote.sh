#!/bin/sh
# Пост-установочная проверка dsh-monitor на сервере. Запускать от root.
set -eu
TOKEN=$(cat /var/lib/dsh-monitor/token)
API=http://127.0.0.1:8443

echo "== юниты =="
for u in dsh-monitor-collector dsh-monitor-agent dsh-monitor-updater.timer; do
    printf '  %-32s %s\n' "$u" "$(systemctl is-active "$u" 2>/dev/null || echo n/a)"
done

echo "== порты =="
ss -ltnp 2>/dev/null | grep -E ':(8443|5000)\b' || echo "  8443 не слушается"

echo "== healthz =="
curl -fsS -m 5 -H "Authorization: Bearer $TOKEN" "$API/healthz"; echo

echo "== хосты в мониторинге =="
curl -fsS -m 5 -H "Authorization: Bearer $TOKEN" "$API/api/hosts"; echo

echo "== снимок (ключевые поля) =="
curl -fsS -m 5 -H "Authorization: Bearer $TOKEN" "$API/api/hosts" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); [print("  ", h["host"], "cpu", h["cpu"], "mem", h["memory"], "failed", h["failed_services"], "ssh_key", h["ssh_key"]) for h in d["hosts"]]'

echo "== ключи =="
curl -fsS -m 5 -H "Authorization: Bearer $TOKEN" "$API/api/keys" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); [print("  ", k, v["user"]+"@"+v["address"]+":"+str(v["port"])) for k,v in d["keys"].items()] or print("  нет")'

echo "== метрики (первые строки) =="
curl -fsS -m 5 -H "Authorization: Bearer $TOKEN" "$API/metrics" | grep -E 'age_seconds|cpu_pct|services_failed' | head -5

echo "== действия: тестовый юнит =="
cat > /etc/systemd/system/dsh-monitor-selftest.service <<'EOF'
[Unit]
Description=dsh-monitor self-test unit (disposable)
[Service]
Type=simple
ExecStart=/bin/sleep 3600
EOF
systemctl daemon-reload
systemctl start dsh-monitor-selftest.service
sleep 1
systemctl is-active dsh-monitor-selftest.service || true

HOSTNAME_LOCAL=$(hostname)
python3 - "$HOSTNAME_LOCAL" <<'PY' > /tmp/act.json
import json, sys
json.dump({"action": "service.restart", "unit": "dsh-monitor-selftest.service", "confirm": sys.argv[1]}, sys.stdout)
PY
curl -s -m 60 -X POST -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  --data-binary @/tmp/act.json "$API/api/actions/$(hostname)/run"; echo
rm -f /tmp/act.json

echo "== журнал действий =="
curl -fsS -m 5 -H "Authorization: Bearer $TOKEN" "$API/api/audit?limit=5" \
  | python3 -c 'import json,sys; [print("  ", e.get("at"), e.get("event"), e.get("action") or e.get("command",""), "->", e.get("code")) for e in json.load(sys.stdin)["events"][-5:]]'

systemctl stop dsh-monitor-selftest.service 2>/dev/null || true
rm -f /etc/systemd/system/dsh-monitor-selftest.service
systemctl daemon-reload
echo "тестовый юнит удалён"

echo "== самообновление =="
cd /opt/dsh-monitor && git describe --tags --always && python3 updater.py --status

echo "== временные права снимаются отдельно (99-dshmon-bootstrap) =="
ls -1 /etc/sudoers.d/ 2>/dev/null || true
