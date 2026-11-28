#!/usr/bin/env python3
"""HTML-страницы коллектора: сводка, детали хоста, SSH-консоль, ключи.

Стиль один на всё: тёмная тема, минимальный CSS, никаких внешних CDN.
"""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone

CSS = """
 body{font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;background:#0f1115;color:#e6e6e6;margin:0;padding:24px}
 a{color:#7fb4ff;text-decoration:none} a:hover{text-decoration:underline}
 h1{font-size:19px;margin:0 0 4px} h2{font-size:15px;margin:26px 0 8px;color:#aab2c5}
 small,.muted{color:#8b93a7}
 table{border-collapse:collapse;width:100%;margin-top:6px}
 th,td{padding:6px 10px;text-align:left;border-bottom:1px solid #23262e;vertical-align:top}
 th{color:#8b93a7;font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
 tr.fail td{color:#ff9b7a} .ok{color:#5fd39a} .warn{color:#ffcc66}
 .cards{display:flex;gap:12px;flex-wrap:wrap;margin-top:14px}
 .card{background:#161a21;border:1px solid #23262e;border-radius:10px;padding:12px 16px;min-width:140px}
 .card b{display:block;font-size:22px;margin-top:2px}
 .nav{display:flex;gap:16px;margin:14px 0 0;font-size:13px}
 pre{background:#11141a;border:1px solid #23262e;border-radius:10px;padding:12px;overflow:auto;
     max-height:420px;white-space:pre-wrap;word-break:break-word}
 textarea,input{background:#11141a;border:1px solid #2b3040;color:#e6e6e6;border-radius:8px;padding:8px;font:13px ui-monospace,monospace;width:100%;box-sizing:border-box}
 button{background:#2a4a80;color:#fff;border:0;border-radius:8px;padding:8px 16px;font-size:13px;cursor:pointer;margin-top:8px}
 button.danger{background:#6d2a2a}
 button.mini{background:#243247;padding:3px 9px;font-size:11px;margin:0 2px 0 0}
 .tag{display:inline-block;background:#1d2430;border:1px solid #2b3040;border-radius:6px;padding:1px 7px;font-size:11px;margin-left:6px}
"""


def esc(value) -> str:
    return html.escape("" if value is None else str(value))


def age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} с назад"
    if seconds < 5400:
        return f"{seconds // 60} мин назад"
    if seconds < 172800:
        return f"{seconds // 3600} ч назад"
    return f"{seconds // 86400} дн назад"


def page(title: str, body: str, refresh: int | None = None) -> str:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<title>{esc(title)}</title><style>{CSS}</style>{meta}</head><body>
{body}
</body></html>"""


def sparkline(values: list[float], width: int = 260, height: int = 44) -> str:
    """Инлайновый SVG-график без JS: значения 0..100."""
    if not values:
        return '<span class="muted">нет истории</span>'
    values = values[-120:]
    step = width / max(1, len(values) - 1)
    points = " ".join(
        f"{i * step:.1f},{height - (max(0.0, min(100.0, v)) / 100 * (height - 4)) - 2:.1f}"
        for i, v in enumerate(values)
    )
    return (f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            f'style="background:#11141a;border:1px solid #23262e;border-radius:8px">'
            f'<polyline fill="none" stroke="#7fb4ff" stroke-width="1.5" points="{points}"/></svg>')


def summary_rows(hosts: list[dict], stale_seconds: float) -> str:
    rows = []
    for item in hosts:
        snap = item["snapshot"]
        stamp = snap.get("received_at") or snap.get("sent_at")
        try:
            when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            seconds = (datetime.now(timezone.utc) - when).total_seconds()
        except ValueError:
            seconds = 1e9
        state = "stale" if seconds > stale_seconds else "ok"
        access = snap.get("access") or {}
        web = snap.get("web") or []
        disk = max([d.get("used_pct", 0) for d in snap.get("disks") or [{"used_pct": 0}]])
        rows.append(
            f"<tr class='{state}'><td><a href='/host/{esc(item['host'])}'>{esc(item['host'])}</a></td>"
            f"<td>{(snap.get('cpu') or {}).get('used_pct', 0)}%</td>"
            f"<td>{(snap.get('memory') or {}).get('used_pct', 0)}%</td>"
            f"<td>{disk}%</td><td>{(snap.get('services') or {}).get('failed', 0)}</td>"
            f"<td>{sum(1 for w in web if not w.get('ok'))}/{len(web)}</td>"
            f"<td>{access.get('active_count', 0)}</td><td>{access.get('failed_24h', 0)}</td>"
            f"<td class='muted'>{age(seconds)}</td></tr>"
        )
    return "\n".join(rows) or "<tr><td colspan='9' class='muted'>пока нет данных</td></tr>"


def summary_page(hosts: list[dict], stale_seconds: float, refresh: int) -> str:
    body = f"""
