#!/bin/sh
# Установка dsh-monitor на Linux-хост. Только python3 (3.10+), без pip.
#
#   из локальной копии:      sudo sh install.sh collector
#   из git одной командой:   sudo sh install.sh collector https://github.com/USER/dsh-monitor.git
#
# Повторный запуск безопасен: обновляет код, конфиги не перезаписывает,
# пользователя и каталоги не ломает.
set -eu

ROLE="${1:-}"
REPO="${2:-}"
PREFIX="${PREFIX:-/opt/dsh-monitor}"
CONF="${CONF:-/etc/dsh-monitor}"
STATE="${STATE:-/var/lib/dsh-monitor}"
RUN_USER="${RUN_USER:-dsh-monitor}"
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

# --- код ---
if [ -n "$REPO" ]; then
    command -v "$GIT" >/dev/null 2>&1 || die "не найден git"
    if [ -d "$PREFIX/.git" ]; then
        say "обновляю код в $PREFIX"
        "$GIT" -C "$PREFIX" pull --ff-only
    else
        say "клонирую $REPO → $PREFIX"
        mkdir -p "$(dirname "$PREFIX")"
        # без --depth: самообновление переключается на теги, а неполная история
        # делает checkout произвольного тега невозможным
        "$GIT" clone "$REPO" "$PREFIX"
    fi
    SRC="$PREFIX"
else
    SRC="$(cd "$(dirname "$0")" && pwd)"
    if [ "$SRC" != "$PREFIX" ]; then
        say "копирую код $SRC → $PREFIX"
        mkdir -p "$PREFIX"
        cp -r "$SRC/agent" "$SRC/collector" "$SRC/deploy" "$PREFIX/"
        cp "$SRC/README.md" "$SRC/LICENSE" "$PREFIX/" 2>/dev/null || true
    else
        say "код уже в $PREFIX"
    fi
fi
[ -f "$PREFIX/agent/agent.py" ] || die "в $PREFIX нет agent/agent.py"

# --- системный пользователь: без shell, без домашнего каталога ---
if id "$RUN_USER" >/dev/null 2>&1; then
    say "пользователь $RUN_USER уже есть"
else
    say "создаю системного пользователя $RUN_USER"
    useradd --system --no-create-home --home-dir "$STATE" --shell /usr/sbin/nologin "$RUN_USER"
fi

mkdir -p "$CONF" "$STATE"
chown -R "$RUN_USER:$RUN_USER" "$STATE"
chmod 0750 "$STATE"

# --- ssh нужен только коллектору ---
if [ "$ROLE" = "collector" ]; then
    command -v ssh >/dev/null 2>&1 || say "предупреждение: ssh не найден, SSH-консоль не заработает"
fi

install_unit() {
    unit="$1"
    install -m 644 "$PREFIX/deploy/$unit" /etc/systemd/system/"$unit"
    systemctl daemon-reload
}

if [ "$ROLE" = "collector" ]; then
    [ -f "$CONF/collector.json" ] || cp "$PREFIX/collector/config.example.json" "$CONF/collector.json"
    chmod 0640 "$CONF/collector.json"
    chown root:"$RUN_USER" "$CONF/collector.json"
    install_unit dsh-monitor-collector.service
    systemctl enable --now dsh-monitor-collector
    say ""
    say "коллектор запущен. Задайте token в $CONF/collector.json (права 0640, группа $RUN_USER) и:"
    say "  systemctl restart dsh-monitor-collector"
    say "  curl -s -H 'Authorization: Bearer ТОКЕН' http://127.0.0.1:8443/healthz"
else
    [ -f "$CONF/agent.json" ] || cp "$PREFIX/agent/config.example.json" "$CONF/agent.json"
    chmod 0640 "$CONF/agent.json"
    chown root:"$RUN_USER" "$CONF/agent.json"
    install_unit dsh-monitor-agent.service
    install -m 644 "$PREFIX/deploy/dsh-monitor-diskprobe.service" /etc/systemd/system/
    install -m 644 "$PREFIX/deploy/dsh-monitor-diskprobe.timer" /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now dsh-monitor-diskprobe.timer >/dev/null 2>&1 || true
    systemctl enable --now dsh-monitor-agent
    say ""
    say "агент запущен. Заполните $CONF/agent.json (url, token, что мониторить), затем:"
    say "  systemctl restart dsh-monitor-agent"
    say "  python3 $PREFIX/agent/agent.py --config $CONF/agent.json --dry-run"
fi

say ""
say "код: $PREFIX · конфиги: $CONF · данные: $STATE · пользователь: $RUN_USER"

# --- самообновление из git (только для git-чекаута) ---
if [ -d "$PREFIX/.git" ]; then
    [ -f "$CONF/updater.json" ] || cp "$PREFIX/deploy/updater.example.json" "$CONF/updater.json"
    chmod 0644 "$CONF/updater.json"
    install -m 644 "$PREFIX/deploy/dsh-monitor-updater.service" /etc/systemd/system/
    install -m 644 "$PREFIX/deploy/dsh-monitor-updater.timer" /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now dsh-monitor-updater.timer >/dev/null 2>&1 || true
    say ""
    say "самообновление включено: таймер dsh-monitor-updater (каждые 6 ч, только теги)"
    say "  systemctl list-timers dsh-monitor-updater.timer"
    say "  python3 $PREFIX/updater.py --check          # есть ли новый релиз"
    say "  python3 $PREFIX/updater.py --apply          # обновить вручную"
    say "  journalctl -u dsh-monitor-updater -n 20     # журнал"
    say "выключить: systemctl disable --now dsh-monitor-updater.timer"
else
    say "самообновление не настроено: $PREFIX не git-чекаут (ставьте с git-url)"
fi
