#!/bin/sh
# Удаление dsh-monitor с хоста.
#
#   sudo sh uninstall.sh            # снять сервисы, код и пользователя; ДАННЫЕ оставить
#   sudo sh uninstall.sh --purge    # плюс удалить /var/lib/dsh-monitor (ключи, история, аудит)
set -eu

PREFIX="${PREFIX:-/opt/dsh-monitor}"
CONF="${CONF:-/etc/dsh-monitor}"
STATE="${STATE:-/var/lib/dsh-monitor}"
RUN_USER="${RUN_USER:-dsh-monitor}"
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

die() { printf 'ошибка: %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" = "0" ] || die "нужен root (sudo)"

for unit in dsh-monitor-collector dsh-monitor-agent; do
    if systemctl list-unit-files "$unit.service" >/dev/null 2>&1; then
        systemctl disable --now "$unit.service" 2>/dev/null || true
        rm -f "/etc/systemd/system/$unit.service"
        printf 'снят %s\n' "$unit"
    fi
done

if systemctl list-unit-files dsh-monitor-diskprobe.timer >/dev/null 2>&1; then
    systemctl disable --now dsh-monitor-diskprobe.timer 2>/dev/null || true
    rm -f /etc/systemd/system/dsh-monitor-diskprobe.timer /etc/systemd/system/dsh-monitor-diskprobe.service
    printf 'снят анализ диска (dsh-monitor-diskprobe)\n'
fi

if systemctl list-unit-files dsh-monitor-updater.timer >/dev/null 2>&1; then
    systemctl disable --now dsh-monitor-updater.timer 2>/dev/null || true
    rm -f /etc/systemd/system/dsh-monitor-updater.timer /etc/systemd/system/dsh-monitor-updater.service
    printf 'снято самообновление (dsh-monitor-updater)\n'
fi
systemctl daemon-reload

if [ "$PURGE" = "1" ]; then
    printf 'удаляю данные %s (ключи, история, аудит)\n' "$STATE"
    rm -rf "$STATE"
else
    printf 'данные оставлены в %s (для удаления: --purge)\n' "$STATE"
fi

rm -rf "$PREFIX"
rm -rf "$CONF"

if id "$RUN_USER" >/dev/null 2>&1; then
    userdel "$RUN_USER" 2>/dev/null || true
    printf 'пользователь %s удалён\n' "$RUN_USER"
fi

printf 'готово\n'