<h1>dsh-monitor · сводка</h1>
<small>обновление каждые {refresh} с · {esc(datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ'))}</small>
<div class="nav"><a href="/keys">SSH-ключи</a><a href="/metrics">Метрики (Prometheus)</a></div>
<table><thead><tr><th>хост</th><th>CPU</th><th>RAM</th><th>диск</th><th>упало</th>
<th>сайты</th><th>сессии</th><th>SSH-fail</th><th>данные</th></tr></thead>
<tbody>{summary_rows(hosts, stale_seconds)}</tbody></table>"""
    return page("dsh-monitor", body, refresh=refresh)


def svc_buttons(unit) -> str:
    """Кнопки управления одним юнитом. Юнит приходит из снимка и уже прошёл safe_host."""
    if not unit:
        return ""
    name = esc(unit)
    return (f"<button class='mini' onclick=\"act('service.restart','{name}')\">restart</button> "
            f"<button class='mini' onclick=\"act('service.stop','{name}')\">stop</button> "
            f"<button class='mini' onclick=\"act('service.start','{name}')\">start</button>")


def host_page(host: str, snap: dict, samples: list[dict], has_key: bool, key_info: dict | None) -> str:
    host_meta = snap.get("host") or {}
    cpu = snap.get("cpu") or {}
    mem = snap.get("memory") or {}
    load = snap.get("load") or {}
    net = snap.get("network") or {}
    services = snap.get("services") or {}
    web = snap.get("web") or []
    access = snap.get("access") or {}
    disks = snap.get("disks") or []

    cpu_hist = [float((s.get("cpu") or {}).get("used_pct") or 0) for s in samples]
    mem_hist = [float((s.get("memory") or {}).get("used_pct") or 0) for s in samples]

    disk_rows = "".join(
        f"<tr><td>{esc(d.get('mount'))}</td><td>{d.get('used_pct')}%</td>"
        f"<td>{d.get('used_bytes', 0) / 2**30:.1f} / {d.get('total_bytes', 0) / 2**30:.1f} ГБ</td></tr>"
        for d in disks
    ) or "<tr><td colspan='3' class='muted'>нет данных</td></tr>"

    svc_rows = "".join(
        f"<tr class='{'' if s.get('active') == 'active' else 'fail'}'><td>{esc(s.get('name'))}</td>"
        f"<td>{esc(s.get('active'))}</td><td>{esc(s.get('sub'))}</td><td>{s.get('restarts', 0)}</td>"
        f"<td>{svc_buttons(s.get('name'))}</td></tr>"
        for s in services.get("items", [])
    ) or "<tr><td colspan='5' class='muted'>нет служб в конфиге</td></tr>"

    web_rows = "".join(
        f"<tr class='{'' if w.get('ok') else 'fail'}'><td>{esc(w.get('url'))}</td><td>{w.get('status')}</td>"
        f"<td>{w.get('ms')} мс</td>"
        f"<td>{'' if w.get('tls_days') is None else str(w.get('tls_days')) + ' дн'}</td>"
        f"<td>{esc(w.get('error'))}</td></tr>"
        for w in web
    ) or "<tr><td colspan='5' class='muted'>нет проверок сайтов</td></tr>"

    sess_rows = "".join(
        f"<tr><td>{esc(s.get('user'))}</td><td>{esc(s.get('tty'))}</td><td>{esc(s.get('from'))}</td>"
        f"<td class='muted'>{esc(s.get('since'))}</td></tr>"
        for s in access.get("active", [])
    ) or "<tr><td colspan='4' class='muted'>нет активных сессий</td></tr>"

    tags = "".join(f"<span class='tag'>{esc(t)}</span>" for t in snap.get("tags") or [])
    conflict = ""
    if isinstance(snap.get("id_conflict"), dict):
        conflict = (f"<p class='warn'>Внимание: hostname переиспользован — machine-id сменился "
                    f"({esc(snap['id_conflict'].get('was'))} → {esc(snap['id_conflict'].get('now'))}). "
                    f"История в этом каталоге смешана; переименуйте новую машину.</p>")
    host_id = str(snap.get("host_id") or "")[:12]
    uptime_days = (host_meta.get("uptime_s") or 0) / 86400
    ssh_block = (
        f"<a href='/host/{esc(host)}/term'>Открыть терминал (PTY)</a> · "
        f"<a href='/host/{esc(host)}/ssh'>Консоль команд</a> "
        f"<span class='muted'>(ключ: {esc((key_info or {}).get('user'))}@"
        f"{esc((key_info or {}).get('address'))}:{esc((key_info or {}).get('port'))})</span>"
        if has_key else
        f"<span class='warn'>SSH-ключ для хоста не заведён</span> — <a href='/keys'>добавить</a>"
    )

    body = f"""
<h1>{esc(host)} {tags}</h1>
<small>{esc(host_meta.get('os'))} · ядро {esc(host_meta.get('kernel'))} · {esc(host_meta.get('arch'))}
 · аптайм {uptime_days:.1f} дн · агент {esc(host_meta.get('agent_version'))}
 · machine-id <code>{esc(host_id)}…</code></small>
{conflict}
<div class="nav"><a href="/">← сводка</a><a href="/keys">ключи</a><a href="/metrics">метрики</a></div>

<div class="cards">
 <div class="card">CPU<b>{cpu.get('used_pct', 0)}%</b><small>{cpu.get('cores', 0)} ядер</small></div>
 <div class="card">RAM<b>{mem.get('used_pct', 0)}%</b><small>swap {mem.get('swap_used_pct', 0)}%</small></div>
 <div class="card">Load<b>{load.get('1m')}</b><small>{load.get('5m')} / {load.get('15m')}</small></div>
 <div class="card">Сеть<b>{net.get('rx_bps', 0) / 1024:.0f} КБ/с</b><small>tx {net.get('tx_bps', 0) / 1024:.0f} КБ/с</small></div>
 <div class="card">Упало служб<b class="{'fail' if services.get('failed') else 'ok'}">{services.get('failed', 0)}</b><small>всего {services.get('total', 0)}</small></div>
 <div class="card">SSH-fail 24ч<b class="{'warn' if access.get('failed_24h') else 'ok'}">{access.get('failed_24h', 0)}</b><small>сессий {access.get('active_count', 0)}</small></div>
</div>

<h2>Управление</h2>
<p class="muted">Действия идут по SSH с ключом хоста и требуют sudoers на цели
(готовый сниппет — на странице <a href="/keys">ключей</a>). Каждое действие
подтверждается вводом имени хоста и пишется в аудит.</p>
<button class="danger" onclick="act('host.reboot')">Перезагрузить хост</button>
<pre id="actout">—</pre>

<h2>История (последние {len(samples)} снимков)</h2>
<div class="cards">
 <div class="card">CPU{sparkline(cpu_hist)}</div>
 <div class="card">RAM{sparkline(mem_hist)}</div>
</div>

<h2>SSH</h2>
<p>{ssh_block}</p>

<h2>Службы</h2>
<table><thead><tr><th>служба</th><th>активна</th><th>состояние</th><th>перезапусков</th><th>действия</th></tr></thead>
<tbody>{svc_rows}</tbody></table>

<h2>Сайты</h2>
<table><thead><tr><th>URL</th><th>код</th><th>задержка</th><th>TLS</th><th>ошибка</th></tr></thead>
<tbody>{web_rows}</tbody></table>

<h2>Диски</h2>
<table><thead><tr><th>точка</th><th>занято</th><th>объём</th></tr></thead><tbody>{disk_rows}</tbody></table>

{disk_section(snap)}

<h2>Доступы</h2>
<table><thead><tr><th>пользователь</th><th>терминал</th><th>откуда</th><th>с</th></tr></thead>
<tbody>{sess_rows}</tbody></table>

<script>
const HOST = '{esc(host)}';
async function act(action, unit) {{
  const label = action + (unit ? ' ' + unit : '');
  const typed = prompt('Подтвердите: введите имя хоста\\n\\n' + label + ' на ' + HOST);
  if (typed !== HOST) {{ return; }}
  const out = document.getElementById('actout');
  out.textContent = 'выполняется…';
  try {{
    const res = await fetch('/api/actions/' + encodeURIComponent(HOST) + '/run', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{action: action, unit: unit || null, confirm: HOST}})
    }});
    const data = await res.json();
    out.textContent = (data.ok ? 'готово: ' : 'отказ: ')
      + (data.note || data.error || data.state || '')
      + '\\n\\n' + JSON.stringify(data, null, 1);
  }} catch (e) {{
    out.textContent = 'ошибка запроса: ' + e;
  }}
}}
</script>
"""
    return page(f"{host} · dsh-monitor", body, refresh=30)


def ssh_page(host: str, key_info: dict | None) -> str:
    target = (f"{key_info.get('user')}@{key_info.get('address')}:{key_info.get('port')}"
              if key_info else "ключ не заведён")
    body = f"""
