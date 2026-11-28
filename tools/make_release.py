"""Собирает JSON релиза из CHANGELOG (локальная утилита, не входит в приложение)."""

import io
import json
import sys

changelog, tag, name, out = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
text = io.open(changelog, encoding="utf-8").read()
start = text.index("## " + tag.lstrip("v") + " ")
# заголовок вида "## 1.6.3 — 2026-11-29", берём до следующего "## "
rest = text[start + 3:]
nxt = rest.find("\n## ")
section = rest[: nxt if nxt > 0 else len(rest)].strip()
body = ("Настоящий PTY-терминал в вебе (xterm.js из репозитория, WebSocket на stdlib), "
        "проверки сайтов с ожидаемым 4xx и стабильные тесты на Windows и Linux.\n\n"
        "```\n" + section + "\n```")
json.dump({"tag_name": tag, "name": name, "body": body, "draft": False, "prerelease": False},
          io.open(out, "w", encoding="utf-8"), ensure_ascii=False)
print("release payload:", out, len(body), "символов")
