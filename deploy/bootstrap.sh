#!/bin/sh
# bootstrap.sh — однокомандная установка dsh-monitor на чистый Ubuntu/Debian.
#
#   curl -fsSL https://raw.githubusercontent.com/popakaki/dsh-monitor/main/deploy/bootstrap.sh \
#     | sudo sh -s -- both
#
# Роли: both (по умолчанию), collector, agent.
# Флаги: --dry-run (показать шаги, ничего не менять), --no-actions (без кнопок
# restart/reboot), --self-test (проверить генерацию конфигов и выйти).
#
# Что делает (идемпотентно):
#   1. ставит git/python3/curl, если их нет;
#   2. клонирует репозиторий в /opt/dsh-monitor (или обновляет);
#   3. вызывает штатный install.sh: systemd-юниты, таймер самообновления, конфиги;
#   4. генерирует токен, пишет collector.json (только 127.0.0.1) и agent.json;
#   5. создаёт пользователя dsh-monitor-ops, ключ и sudoers — кнопки restart/reboot;
#   6. регистрирует ключ хоста в коллекторе, поднимает сервисы и проверяет healthz;
#   7. печатает токен, путь к нему и команду туннеля до сайта.
set -eu

ROLE="both"
DRY_RUN=0
WITH_ACTIONS=1
SELF_TEST=0
REPO_URL="${REPO_URL:-https://github.com/popakaki/dsh-monitor.git}"
PREFIX="${PREFIX:-/opt/dsh-monitor}"
CONF="${CONF:-/etc/dsh-monitor}"
STATE="${STATE:-/var/lib/dsh-monitor}"
OPS_USER="${OPS_USER:-dsh-monitor-ops}"
PYTHON="${PYTHON:-python3}"
API="http://127.0.0.1:8443"

for arg in "$@"; do
    case "$arg" in
        collector|agent|both) ROLE="$arg" ;;
        --dry-run) DRY_RUN=1 ;;
        --no-actions) WITH_ACTIONS=0 ;;
        --self-test) SELF_TEST=1 ;;
        -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
        *) echo "неизвестный аргумент: $arg" >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
run() { if [ "$DRY_RUN" = "1" ]; then printf '   [dry-run] %s\n' "$*"; else "$@"; fi; }

collector_json() {
    "$PYTHON" - "$1" <<'PY'
import json, sys
json.dump({"bind": "127.0.0.1", "port": 8443, "token": sys.argv[1],
           "data": "/var/lib/dsh-monitor/data", "stale_seconds": 180,
           "refresh_seconds": 15, "keep_days": 30}, sys.stdout)
PY
}

agent_json() {
    "$PYTHON" - "$1" <<'PY'
import json, shutil, sys
watched = [s for s in ("nginx", "postgresql", "docker", "redis") if shutil.which("systemctl")]
json.dump({"url": "http://127.0.0.1:8443/ingest", "token": sys.argv[1], "interval": 60,
           "timeout": 10, "gzip": True, "spool": "/var/lib/dsh-monitor/queue.jsonl",
           "collect_access": True, "disks": ["/"],
           "services": {"watch": watched, "include_failed": True},
           "web": [], "tags": ["bootstrap"]}, sys.stdout)
PY
}

write_json() {
    path="$1"; shift
    if [ "$DRY_RUN" = "1" ] || [ "$SELF_TEST" = "1" ]; then
        printf '   [dry-run] записал бы %s\n' "$path"
        return
    fi
    "$PYTHON" - "$path" "$@" <<'PY'
import json, sys
path, raw = sys.argv[1], sys.argv[2]
with open(path, "w", encoding="utf-8") as fh:
    json.dump(json.loads(raw), fh, indent=2, ensure_ascii=False)
    fh.write("\n")
PY
    chmod 0640 "$path"
}

# ------------------------------------------------------------- self-test
if [ "$SELF_TEST" = "1" ]; then
    step "self-test"
    COLLECTOR_JSON=$(collector_json "self-test-token-0123456789")
    AGENT_JSON=$(agent_json "self-test-token-0123456789")
    printf '%s' "$COLLECTOR_JSON" | "$PYTHON" -c '
import json, sys
d = json.load(sys.stdin)
assert d["bind"] == "127.0.0.1", d["bind"]
assert d["port"] == 8443
assert len(d["token"]) > 8
assert d["keep_days"] == 30
print("collector.json: ok")'
    printf '%s' "$AGENT_JSON" | "$PYTHON" -c '
