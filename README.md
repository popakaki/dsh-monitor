# dsh-monitor

Мониторинг парка Linux-серверов: агент на каждом хосте отправляет снимок состояния
на ваш коллектор, коллектор хранит историю и поднимает сайт с деталями по каждому
серверу и SSH-доступом по ключам.

Только стандартная библиотека Python 3.10+ — ни pip, ни сборки, ни бинарников.
Агент — один файл, коллектор — три.

```
   хост 1 ─┐
   хост 2 ─┼─ POST /ingest (JSON, gzip, Bearer) ─→ коллектор ─→ JSONL на диске
   хост N ─┘                                          │
                                                      ├─ GET /            сводка
                                                      ├─ GET /host/<h>    детали + история
                                                      ├─ GET /host/<h>/ssh консоль по ключу
                                                      └─ GET /keys        ключи + журнал
```

## Что собирает агент

| Блок | Данные | Источник |
|---|---|---|
| CPU | загрузка в % (дельта между опросами) | `/proc/stat` |
| Load | 1/5/15 мин, число процессов | `/proc/loadavg` |
| RAM | занято/всего, swap | `/proc/meminfo` |
| Диски | занято по точкам монтирования из конфига | `statvfs` |
| Сеть | rx/tx всего и бит/с | `/proc/net/dev` |
| Службы | состояние из списка + **все упавшие** | `systemctl` |
| Сайты | код ответа, задержка, наличие текста, **срок TLS** | HTTP(S)-проверки |
| Доступы | активные сессии, неудачные SSH за 24 ч | `who -u`, `journalctl -u ssh` |
| Хост | hostname, ОС, ядро, аптайм, версия агента | `/etc/os-release`, `/proc` |

Если коллектор недоступен, снимки копятся в `/var/lib/dsh-monitor/queue.jsonl`
(до 500 штук) и уходят при восстановлении связи.

## Установка

```sh
# на коллекторе
sudo sh install.sh collector
sudo nano /etc/dsh-monitor/collector.json     # задайте token

# на каждом наблюдаемом хосте
sudo sh install.sh agent
sudo nano /etc/dsh-monitor/agent.json         # url, token, что мониторить
```

### Установка одной командой (чистый Ubuntu/Debian)

```sh
curl -fsSL https://raw.githubusercontent.com/popakaki/dsh-monitor/main/deploy/bootstrap.sh \
  | sudo sh -s -- both
```

Скрипт сам: ставит git/python3, клонирует репозиторий в `/opt/dsh-monitor`,
поднимает коллектор (`127.0.0.1:8443`) и агент, генерирует токен, создаёт
пользователя `dsh-monitor-ops` с ключом и sudoers для кнопок restart/reboot,
регистрирует ключ в коллекторе и печатает токен.

Флаги: `collector`, `agent`, `both` (по умолчанию), `--dry-run`, `--self-test`,
`--no-actions`. Проверка пост-фактум: `sudo sh deploy/verify-remote.sh`.

### Публикация панели через nginx + TLS

Коллектор слушает только localhost, наружу его выставляет nginx с basic-auth:

```sh
sudo sh deploy/fix-nginx-and-vhost.sh   # vhost + починка пустых proxy_set_header
sudo certbot --nginx -d mon.example.com --non-interactive --agree-tos --redirect
```

Требования, на которых это ломается чаще всего:

* `listen` должен указывать **на конкретный адрес**, если так слушает основной
  nginx (`listen 192.168.1.100:443 ssl;`), иначе запрос уходит в чужой сокет;
* `htpasswd` — владелец `root:www-data`, права `0640`, иначе nginx отдаёт 500;
* `proxy_set_header Authorization "Bearer <token>";` избавляет от `?token=` в адресе.

### Установка из git одной командой

Код клонируется в `/opt/dsh-monitor`, конфиги в `/etc/dsh-monitor` при повторной
установке **не перезаписываются**:

```sh
# коллектор
sudo sh install.sh collector https://github.com/USER/dsh-monitor.git

# агент на каждом сервере
sudo sh install.sh agent https://github.com/USER/dsh-monitor.git
```

Без клонирования репозитория вручную (bootstrap через curl):

```sh
curl -fsSL https://raw.githubusercontent.com/USER/dsh-monitor/main/install.sh \
  | sudo sh -s -- agent https://github.com/USER/dsh-monitor.git
```