<h1>SSH · {esc(host)}</h1>
<small>{esc(target)} · каждая команда пишется в audit.jsonl</small>
<div class="nav"><a href="/host/{esc(host)}">← детали хоста</a><a href="/">сводка</a></div>
<h2>Команда</h2>
<textarea id="cmd" rows="4" placeholder="systemctl status nginx --no-pager">uptime; df -h /</textarea>
<button onclick="run()">Выполнить</button>
<small class="muted">Ctrl+Enter — тоже выполнить. Команда идёт через ssh с ключом на коллекторе,
в браузер ключ не попадает. Это не интерактивный шелл: без tty, поэтому vim/htop не работают.</small>
<h2>Вывод</h2>
<pre id="out">—</pre>
<script>
async function run() {{
  const out = document.getElementById('out');
  const cmd = document.getElementById('cmd').value.trim();
  if (!cmd) return;
  out.textContent = 'выполняется…';
  try {{
    const res = await fetch('/api/ssh/{esc(host)}/run', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{ command: cmd }})
    }});
    const data = await res.json();
    out.textContent = (data.stdout || '') + (data.stderr ? '\\n[stderr]\\n' + data.stderr : '')
      + '\\n[код ' + data.code + ', ' + data.ms + ' мс]';
  }} catch (e) {{
    out.textContent = 'ошибка запроса: ' + e;
  }}
}}
document.getElementById('cmd').addEventListener('keydown', (e) => {{
  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) run();
}});
</script>"""
    return page(f"SSH {host}", body)


def human_bytes(value) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "—"
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if size < 1024 or unit == "ТБ":
            return f"{size:.1f} {unit}" if unit != "Б" else f"{int(size)} Б"
        size /= 1024
    return "—"


def bar(value: float, maximum: float, width: int = 180) -> str:
    share = 0 if maximum <= 0 else min(100.0, value / maximum * 100)
    return (f'<span style="display:inline-block;height:8px;width:{int(share * width / 100)}px;'
            f'background:#3f7ad1;border-radius:4px;vertical-align:middle;'
            f'margin-right:8px"></span>')


def disk_section(snap: dict) -> str:
    """Раздел «Анализ занятого места» из disk_analysis в снимке."""
    analysis = snap.get("disk_analysis")
    if not isinstance(analysis, dict):
        return ("<h2>Анализ занятого места</h2><p class='muted'>агент ещё не присылал разбивку: "
                "включите <code>disk_analysis.enabled</code> и дождитесь цикла</p>")

    rows = []
    for path, entries in (analysis.get("paths") or {}).items():
        if not entries:
            rows.append(f"<tr class='fail'><td>{esc(path)}</td><td colspan='2'>"
                        f"нет доступа (нужен <code>use_sudo</code> и sudoers для du)</td></tr>")
            continue
        header = entries[0]["bytes"] or 1
        rows.append(f"<tr><td><b>{esc(path)}</b></td><td colspan='2' class='muted'>"
                    f"всего {human_bytes(header)}</td></tr>")
        for entry in entries:
            name = entry["path"].replace(path.rstrip("/") + "/", "") or entry["path"]
            if name == path:
                continue
            rows.append(
                f"<tr><td>&nbsp;&nbsp;{esc(name)}</td>"
                f"<td class='muted'>{human_bytes(entry['bytes'])}</td>"
                f"<td>{bar(entry['bytes'], header)}</td></tr>"
            )

    files = "".join(
        f"<tr><td>{esc(f['path'])}</td><td class='muted'>{human_bytes(f['bytes'])}</td></tr>"
        for f in analysis.get("largest_files") or []
    ) or "<tr><td colspan='2' class='muted'>крупных файлов не найдено</td></tr>"

    docker_rows = "".join(
        f"<tr><td>{esc(d.get('type'))}</td><td>{esc(d.get('size'))}</td>"
        f"<td class='muted'>{esc(d.get('reclaimable'))}</td></tr>"
        for d in analysis.get("docker") or []
    )
    docker_block = ""
    if docker_rows:
        docker_block = ("<h2>Docker</h2><table><thead><tr><th>тип</th><th>занято</th>"
                        "<th>можно освободить</th></tr></thead><tbody>" + docker_rows + "</tbody></table>")

    partial = ("<p class='warn'>Часть каталогов не прочитана: агент работает не от root. "
               "Включите <code>disk_analysis.use_sudo</code> и добавьте sudoers для "
               "<code>du</code>/<code>find</code>/<code>journalctl</code>.</p>"
               if analysis.get("partial") else "")

    journal = analysis.get("journal_bytes")
    journal_line = (f"<p class='muted'>Журнал systemd: <b>{human_bytes(journal)}</b> "
                    f"(лечится <code>SystemMaxUse=500M</code> + <code>journalctl --vacuum-size=500M</code>)</p>"
                    if journal else "")

    return f"""