import json, sys
d = json.load(sys.stdin)
assert d["url"] == "http://127.0.0.1:8443/ingest", d["url"]
assert d["interval"] == 60
assert isinstance(d["services"]["watch"], list)
print("agent.json: ok")'
    say "self-test пройден"
    exit 0
fi

if [ "$DRY_RUN" != "1" ] && [ "$(id -u)" != "0" ]; then
    echo "нужен root: запускайте через sudo (или --dry-run для проверки)" >&2
    exit 1
fi

# ------------------------------------------------------------------ 1. пакеты
step "пакеты"
need=""
command -v git >/dev/null 2>&1 || need="$need git"
command -v "$PYTHON" >/dev/null 2>&1 || need="$need python3"
command -v curl >/dev/null 2>&1 || need="$need curl"
if [ -n "$need" ]; then
    say "устанавливаю:$need"
    run sh -c "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq$need"
else
    say "git, python3, curl уже есть"
fi
"$PYTHON" - <<'PY' || { echo "нужен python3.10+" >&2; exit 1; }
import sys
if sys.version_info < (3, 10):
    sys.exit("python %s < 3.10" % sys.version.split()[0])
print("python:", sys.version.split()[0])
PY

# ---------------------------------------------------------------------- 2. код
step "код из git"
if [ -d "$PREFIX/.git" ]; then
    say "обновляю $PREFIX"
    run git -C "$PREFIX" fetch --quiet --tags origin
    run git -C "$PREFIX" reset --hard --quiet origin/HEAD
else
    run mkdir -p "$(dirname "$PREFIX")"
    run git clone --quiet "$REPO_URL" "$PREFIX"
fi

# ---------------------------------------------------------------- 3. установка
step "штатная установка ($ROLE)"
case "$ROLE" in
    collector) run sh "$PREFIX/install.sh" collector "$REPO_URL" ;;
    agent)     run sh "$PREFIX/install.sh" agent "$REPO_URL" ;;
    both)
        run sh "$PREFIX/install.sh" collector "$REPO_URL"
        run sh "$PREFIX/install.sh" agent "$REPO_URL"
        ;;
esac

# ------------------------------------------------------------------ 4. токен
step "токен"
TOKEN_FILE="$STATE/token"
if [ -f "$TOKEN_FILE" ]; then
    TOKEN=$(cat "$TOKEN_FILE")
    say "токен уже есть — использую сохранённый"
else
    TOKEN=$("$PYTHON" -c "import secrets; print(secrets.token_hex(32))")
    if [ "$DRY_RUN" = "1" ]; then
        say "[dry-run] сгенерировал бы токен и сохранил в $TOKEN_FILE"
    else
        install -m 0600 -o root -g root /dev/null "$TOKEN_FILE"
        printf '%s' "$TOKEN" > "$TOKEN_FILE"
    fi
fi

# ---------------------------------------------------------------- 5. конфиги
step "конфиги"
if [ "$ROLE" = "collector" ] || [ "$ROLE" = "both" ]; then
    write_json "$CONF/collector.json" "$(collector_json "$TOKEN")" dry
    say "коллектор: 127.0.0.1:8443 (наружу не слушает)"
fi
if [ "$ROLE" = "agent" ] || [ "$ROLE" = "both" ]; then
    write_json "$CONF/agent.json" "$(agent_json "$TOKEN")" dry
    say "агент: отправляет на 127.0.0.1:8443, службы и диски — по умолчанию"
fi

# -------------------------------------------------- 6. кнопки restart/reboot
if [ "$WITH_ACTIONS" = "1" ] && { [ "$ROLE" = "collector" ] || [ "$ROLE" = "both" ]; }; then
    step "SSH-управление (restart/reboot с сайта)"
    if id "$OPS_USER" >/dev/null 2>&1; then
        say "пользователь $OPS_USER уже есть"
    else
        run useradd --system --create-home --shell /bin/bash "$OPS_USER"
    fi
    OPS_SSH="/home/$OPS_USER/.ssh"
    run install -d -m 0700 -o "$OPS_USER" -g "$OPS_USER" "$OPS_SSH"
    OPS_KEY="$STATE/ops_ed25519"
    if [ ! -f "$OPS_KEY" ] && [ "$DRY_RUN" != "1" ]; then
        ssh-keygen -t ed25519 -N "" -C "dsh-monitor-ops@$(hostname)" -f "$OPS_KEY" -q
    elif [ "$DRY_RUN" = "1" ]; then
        printf '   [dry-run] ssh-keygen -f %s\n' "$OPS_KEY"
    fi
    if [ "$DRY_RUN" != "1" ]; then
        PUB=$(cat "$OPS_KEY.pub")
        touch "$OPS_SSH/authorized_keys"
        grep -qF "$PUB" "$OPS_SSH/authorized_keys" || printf '%s\n' "$PUB" >> "$OPS_SSH/authorized_keys"
        chown "$OPS_USER:$OPS_USER" "$OPS_SSH/authorized_keys"
        chmod 0600 "$OPS_SSH/authorized_keys"
        cat > /etc/sudoers.d/dsh-monitor <<EOF
