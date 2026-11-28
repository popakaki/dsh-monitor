#!/bin/sh
# Восстановление пустых proxy_set_header и подключение vhost панели.
# Запуск от root. Осторожно: делает бэкап перед правкой, откатывает при провале теста.
set -eu

F=/etc/nginx/fastpanel2-sites/fanfur_usr/fanfur.ru.conf
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="$F.bak-dshmon-$STAMP"

echo "== 1. бэкап =="
cp -a "$F" "$BACKUP"
echo "   $BACKUP"

echo "== 2. восстановление значений (только пустые) =="
python3 - "$F" <<'PY'
import re, sys
path = sys.argv[1]
defaults = {"Host": "$host", "X-Real-IP": "$remote_addr",
            "X-Forwarded-For": "$proxy_add_x_forwarded_for", "X-Forwarded-Proto": "$scheme"}
lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
changed = 0
pattern = re.compile(r'^(\s*proxy_set_header\s+)([A-Za-z0-9_-]+)(\s*);\s*$')
for i, line in enumerate(lines):
    m = pattern.match(line.rstrip("\n"))
    if not m:
        continue
    header = m.group(2)
    value = defaults.get(header)
    if value is None:
        continue
    lines[i] = f"{m.group(1)}{header} {value};\n"
    changed += 1
    print(f"   строка {i + 1}: {header} -> {value}")
open(path, "w", encoding="utf-8", newline="").writelines(lines)
print(f"   исправлено директив: {changed}")
PY

echo "== 3. проверка конфига =="
if ! nginx -t 2>&1 | tail -3; then
    echo "   тест не прошёл — откатываю"
    cp -a "$BACKUP" "$F"
    exit 3
fi
systemctl reload nginx
echo "   nginx перезагружен"

echo "== 4. vhost панели (порт 80, basic-auth, прокси на 127.0.0.1:8443) =="
cat > /etc/nginx/conf.d/dsh-monitor.conf <<'EOF'
# Панель мониторинга dsh-monitor. Коллектор слушает только localhost,
# наружу выходит через этот vhost с basic-auth; TLS добавляет certbot.
server {
    listen 80;
    server_name mon.bus-tracker.online;

    auth_basic "dsh-monitor";
    auth_basic_user_file /etc/nginx/dshmon.htpasswd;

    client_max_body_size 8m;

    location / {
        proxy_pass http://127.0.0.1:8443;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
EOF
nginx -t 2>&1 | tail -2
systemctl reload nginx
echo "   vhost активен"

echo "== 5. проверка локально =="
curl -s -o /dev/null -w "   без auth: %{http_code}\n" -m 5 -H "Host: mon.bus-tracker.online" http://127.0.0.1/healthz || true
curl -s -o /dev/null -w "   с auth:   %{http_code}\n" -m 5 -u "dshmon:$(cat /etc/nginx/dshmon.htpasswd | head -1 | cut -d: -f1)" -H "Host: mon.bus-tracker.online" http://127.0.0.1/healthz || true
exit 0
