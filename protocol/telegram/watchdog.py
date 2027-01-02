"""Сторож ботов: раз в несколько минут проверяет, что сервисы работают и
пишут журнал, и сообщает в Telegram об остановке и о восстановлении.

Переменные окружения:
  WATCH_UNITS     vi-arb,vi-arb-a7,...       сервисы systemd
  WATCH_JOURNALS  имя=путь,...               журнал, который должен расти
  WATCH_SILENT    3600                       сколько секунд тишины — тревога
  WATCH_STATE     /var/lib/vi-feed/watchdog.json
  WATCH_CHAT      куда писать (иначе TG_CHANNEL), TG_TOKEN из /etc/vi-tg.env
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from feed import Telegram, Printer, parse_journals  # noqa: E402


def unit_state(unit):
    r = subprocess.run(["systemctl", "is-active", unit],
                       capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def problems(units, journals, silent, now, state_of=unit_state,
             mtime=os.path.getmtime):
    """{ключ: текст} для всего, что сейчас не так."""
    out = {}
    for u in units:
        s = state_of(u)
        if s != "active":
            out[f"unit:{u}"] = f"сервис {u} не работает ({s})"
    for name, path in journals.items():
        try:
            age = now - mtime(path)
        except OSError:
            out[f"log:{name}"] = f"{name}: нет журнала {path}"
            continue
        if age > silent:
            out[f"log:{name}"] = (f"{name}: журнал молчит "
                                  f"{int(age // 60)} мин")
    return out


def check(units, journals, silent, state, sender, now, **kw):
    now_bad = problems(units, journals, silent, now, **kw)
    was = state.get("bad", {})
    new = [t for k, t in now_bad.items() if k not in was]
    fixed = [t for k, t in was.items() if k not in now_bad]
    if new:
        sender.send("🚨 Сторож ботов\n" + "\n".join("• " + t for t in new))
    if fixed:
        sender.send("✅ Сторож ботов: снова в порядке\n"
                    + "\n".join("• " + t for t in fixed))
    state["bad"] = now_bad
    return new, fixed


def main():
    env = os.environ
    units = [u for u in (env.get("WATCH_UNITS") or "").split(",") if u]
    journals = parse_journals(env.get("WATCH_JOURNALS") or "")
    silent = int(env.get("WATCH_SILENT") or 3600)
    path = env.get("WATCH_STATE") or "/var/lib/vi-feed/watchdog.json"
    if "--dry" in sys.argv:
        sender = Printer()
    else:
        sender = Telegram(env["TG_TOKEN"],
                          env.get("WATCH_CHAT") or env["TG_CHANNEL"])
    try:
        state = json.load(open(path))
    except (OSError, ValueError):
        state = {}
    check(units, journals, silent, state, sender, time.time())
    if "--dry" not in sys.argv:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)


if __name__ == "__main__":
    main()
