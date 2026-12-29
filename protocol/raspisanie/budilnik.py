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

import gzip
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
    # Копия состояния, открытая для чтения: по ней общий сервис агентов
    # (../agent-host) видит, идёт ли запуск и во что обошёлся. Каталог
    # этого файла и gate_file должен принадлежать root: будильник пишет
    # туда с правами root.
    "state_copy": None,
    # Кошельки, платящие газ: {"node1": "axm1…", "агент": "axm1…"}. Раз в
    # сутки остатки пишутся в журнал, а ниже min_axm — предупреждение
    # админам в Telegram: при газе 1,5 вопрос стоит ≈ 1 AXM газа.
    "wallets": {},
    "min_axm": 3,
    # Не поднимать узлы, если у кого-то из кошельков меньше этого: запуск
    # не сможет заплатить газ, а аренда уйдёт впустую.
    "min_start_axm": 3,
}


def low_wallets(conf, s, balance=None):
    """Кошельки с остатком меньше min_start_axm: [(имя, AXM)]. Остаток
    не прочитан — тоже не запускать (AXM = None): 18.12 сбой чтения
    пропустил запуск при 0,27 AXM у node2, узел не смог платить газ, и
    вопрос модели не получил ответа, а аренда ушла."""
    out = []
    for name, addr in (s["wallets"] or {}).items():
        try:
            axm = (balance or balance_uaxm)(conf, addr) / 1e6
        except Exception:  # noqa: BLE001
            out.append((name, None))
            continue
        if axm < float(s["min_start_axm"]):
            out.append((name, axm))
    return out


def balance_uaxm(conf, address):
    url = (f"{conf['rest'].rstrip('/')}/cosmos/bank/v1beta1/balances/"
           f"{address}/by_denom?denom=uaxm")
    req = vecher.urllib.request.Request(url, headers={
        "Accept-Encoding": "identity"})
    with vecher.urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
    if raw[:2] == b"\x1f\x8b":            # публичный LCD сжимает без спроса
        raw = gzip.decompress(raw)
    return int(json.loads(raw)["balance"]["amount"])


def check_wallets(conf, s, st, now, force=False, balance=balance_uaxm,
                  notify=None):
    """Раз в сутки (по UTC): остатки кошельков в журнал; ниже min_axm —
    предупреждение. Только читает остатки, ничего не переводит."""
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if not s["wallets"] or (st.get("wallets_day") == day and not force):
        return []
    low, parts = [], []
    for name, addr in s["wallets"].items():
        try:
            axm = balance(conf, addr) / 1e6
        except Exception as e:  # noqa: BLE001 — остаток подождёт
            parts.append(f"{name}: не прочитан ({type(e).__name__})")
            continue
        parts.append(f"{name} {axm:.2f}")
        if axm < float(s["min_axm"]):
            low.append(f"{name} ({addr}): {axm:.2f} AXM")
    say("кошельки, AXM: " + ", ".join(parts))
    if low:
        text = (f"⚠️ Мало AXM на газ (меньше {s['min_axm']}): "
                + "; ".join(low) + ". Пополните, иначе узлы и агент "
                "не смогут отправлять сделки.")
        say(text)
        (notify or vecher.notify)(conf, text)
    st["wallets_day"] = day
    return low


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


#: Куда save() кладёт копию (настройка state_copy), задаёт tick().
COPY = None


def save(st):
    tmp = state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(state_path())
    if COPY:
        with open(COPY + ".tmp", "w", encoding="utf-8") as f:
            json.dump({k: st[k] for k in ("up_at", "ready_at", "agents",
                                          "launches") if k in st}, f)
        os.chmod(COPY + ".tmp", 0o644)
        os.replace(COPY + ".tmp", COPY)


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


def machines(conf):
    """Поднятые машины: [{"dph", "start", "once"}] — цена часа карты с
    диском, начало аренды и плата за скачивание. None, если vast.ai не
    ответил."""
    out = []
    try:
        for rec in vecher.load_state().values():
            if not isinstance(rec, dict) or not rec.get("instance"):
                continue
            inst = vecher.show(conf, rec["instance"])
            if inst is None:
                return None
            p = rec.get("price")
            out.append({"dph": p["gpu"] + p["disk"] if p
                        else float(inst["dph_total"]),
                        "once": p["download"] if p else 0,
                        "start": float(inst["start_date"])})
    except Exception as e:  # noqa: BLE001 — цена не мешает узлам работать
        say(f"цена аренды не прочитана: {type(e).__name__}: {e}")
        return None
    return out or None


def finish(st, now):
    """Записать законченный запуск в st["launches"]: по нему общий сервис
    агентов (../agent-host) делит аренду. usd=None — цена неизвестна,
    ready_at=None — узлы не поднялись."""
    m = st.pop("machines", None)
    rec = {"up_at": st["up_at"], "ready_at": st.get("ready_at"),
           "down_at": now, "agents": st.pop("agents", None),
           "usd": round(sum(x["dph"] * max(0, now - x["start"]) / 3600
                            + x.get("once", 0) for x in m), 4)
           if m else None}
    st["launches"] = (st.get("launches") or [])[-49:] + [rec]