Обновление установленных хостов:

```sh
sudo sh /opt/dsh-monitor/update.sh --check   # что нового, без изменений
sudo sh /opt/dsh-monitor/update.sh           # git pull + перезапуск сервисов
```

Удаление (данные сохраняются, `--purge` удаляет и ключи с историей):

```sh
sudo sh /opt/dsh-monitor/uninstall.sh
sudo sh /opt/dsh-monitor/uninstall.sh --purge
```

### Автоматическое обновление из git

Ставится на каждом хосте вместе с сервисом (только для установки с `git-url`):
systemd-таймер `dsh-monitor-updater.timer` раз в 6 часов запускает
`updater.py --apply` **от root** — сетевой демон (коллектор с SSH-ключами) прав
на `systemctl restart` не имеет.

Обновление идёт **только на теги-релизы** (`v1.3.0`), не на каждый коммит в `main`.
Перед переключением — гейты, любой из которых отменяет обновление:

| Гейт | Зачем |
|---|---|
| рабочее дерево чистое | ваши локальные правки не будут перезаписаны |
| тег новее по semver | откат на старую версию не случится сам |
| `git verify-tag` (опция `require_signed_tags`) | подмена тега в origin не пройдёт |
| `py_compile` + `tests/smoke.py` в отдельном `git worktree` | сломанный релиз не доедет до сервисов |
| юнит `active` через 20 с после restart | если не поднялся — **автоматический откат** на предыдущую ревизию |

Журнал: `/var/lib/dsh-monitor/update.log` (JSON-строки: `available`, `updated`, `skip`, `failed`, `rolled_back`).

```sh
python3 /opt/dsh-monitor/updater.py --check      # exit 10 = есть новый релиз
python3 /opt/dsh-monitor/updater.py --apply      # обновить и перезапустить сервисы
python3 /opt/dsh-monitor/updater.py --status     # текущий тег и коммит
systemctl list-timers dsh-monitor-updater.timer
journalctl -u dsh-monitor-updater -n 20
```

Выключить или сменить политику:

```sh
systemctl disable --now dsh-monitor-updater.timer     # выключить совсем
# /etc/dsh-monitor/updater.json
#   "channel": "branch", "branch": "main"   — обновляться до последнего коммита
#   "require_signed_tags": true             — только подписанные теги
#   "units": ["dsh-monitor-collector"]      — что перезапускать
```

Ручное обновление (`update.sh`) остаётся: оно тянет ветку, а updater — теги.

### Метрики для Prometheus

`GET /metrics` с токеном отдаёт exposition: `dsh_monitor_age_seconds`,
`dsh_monitor_up`, `dsh_monitor_cpu_pct`, `dsh_monitor_mem_pct`,
`dsh_monitor_disk_pct{mount}`, `dsh_monitor_services_failed`,
`dsh_monitor_web_ok{url}`, `dsh_monitor_web_ms{url}`, `dsh_monitor_tls_days{url}`,
`dsh_monitor_ssh_failed_24h`.

```yaml
scrape_configs:
  - job_name: dsh-monitor
    authorization:
      credentials: ТОКЕН
    static_configs:
      - targets: ["mon.internal:8443"]
```

Проверка агента без отправки:

```sh
python3 /opt/dsh-monitor/agent/agent.py --config /etc/dsh-monitor/agent.json --dry-run
```

## Сайт

* `/` — таблица хостов: CPU/RAM/диск, упавшие службы, битые сайты, сессии, SSH-fail, свежесть данных; просроченные хосты краснеют.
* `/host/<имя>` — детальная страница: карточки, SVG-графики CPU и RAM за 24 ч, службы, проверки сайтов, диски, активные сессии, состояние SSH-ключа.
* `/host/<имя>/ssh` — выполнение команд по SSH с ключом хоста, вывод и код возврата.
* `/keys` — реестр ключей (хост, пользователь, адрес, порт) и последние записи журнала.

## SSH-доступ и безопасность

Ключи живут **только на коллекторе**: `data/keys/<host>.key`, права `0600`,
в браузер никогда не отдаются. Команда выполняется как
`ssh -i <key> -o BatchMode=yes -o StrictHostKeyChecking=accept-new user@host -- sh -lc '<команда>'`.
Пароли и интерактив запрещены (BatchMode), поэтому запрос ввода не подвесит сервис.
Каждая команда пишется в `data/audit.jsonl`.