$OPS_USER ALL=(root) NOPASSWD: /usr/bin/systemctl restart *
$OPS_USER ALL=(root) NOPASSWD: /usr/bin/systemctl start *
$OPS_USER ALL=(root) NOPASSWD: /usr/bin/systemctl stop *
$OPS_USER ALL=(root) NOPASSWD: /bin/systemctl reboot, /usr/bin/systemctl reboot
EOF
        chmod 0440 /etc/sudoers.d/dsh-monitor
        if visudo -c -f /etc/sudoers.d/dsh-monitor >/dev/null 2>&1; then
            say "sudoers проверен visudo"
        else
            rm -f /etc/sudoers.d/dsh-monitor
            say "ВНИМАНИЕ: sudoers не прошёл проверку и удалён — кнопки не заработают"
        fi
    fi
fi

# ------------------------------------------------------------------ 7. запуск
step "перезапуск сервисов"
if [ "$ROLE" = "collector" ] || [ "$ROLE" = "both" ]; then run systemctl restart dsh-monitor-collector; fi
if [ "$ROLE" = "agent" ] || [ "$ROLE" = "both" ]; then run systemctl restart dsh-monitor-agent; fi

if [ "$DRY_RUN" = "1" ]; then
    step "dry-run завершён"
    say "ничего не изменено"
    exit 0
fi

# ------------------------------------------------- 8. регистрация SSH-ключа
HOSTNAME_LOCAL=$(hostname)
if [ "$WITH_ACTIONS" = "1" ] && { [ "$ROLE" = "collector" ] || [ "$ROLE" = "both" ]; }; then
    step "регистрирую SSH-ключ хоста в коллекторе"
    KEY_JSON=$("$PYTHON" - "$STATE/ops_ed25519" "$OPS_USER" "$HOSTNAME_LOCAL" <<'PY'
import json, sys
path, user, host = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, encoding="utf-8") as fh:
    key = fh.read()
json.dump({"host": host, "user": user, "address": "127.0.0.1", "port": 22, "key": key}, sys.stdout)
PY
)
    registered=0
    for _ in 1 2 3 4 5; do
        if curl -fsS -m 10 -X POST -H "Content-Type: application/json" \
             -H "Authorization: Bearer $TOKEN" --data-binary "$KEY_JSON" \
             "$API/api/keys" >/dev/null 2>&1; then
            registered=1
            say "ключ зарегистрирован для хоста $HOSTNAME_LOCAL"
            break
        fi
        sleep 2
    done
    [ "$registered" = "1" ] || say "ВНИМАНИЕ: ключ не зарегистрирован — добавьте его вручную на странице /keys"
fi

# ---------------------------------------------------------------- 9. проверки
step "проверки"
if [ "$ROLE" = "collector" ] || [ "$ROLE" = "both" ]; then
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        curl -fsS -m 5 "$API/healthz" >/dev/null 2>&1 && break
        sleep 1
    done
    say "healthz: $(curl -fsS -m 5 "$API/healthz" 2>/dev/null || echo 'нет ответа')"
fi
say "юниты: collector=$(systemctl is-active dsh-monitor-collector 2>/dev/null || echo n/a) agent=$(systemctl is-active dsh-monitor-agent 2>/dev/null || echo n/a)"
say "обновления: $(systemctl is-active dsh-monitor-updater.timer 2>/dev/null || echo n/a)"

step "готово"
cat <<EOF
Токен (в $TOKEN_FILE, права 0600):
  $TOKEN

Сайт слушает только localhost. С рабочей машины — через туннель:
  ssh -N -L 8443:127.0.0.1:8443 <пользователь>@<этот-сервер>
  браузер: http://127.0.0.1:8443/?token=$TOKEN

Проверка на сервере:
  curl -s -H "Authorization: Bearer \$(cat $TOKEN_FILE)" $API/healthz
  curl -s -H "Authorization: Bearer \$(cat $TOKEN_FILE)" $API/api/hosts
EOF
exit 0