<h2>Анализ занятого места</h2>
<small class="muted">снято {esc(analysis.get('at'))} ·
 {'от root' if analysis.get('use_sudo') else 'без root (частично)'}</small>
{partial}{journal_line}
<table><thead><tr><th>каталог</th><th>размер</th><th></th></tr></thead><tbody>{''.join(rows)}</tbody></table>
<h2>Крупнейшие файлы</h2>
<table><thead><tr><th>файл</th><th>размер</th></tr></thead><tbody>{files}</tbody></table>
{docker_block}"""


def terminal_page(host: str) -> str:
    """Настоящий терминал: xterm.js (лежит локально) + WebSocket + PTY на сервере."""
    body = f"""
<h1>Терминал · {esc(host)}</h1>
<small>PTY через WebSocket · в audit.jsonl пишется только факт сессии, не нажатия</small>
<div class="nav"><a href="/host/{esc(host)}">← детали хоста</a><a href="/">сводка</a><a href="/keys">ключи</a></div>
<div id="term" style="height:72vh;margin-top:14px;border:1px solid #23262e;border-radius:10px;
 padding:6px;background:#0b0d11"></div>
<script src="/assets/xterm.js"></script>
<script src="/assets/addon-fit.js"></script>
<script>
const HOST = '{esc(host)}';
const term = new Terminal({{
  cursorBlink: true,
  fontFamily: 'ui-monospace, SFMono-Regular, Consolas, monospace',
  fontSize: 13,
  scrollback: 5000,
  theme: {{ background: '#0b0d11', foreground: '#e6e6e6', cursor: '#7fb4ff' }}
}});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(document.getElementById('term'));
fit.fit();