Это осознанно **не** полноценный терминал: без tty, `vim`/`htop`/`top` работать не
будут, вывод команды ограничен 64 КБ. Для интерактивного шелла в браузере нужен
отдельный компонент (`ttyd`, `gotty`, `sshpiper`) либо второй этап разработки с
WebSocket и xterm.js.

Обязательный минимум перед публикацией наружу:

1. **Не выставляйте коллектор в интернет напрямую.** Только VPN (WireGuard) или
   reverse-proxy с нормальной аутентификацией (OAuth2-proxy, Authelia) перед ним.
2. Слушайте `127.0.0.1` (`"bind": "127.0.0.1"`) и проксируйте локально.
3. Токен — 32+ случайных байта, один на коллектор; меняйте при утечке. Токен в URL
   (`?token=`) нужен только для первого захода — дальше используется HttpOnly-cookie.
4. Учётная запись в ssh-ключе — **не root**, а отдельный пользователь с `sudo` по
   необходимости; в `authorized_keys` можно ограничить команды (`command="..."`) и
   отключить port-forwarding (`no-port-forwarding,no-agent-forwarding`).
5. Включайте SSH-консоль только тем, кому доверяете журнал: сейчас авторизация одна
   (владелец токена), ролей нет.

## Управление с сайта: службы и перезагрузка

На странице хоста есть кнопки `restart/stop/start` у каждой службы и
«Перезагрузить хост». Это **white-list**, а не произвольный shell:

| Защита | Что делает |
|---|---|
| Только 4 действия | `service.restart`, `service.start`, `service.stop`, `host.reboot`; свободные команды — в отдельной SSH-консоли со своим аудитом |
| Подтверждение именем хоста | в диалоге надо ввести имя хоста; сервер сверяет `confirm` с целью (отсекает и случайный клик, и CSRF) |
| Валидация юнита | `^[A-Za-z0-9][A-Za-z0-9@._:-]{0,120}$` — `nginx; rm -rf /` отклоняется до формирования команды |
| Кулдаун | службы 60 с, перезагрузка 300 с от повторов |
| Проверка результата | для служб читается `systemctl is-active`; `ok: true` = служба действительно поднялась |
| Аудит | `action.*` и `ssh.run` в `audit.jsonl`, видно на странице «Журнал» |
| Без root-ключа | на цели достаточно обычного пользователя + `/etc/sudoers.d/dsh-monitor` (сниппет печатается на странице ключей) |

Перезагрузка особенная: `systemctl reboot` обрывает SSH-сессию, поэтому код 255
без `permission denied` считается успешно принятой командой. Факт перезагрузки
подтверждает мониторинг — хост пропадает и возвращается с новым `boot_id`.
Если на хосте есть активные сессии, ответ содержит предупреждение.

Sudoers на целевом хосте (права `0440`, владелец root):

```sudoers
dsh-monitor-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart *
dsh-monitor-ops ALL=(root) NOPASSWD: /usr/bin/systemctl start *
dsh-monitor-ops ALL=(root) NOPASSWD: /usr/bin/systemctl stop *
dsh-monitor-ops ALL=(root) NOPASSWD: /bin/systemctl reboot, /usr/bin/systemctl reboot
```

Для минимальных прав перечислите конкретные юниты вместо `*` (пример есть на
странице «SSH-ключи»). Проверка: `sudo -n systemctl restart nginx`.

## Терминал в браузере (PTY)

`/host/<h>/term` — настоящий терминал, а не консоль команд: сервер открывает
`pty.openpty()`, ставит `TIOCSWINSZ` по размеру окна и гоняет байты через
WebSocket. Поэтому работают `vim`, `htop`, `less`, цвета и полноэкранные TUI.
Для удалённого хоста запускается `ssh -tt` с ключом из реестра коллектора, для
самого коллектора — `$SHELL -l`.

xterm.js лежит в репозитории (`collector/assets`), внешние CDN не нужны.
В `audit.jsonl` попадает только факт сессии (хост, размер, код возврата,
длительность) — нажатия не логируются.

Для nginx обязательны заголовки апгрейда, иначе WebSocket не поднимется:

```nginx
proxy_http_version 1.1;
proxy_set_header Upgrade $http_upgrade;
proxy_set_header Connection "upgrade";
proxy_read_timeout 3600s;
```