def down(s, st, why, no_drain=False, run=run_vecher, clock=time.time):
    say(why)
    gate(s, False)
    rc = 1
    if not no_drain:
        rc = run(s, "down")
    if rc != 0:
        run(s, "down", "--no-drain")
    if st.get("up_at"):
        finish(st, int(clock()))
    st.pop("up_at", None)
    st.pop("ready_at", None)


def note(st, key, text):
    """Одинаковую причину «не поднимаю» не повторять каждые 5 минут."""
    if st.get("held") != key:
        st["held"] = key
        say(text)


def limit_reason(s, starts, now, pairs, conf=None):
    """Почему по сигналу нельзя поднять узлы сейчас (None — можно) и ключ
    причины, чтобы не повторять её в журнале."""
    gap = int(float(s["min_gap_h"]) * 3600)
    if starts and now - max(starts) < gap:
        left = (max(starts) + gap - now + 59) // 60
        return "gap", (f"сигнал ({pairs}), но прошлый запуск был меньше "
                       f"{s['min_gap_h']} ч назад — жду ещё {left} мин")
    if len(starts) >= int(s["max_per_day"]):
        return "day", (f"сигнал ({pairs}), но за сутки уже {len(starts)} "
                       f"запуска — предел {s['max_per_day']}")
    low = low_wallets(conf, s) if conf is not None else []
    if low:
        who = ", ".join(f"{n} {a:.2f}" if a is not None
                        else f"{n} не прочитан" for n, a in low)
        return "low", (f"сигнал ({pairs}), но мало AXM на газ ({who}; нужно "
                       f"от {s['min_start_axm']}) — узлы не поднимаю, "
                       "пополните кошельки")
    return None


def dry_tick(conf, s, st, sig, now):
    """Только сказать, что будильник сделал бы: машин не арендует, файлов
    и состояния не трогает, в Telegram не пишет."""
    check_wallets(conf, s, dict(st), now, force=True,
                  notify=lambda c, t: None)
    if st.get("up_at"):
        say(f"проверка: узлы подняты будильником "
            f"{(now - int(st['up_at'])) // 60} мин назад")
        return
    if not sig or not sig.get("pairs"):
        say("проверка: " + ("сигнала нет (трейдер не писал сигнал "
                            f"{s['signal_max_age'] // 60} мин)" if not sig
                            else "сигнал пуст — решать нечего")
            + " — узлы не поднимаю")
        return
    pairs = ", ".join(sig["pairs"])
    starts = [t for t in st.get("starts", []) if now - t < 86400]
    why = limit_reason(s, starts, now, pairs, conf)
    if why:
        say("проверка: " + why[1])
        return
    say(f"проверка: сигнал ({pairs}) — поднял бы узлы, запуск "
        f"{len(starts) + 1} за сутки")


def tick(conf, clock=time.time, run=run_vecher, dry=False):
    global COPY
    s = settings(conf)
    now = int(clock())
    st = load()
    COPY = None if dry else s["state_copy"]
    sig = read_signal(s, now)
    if dry:
        return dry_tick(conf, s, st, sig, now)
    check_wallets(conf, s, st, now)
    if st.get("up_at"):
        up_at = int(st["up_at"])
        ready = int(st.get("ready_at") or 0)
        if now - up_at >= int(s["cap_min"]) * 60:
            down(s, st, f"страховка: узлы подняты {(now - up_at) // 60} мин "
                        "назад — уничтожаю без ожидания", True, run, clock)
        elif ready and sig and int(sig["t"]) > ready and not sig["pairs"]:
            down(s, st, "модель о всех парах из сигнала спросили — "
                        "снимаю узлы", run=run, clock=clock)
        elif ready and now - ready >= int(s["window_min"]) * 60:
            down(s, st, f"окно {s['window_min']} мин прошло — снимаю узлы",
                 run=run, clock=clock)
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
    why = limit_reason(s, starts, now, pairs, conf)
    if why:
        note(st, *why)
        save(st)
        return
    st.pop("held", None)
    starts.append(now)
    st["up_at"] = now
    if sig.get("agents"):
        st["agents"] = sig["agents"]      # ради кого поднимаем
    save(st)
    why = "; ".join(f"{k}: {v}" for k, v in (sig.get("why") or {}).items())
    say(f"сигнал ({why or pairs}) — поднимаю узлы, запуск "
        f"{len(starts)} за сутки")
    rc = run(s, "up")
    if rc == 0:
        gate(s, True)
        st["machines"] = machines(conf)
        st["ready_at"] = int(clock())
        say("узлы готовы — трейдер спрашивает модель")
    else:
        down(s, st, f"узлы не поднялись (код {rc}) — уничтожаю", True, run,
             clock)
    save(st)


def main():
    conf = vecher.load_conf()
    tick(conf, dry="--dry" in sys.argv[1:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