const proto = location.protocol === 'https:' ? 'wss' : 'ws';
const sock = new WebSocket(proto + '://' + location.host + '/term/' + encodeURIComponent(HOST) + '/ws');
sock.binaryType = 'arraybuffer';

function sendResize() {{
  if (sock.readyState === 1) sock.send(JSON.stringify({{t: 'resize', c: term.cols, r: term.rows}}));
}}

sock.onopen = () => {{ sendResize(); term.focus(); }};
sock.onmessage = (ev) => {{
  if (typeof ev.data === 'string') {{
    try {{
      const m = JSON.parse(ev.data);
      if (m.t === 'error') term.write('\\r\\n[!] ' + m.message + '\\r\\n');
      if (m.t === 'exit') term.write('\\r\\n[сессия завершена, код ' + m.code + ']\\r\\n');
    }} catch (e) {{}}
    return;
  }}
  term.write(new Uint8Array(ev.data));
}};
sock.onclose = () => term.write('\\r\\n[соединение закрыто]\\r\\n');
sock.onerror = () => term.write('\\r\\n[ошибка соединения]\\r\\n');

term.onData((data) => {{
  if (sock.readyState === 1) sock.send(new TextEncoder().encode(data));
}});
window.addEventListener('resize', () => {{ fit.fit(); sendResize(); }});
</script>"""
    return page(f"Терминал · {host}", body)


def keys_page(registry: dict, sudoers: str = "") -> str:
    rows = "".join(
        f"<tr><td>{esc(name)}</td><td>{esc(info.get('user'))}</td><td>{esc(info.get('address'))}</td>"
        f"<td>{esc(info.get('port'))}</td><td class='muted'>{esc(info.get('added_at'))}</td>"
        f"<td><button class='danger' onclick=\"del('{esc(name)}')\">удалить</button></td></tr>"
        for name, info in sorted(registry.items())
    ) or "<tr><td colspan='6' class='muted'>ключей пока нет</td></tr>"
    body = f"""
