#!/bin/sh
# Обновление установленного dsh-monitor из git.
#
#   sudo sh update.sh              # обновить код и перезапустить сервисы
#   sudo sh update.sh --check      # только проверить, есть ли новое
#
# Работает только для git-деплоя (клон в /opt/dsh-monitor).
set -eu

PREFIX="${PREFIX:-/opt/dsh-monitor}"
GIT="${GIT:-git}"
CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

die() { printf 'ошибка: %s\n' "$*" >&2; exit 1; }

[ -d "$PREFIX/.git" ] || die "$PREFIX не является git-репозиторием (ставьте с git-url)"

cd "$PREFIX"
"$GIT" fetch --quiet origin || die "не удалось получить данные с origin"

branch="$("$GIT" rev-parse --abbrev-ref HEAD)"
local_rev="$("$GIT" rev-parse HEAD)"
remote_rev="$("$GIT" rev-parse "origin/$branch")"

if [ "$local_rev" = "$remote_rev" ]; then
    printf 'уже актуально (%s)\n' "$(git rev-parse --short HEAD)"
    exit 0
fi

printf 'доступно обновление: %s → %s\n' \
    "$(git rev-parse --short HEAD)" "$("$GIT" rev-parse --short "origin/$branch")"

if [ "$CHECK_ONLY" = "1" ]; then
    "$GIT" log --oneline "HEAD..origin/$branch" | head -20
    exit 0
fi

"$GIT" pull --ff-only origin "$branch"

for unit in dsh-monitor-collector dsh-monitor-agent; do
    if systemctl list-unit-files "$unit.service" >/dev/null 2>&1 \
       && systemctl is-enabled "$unit.service" >/dev/null 2>&1; then
        systemctl restart "$unit.service"
        printf 'перезапущен %s\n' "$unit"
    fi
done

printf 'версия: %s\n' "$(git rev-parse --short HEAD)"