## Анализ занятого места

На странице хоста — раздел «Анализ занятого места»: дерево каталогов с полосками
доли, крупнейшие файлы, docker system df и размер журнала.

Агент делает это редко (по умолчанию раз в 6 часов) и кеширует результат:

```json
"disk_analysis": {
  "enabled": true, "interval_hours": 6, "use_sudo": false,
  "paths": ["/", "/var", "/home", "/opt"], "top": 12,
  "largest_files": true, "largest_threshold": "200M", "largest_count": 10
}
```

Без root часть каталогов нечитаема (/var/lib/docker, /root, чужие /home) —
в ответе будет partial: true, и страница это покажет. Чтобы видеть всё, включите
use_sudo и добавьте узкий sudoers только на чтение:

```sudoers
dsh-monitor ALL=(root) NOPASSWD: /usr/bin/du, /usr/bin/find, /usr/bin/journalctl
```

JSON-версия блока: GET /api/hosts/<host>/disk.

## API
| Метод | Путь | Назначение |
|---|---|---|
| POST | `/ingest` | приём снимка (Bearer) |
| GET | `/api/hosts` | последний снимок каждого хоста |
| GET | `/api/hosts/<h>` | последний снимок хоста целиком |
| GET | `/api/hosts/<h>/history?hours=24` | история |
| GET | `/api/keys` | реестр ключей (без приватной части) |
| POST | `/api/keys` | `{host, user, port, address, key}` |
| DELETE | `/api/keys/<h>` | удалить ключ |
| POST | `/api/ssh/<h>/run` | `{command}` → `{ok, code, stdout, stderr, ms}` |
| POST | `/api/actions/<h>/run` | `{action, unit?, confirm}` → white-list действие |
| GET | `/api/audit?limit=50` | журнал SSH |
| GET | `/healthz` | живость |

## Схема снимка

```json
{
  "schema": 1, "sent_at": "2026-11-28T08:47:17+00:00", "received_at": "...",
  "host":  {"hostname": "web1", "kernel": "6.8.0", "os": "Ubuntu 24.04", "arch": "x86_64",
            "uptime_s": 86400, "agent_version": "1.0.0"},
  "cpu":   {"used_pct": 23.4, "cores": 4},
  "load":  {"1m": 0.5, "5m": 0.4, "15m": 0.3},
  "memory":{"total_bytes": 0, "used_bytes": 0, "used_pct": 37.5, "swap_used_pct": 0.0},
  "disks": [{"mount": "/", "total_bytes": 0, "used_bytes": 0, "used_pct": 40.0}],
  "network":{"rx_bytes": 0, "tx_bytes": 0, "rx_bps": 1200, "tx_bps": 800},
  "services":{"total": 2, "failed": 1,
              "items": [{"name": "nginx.service", "active": "active", "sub": "running", "restarts": 0}]},
  "web":   [{"url": "https://example.com", "ok": true, "status": 200, "ms": 120,
             "error": "", "tls_days": 60}],
  "access":{"active": [{"user": "root", "tty": "pts/0", "from": "1.2.3.4", "since": "10:00"}],
            "active_count": 1, "failed_24h": 7},
  "tags": ["prod"]
}
```

## Ограничения текущей версии

* Нет алертов (порогов и уведомлений) — только данные, просмотр и метрики для Prometheus.
* Нет авторизации по пользователям: один токен на коллектор.
* Нет приёма `/proc/diskstats`, conntrack, SMART-состояния диска.
* История — JSONL по дням с ротацией `keep_days`; для парков 500+ хостов нужен SQLite/Postgres.
* SSH-консоль без tty и без стриминга вывода.

## Проверено

```
tests/smoke.py        14/14   снимок, host_id, валидация конфига, ssh-команда
tests/http_shield.py  16/16   401 без токена, cookie, /metrics, обход путей,
                              чужой Origin → 403, text/plain → 415, schema≠1 → 400,
                              429 после перебора, верный токен не блокируется,
                              приём снимка и появление хоста в /api/hosts
```

CI (`.github/workflows/ci.yml`) на python 3.10 и 3.12 дополнительно поднимает
коллектор и прогоняет агент на настоящем `/proc` — снимок должен дойти с
`host_id` и успешной веб-проверкой.
