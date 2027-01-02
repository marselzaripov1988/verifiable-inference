"""Сторож ботов: раз в несколько минут проверяет, что сервисы работают и
пишут журнал, и сообщает в Telegram об остановке и о восстановлении.

Переменные окружения:
  WATCH_UNITS     vi-arb,vi-arb-a7,...       сервисы systemd
  WATCH_JOURNALS  имя=путь,...               журнал, который должен расти
  WATCH_SILENT    3600                       сколько секунд тишины — тревога
  WATCH_STATE     /var/lib/vi-feed/watchdog.json
  WATCH_ENV       файл бота с TG_TOKEN и ADMINS (как tg_env у ботов кругов):
                  тревоги уходят админам в личный чат, не в канал
"""
import json
import re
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


class Many:
    def __init__(self, senders): self.senders = senders

    def send(self, text):
        for s in self.senders:
            try:
                s.send(text)
            except Exception as e:      # noqa: BLE001
                print(f"telegram: {e}", file=sys.stderr)


def read_env(path):
    env = {}
    for line in open(path, encoding="utf-8"):
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def admins(path):
    """Личные чаты админов из файла бота; канал не используется."""
    env = read_env(path)
    ids = re.findall(r"-?\d+", env.get("ADMINS", ""))
    if not env.get("TG_TOKEN") or not ids:
        sys.exit(f"в {path} нет TG_TOKEN или ADMINS")
    return Many([Telegram(env["TG_TOKEN"], i) for i in ids])


def main():
    env = os.environ
    units = [u for u in (env.get("WATCH_UNITS") or "").split(",") if u]
    journals = parse_journals(env.get("WATCH_JOURNALS") or "")
    silent = int(env.get("WATCH_SILENT") or 3600)
    path = env.get("WATCH_STATE") or "/var/lib/vi-feed/watchdog.json"
    if "--dry" in sys.argv:
        sender = Printer()
    else:
        sender = admins(env["WATCH_ENV"])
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
