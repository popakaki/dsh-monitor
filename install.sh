#!/bin/sh
# Установка dsh-monitor на Linux-хост. Только python3 (3.10+), без pip.
#
#   # из локальной копии
#   sudo sh install.sh collector
#   sudo sh install.sh agent
#
#   # прямо из git одной командой (клон в /opt/dsh-monitor, затем установка)
#   sudo sh install.sh collector https://github.com/USER/dsh-monitor.git
#   sudo sh install.sh agent     https://github.com/USER/dsh-monitor.git
#
# Повторный запуск безопасен: обновляет код (git pull), конфиги не перезаписывает.
set -eu

ROLE="${1:-}"
REPO="${2:-}"
PREFIX="${PREFIX:-/opt/dsh-monitor}"
CONF="${CONF:-/etc/dsh-monitor}"
STATE="${STATE:-/var/lib/dsh-monitor}"
GIT="${GIT:-git}"

say() { printf '%s\n' "$*"; }
die() { printf 'ошибка: %s\n' "$*" >&2; exit 1; }

case "$ROLE" in
    collector|agent) ;;
    *) say "использование: sh install.sh [collector|agent] [git-url]"; exit 2 ;;
esac

[ "$(id -u)" = "0" ] || die "нужен root (sudo)"

command -v python3 >/dev/null 2>&1 || die "не найден python3"
python3 - <<'PY' || exit 1
import sys
if sys.version_info < (3, 10):
    sys.exit("нужен python3.10 или новее, найден %s" % sys.version.split()[0])
print("python:", sys.version.split()[0])
PY

# --- код: либо уже в PREFIX (git-деплой), либо локальная копия, либо клонируем ---
if [ -n "$REPO" ]; then
    command -v "$GIT" >/dev/null 2>&1 || die "не найден git"
    if [ -d "$PREFIX/.git" ]; then
        say "обновляю код в $PREFIX"
        "$GIT" -C "$PREFIX" pull --ff-only
    else
        say "клонирую $REPO → $PREFIX"
        mkdir -p "$(dirname "$PREFIX")"
        "$GIT" clone --depth 1 "$REPO" "$PREFIX"
    fi
    SRC="$PREFIX"
else
    SRC="$(cd "$(dirname "$0")" && pwd)"
    if [ "$SRC" != "$PREFIX" ]; then
        say "копирую код $SRC → $PREFIX"
        mkdir -p "$PREFIX"
        cp -r "$SRC/agent" "$SRC/collector" "$PREFIX/"
        cp "$SRC/README.md" "$SRC/LICENSE" "$PREFIX/" 2>/dev/null || true
    else
        say "код уже в $PREFIX (git-деплой)"
    fi
fi

[ -f "$PREFIX/agent/agent.py" ] || die "в $PREFIX нет agent/agent.py"

mkdir -p "$CONF" "$STATE"

install_unit() {
    unit="$1"
    install -m 644 "$PREFIX/deploy/$unit" /etc/systemd/system/"$unit"
    systemctl daemon-reload
}

if [ "$ROLE" = "collector" ]; then
    [ -f "$CONF/collector.json" ] || cp "$PREFIX/collector/config.example.json" "$CONF/collector.json"
    install_unit dsh-monitor-collector.service
    systemctl enable --now dsh-monitor-collector
    say ""
    say "коллектор запущен. Задайте token в $CONF/collector.json и перезапустите:"
    say "  systemctl restart dsh-monitor-collector"
    say "  curl -s -H 'Authorization: Bearer ТОКЕН' http://127.0.0.1:8443/healthz"
else
    [ -f "$CONF/agent.json" ] || cp "$PREFIX/agent/config.example.json" "$CONF/agent.json"
    install_unit dsh-monitor-agent.service
    systemctl enable --now dsh-monitor-agent
    say ""
    say "агент запущен. Проверьте/заполните $CONF/agent.json, затем:"
    say "  systemctl restart dsh-monitor-agent"
    say "  python3 $PREFIX/agent/agent.py --config $CONF/agent.json --dry-run"
fi

say ""
say "код: $PREFIX · конфиги: $CONF · данные: $STATE"
