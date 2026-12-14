#!/usr/bin/env python3
"""Будильник: видеокарты по сигналу цен вместо расписания.

Запускается cron'ом раз в 5 минут (budilnik.cron), сам GPU не держит.
Трейдер каждый круг пишет signal_file: о каких парах есть что решать
(у пары есть варианты заявки и цена ушла с прошлого вопроса модели).
Будильник по нему:

- сигнал есть и лимиты позволяют (не чаще раза в min_gap_h часов, не
  больше max_per_day запусков за сутки) → `vecher.py up`; поднялись —
  кладёт gate_file «узлы готовы», и трейдер спрашивает модель о парах
  из сигнала;
- узлы подняты, сигнал после готовности стал пустым (модель о всех
  парах спросили) или прошло window_min минут → убирает gate_file и
  `vecher.py down` (с ожиданием закрытия заданий);
- страховка: прошло cap_min минут от запуска → `down --no-drain`.
  Сверху — сторож машин (storozh.py) и его «работает дольше N часов».

Нет сигнала — машины не арендуются вовсе. Каждое решение — в
/var/log/vecher.log с меткой [будильник]. Состояние — budilnik.json
рядом с vecher.json. Настройки — раздел "budilnik" в vecher.json.
"""

import json
import os
import subprocess
import sys
import time

import vecher

DEFAULTS = {
    "signal_file": "/root/trader-live/signal.json",
    "gate_file": "/opt/vecher/nodes-ready",
    "signal_max_age": 900,     # сигнал старше — трейдер стоит, не верим
    "min_gap_h": 3,            # не чаще раза в столько часов
    "max_per_day": 3,          # и не больше стольких запусков за сутки
    "window_min": 25,          # сколько держать узлы после готовности
    "cap_min": 50,             # от запуска — уничтожить без ожидания
    "vecher": "/opt/vecher/vecher.py",
    "log": "/var/log/vecher.log",
}


def settings(conf):
    s = dict(DEFAULTS)
    s.update(conf.get("budilnik") or {})
    return s


def state_path():
    return vecher.HOME / "budilnik.json"


def load():
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(st):
    tmp = state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(state_path())


def read_signal(s, now):
    """Сигнал трейдера, если он свежий; иначе None."""
    try:
        with open(s["signal_file"], encoding="utf-8") as f:
            sig = json.load(f)
    except (OSError, ValueError):
        return None
    if now - int(sig.get("t") or 0) > int(s["signal_max_age"]):
        return None
    return sig


def say(msg):
    vecher.log("будильник", msg)


def run_vecher(s, *args):
    """vecher.py под теми же замками, что у расписания; вывод — в его лог."""
    lock = "/run/vecher-up.lock" if args[0] == "up" else "/run/vecher-down.lock"
    cmd = ["flock", "-w", "1500", lock, s["vecher"], *args]
    with open(s["log"], "a") as out:
        return subprocess.call(cmd, stdout=out, stderr=subprocess.STDOUT)


def gate(s, on):
    if on:
        with open(s["gate_file"], "w") as f:
            f.write(str(int(time.time())))
    else:
        try:
            os.remove(s["gate_file"])
        except FileNotFoundError:
            pass


def down(s, st, why, no_drain=False, run=run_vecher):
    say(why)
    gate(s, False)
    rc = 1
    if not no_drain:
        rc = run(s, "down")
    if rc != 0:
        run(s, "down", "--no-drain")
    st.pop("up_at", None)
    st.pop("ready_at", None)


def note(st, key, text):
    """Одинаковую причину «не поднимаю» не повторять каждые 5 минут."""
    if st.get("held") != key:
        st["held"] = key
        say(text)


def tick(conf, clock=time.time, run=run_vecher):
    s = settings(conf)
    now = int(clock())
    st = load()
    sig = read_signal(s, now)
    if st.get("up_at"):
        up_at = int(st["up_at"])
        ready = int(st.get("ready_at") or 0)
        if now - up_at >= int(s["cap_min"]) * 60:
            down(s, st, f"страховка: узлы подняты {(now - up_at) // 60} мин "
                        "назад — уничтожаю без ожидания", True, run)
        elif ready and sig and int(sig["t"]) > ready and not sig["pairs"]:
            down(s, st, "модель о всех парах из сигнала спросили — "
                        "снимаю узлы", run=run)
        elif ready and now - ready >= int(s["window_min"]) * 60:
            down(s, st, f"окно {s['window_min']} мин прошло — снимаю узлы",
                 run=run)
        save(st)
        return
    if not sig or not sig.get("pairs"):
        if st.pop("held", None):
            say("сигнала нет")
        save(st)
        return
    pairs = ", ".join(sig["pairs"])
    starts = [t for t in st.get("starts", []) if now - t < 86400]
    st["starts"] = starts
    gap = int(float(s["min_gap_h"]) * 3600)
    if starts and now - max(starts) < gap:
        left = (max(starts) + gap - now + 59) // 60
        note(st, "gap", f"сигнал ({pairs}), но прошлый запуск был меньше "
                 f"{s['min_gap_h']} ч назад — жду ещё {left} мин")
        save(st)
        return
    if len(starts) >= int(s["max_per_day"]):
        note(st, "day", f"сигнал ({pairs}), но за сутки уже {len(starts)} запуска "
                 f"— предел {s['max_per_day']}")
        save(st)
        return
    st.pop("held", None)
    starts.append(now)
    st["up_at"] = now
    save(st)
    why = "; ".join(f"{k}: {v}" for k, v in (sig.get("why") or {}).items())
    say(f"сигнал ({why or pairs}) — поднимаю узлы, запуск "
        f"{len(starts)} за сутки")
    rc = run(s, "up")
    if rc == 0:
        gate(s, True)
        st["ready_at"] = int(clock())
        say("узлы готовы — трейдер спрашивает модель")
    else:
        down(s, st, f"узлы не поднялись (код {rc}) — уничтожаю", True, run)
    save(st)


def main():
    conf = vecher.load_conf()
    tick(conf)
    return 0


if __name__ == "__main__":
    sys.exit(main())