<h1>SSH-ключи</h1>
<small>Приватные ключи хранятся на коллекторе с правами 0600 и никогда не отдаются в браузер.</small>
<div class="nav"><a href="/">← сводка</a></div>
<table><thead><tr><th>хост</th><th>пользователь</th><th>адрес</th><th>порт</th><th>добавлен</th><th></th></tr></thead>
<tbody>{rows}</tbody></table>

<h2>Добавить ключ</h2>
<p><small class="muted">Публичную часть ключа положите в ~/.ssh/authorized_keys на целевом сервере:
<code>ssh-keygen -t ed25519 -f ./host.key -N ""</code>, затем вставьте сюда содержимое <code>host.key</code>.</small></p>
<input id="host" placeholder="имя хоста как в мониторинге (например web1)">
<input id="addr" placeholder="адрес (IP или DNS), по умолчанию = имя хоста">
<input id="user" placeholder="пользователь, по умолчанию root" value="root">
<input id="port" placeholder="порт, по умолчанию 22" value="22">
<textarea id="key" rows="7" placeholder="-----BEGIN OPENSSH PRIVATE KEY----- ..."></textarea>
<button onclick="add()">Сохранить ключ</button>
<h2>Журнал</h2>
<pre id="audit">—</pre>

<h2>Права на целевом хосте (sudoers)</h2>
<p><small class="muted">Чтобы кнопки restart/reboot работали, положите это в
<code>/etc/sudoers.d/dsh-monitor</code> на сервере (права 0440). Ключ не должен быть root —
достаточно обычного пользователя с этими NOPASSWD-правилами.</small></p>
<pre>{esc(sudoers) or '—'}</pre>
<script>
async function add() {{
  const payload = {{
    host: document.getElementById('host').value.trim(),
    address: document.getElementById('addr').value.trim(),
    user: document.getElementById('user').value.trim() || 'root',
    port: Number(document.getElementById('port').value || 22),
    key: document.getElementById('key').value
  }};
  const res = await fetch('/api/keys', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(payload)}});
  const data = await res.json();
  if (data.ok) location.reload(); else alert(data.error || 'не удалось сохранить');
}}
async function del(host) {{
  if (!confirm('Удалить ключ для ' + host + '?')) return;
  await fetch('/api/keys/' + encodeURIComponent(host), {{method: 'DELETE'}});
  location.reload();
}}
fetch('/api/audit?limit=20').then(r => r.json()).then(d => {{
  document.getElementById('audit').textContent = (d.events || []).map(e =>
    e.at + '  ' + e.event + '  ' + (e.host || '') + '  ' + (e.command || '') + '  → ' + (e.code ?? '')).join('\\n') || 'пусто';
}}).catch(() => {{}});
</script>"""
    return page("SSH-ключи · dsh-monitor", body)


def json_pretty(data) -> str:
    return esc(json.dumps(data, ensure_ascii=False, indent=1))
