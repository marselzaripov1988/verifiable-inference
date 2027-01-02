#!/usr/bin/env python3
"""Сторож заданий на инференс в сети Axiome → журнал для ленты.

Смотрит реестр узлов (контракт заданий): каждое задание проходит стадии,
и каждая — отдельная транзакция, которую любой может открыть в обозревателе:

* `submit_job` — заказчик оплатил задание (цена узлу и плата проверяющим);
* `claim_job` — узел взял задание;
* `submit_answer` — узел прислал ответ;
* `submit_check` — проверяющий пересчитал ответ и прислал свой;
* `finalize` — итог: совпали ли ответы, сколько получил узел и проверяющие.

Каждая стадия — строка в журнале (`jobs-journal.jsonl`):

    {"kind": "job_stage", "stage": "submit_job" | "claim_job" | ...,
     "job": 59, "by": "axm1…", "tx", "height", "t", ...атрибуты события}

Рейтинг агентов — из контракта лиги (`leaderboard`): запись `rating`
пишется, только когда лига обновила оценки (`updated_at` вырос), чтобы
в канал не шли старые цифры под новой датой:

    {"kind": "rating", "updated_at", "rows": [{"agent", "name", "pnl",
     "trades", "drawdown", "score"}], "t"}

Валюта оплаты берётся из той же транзакции: перевод токена BARTR в реестр
(`send` у контракта токена) — BARTR, иначе AXM.

    python3 jobs_watch.py --once --backfill   # история с высоты START_HEIGHT
    python3 jobs_watch.py                     # без конца

Настройки — переменные окружения: JOBS_LCD, JOBS_JOURNAL, JOBS_STATE,
JOBS_INTERVAL, JOBS_REGISTRY. Только стандартная библиотека.
"""

import argparse
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agents_watch import (Lcd, append, load_state, messages,  # noqa: E402
                          save_state, tx_time, wasm_events)

log = logging.getLogger("jobs")

REGISTRY = "axm1fe5dsxm3vcnwjkvlgjk9mkvqnl6ggpay3y3r94hls7g3hz4s68tqcp547r"
BARTR = "axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz"
ZONE = "axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2"
LEAGUE = "axm12ss25q587g5gkzgwrssgkwax5z9r0uxr0m2tcc7fwpju82x0ekmst4s0mv"
#: известные имена агентов (зона agents.axm); JOBS_NAMES добавляет свои.
NAMES = {"axm1642d97cffhw5ch2f28cu06hgr7pyzcpp567mwtmyzu300r9fpwastg9qwp":
         "arb-2.agents.axm"}
START_HEIGHT = 15700000            # около 28.12.2026, расчёт в BARTR
STAGES = ("submit_job", "claim_job", "submit_answer", "submit_check",
          "finalize", "cancel_job", "release_job", "resolve_dispute")
KEEP = ("price", "verifier_fee", "total", "collected", "mismatched", "guilty",
        "verifier_fees", "fee_returned", "settled")


def sender(tx, i):
    msgs = messages(tx)
    m = msgs[i] if i < len(msgs) else (msgs[0] if msgs else {})
    return m.get("sender")


def parse_tx(tx, resp, registry=REGISTRY):
    """Стадии заданий из одной транзакции."""
    if int(resp.get("code") or 0) != 0:
        return []
    ev = wasm_events(resp)
    paid_bartr = any(e.get("_contract_address") == BARTR and
                     e.get("action") == "send" and e.get("to") == registry
                     for e in ev)
    out = []
    for e in ev:
        if e.get("_contract_address") != registry or e.get("action") not in STAGES:
            continue
        try:
            job = int(e.get("job_id"))
        except (TypeError, ValueError):
            continue
        r = {"kind": "job_stage", "stage": e["action"], "job": job,
             "by": sender(tx, int(e.get("msg_index") or 0)),
             "tx": resp.get("txhash"), "height": int(resp.get("height") or 0),
             "t": tx_time(resp)}
        r.update({k: e[k] for k in KEEP if k in e})
        if e["action"] == "submit_job":
            r["denom"] = "BARTR" if paid_bartr else "AXM"
        out.append(r)
    return out


def zone_names(lcd, parent="agents.axm", zone=ZONE):
    """Имена агентов из зоны .axm: адрес (владелец или запись) → имя."""
    out, after = {}, None
    while True:
        q = {"subdomains": {"parent": parent, "limit": 100}}
        if after:
            q["subdomains"]["start_after"] = after
        rows = lcd.smart(zone, q) or []
        for r in rows:
            addr = (r.get("records") or {}).get("address") or r.get("owner")
            if addr:
                out[addr] = r["name"]
        if len(rows) < 100:
            return out
        after = rows[-1]["name"]


def rating(lcd, st, names=None, league=LEAGUE, now=None):
    """Запись рейтинга, если лига обновила оценки с прошлого раза."""
    rows = lcd.smart(league, {"leaderboard": {"limit": 20}})
    if not rows:
        return None
    upd = max(int(r.get("updated_at") or 0) for r in rows)
    if upd <= int(st.get("rating_at") or 0):
        return None
    st["rating_at"] = upd
    try:
        found = zone_names(lcd)
    except Exception:  # noqa: BLE001 — без зоны останутся известные имена
        found = {}
    names = {**NAMES, **found, **(names or {})}
    return {"kind": "rating", "updated_at": upd,
            "t": int(time.time() if now is None else now),
            "rows": [{"agent": r["agent"], "name": names.get(r["agent"]),
                      "pnl": int(r["stats"]["pnl_uaxm"]),
                      "trades": int(r["stats"]["trades"]),
                      "drawdown": int(r["stats"]["max_drawdown_uaxm"]),
                      "score": int(r["score"])} for r in rows]}


def run_once(lcd, st, journal, backfill=False, registry=REGISTRY,
             names=None, league=LEAGUE):
    after = st.get("height")
    if after is None:
        after = START_HEIGHT if backfill else lcd.height()
    batch = sorted(lcd.txs(registry, after),
                   key=lambda p: (int(p[1]["height"]), p[1]["txhash"]))
    recs = [r for tx, resp in batch for r in parse_tx(tx, resp, registry)]
    if league:
        r = rating(lcd, st, names, league)
        if r:
            recs.append(r)
    if recs:
        append(journal, recs)
    top = max([int(r["height"]) for _, r in batch], default=after)
    st["height"] = max(int(after), top)
    return recs


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--backfill", action="store_true",
                    help="без состояния — с START_HEIGHT, а не с текущей высоты")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    env = os.environ
    lcd = Lcd(env.get("JOBS_LCD") or "http://127.0.0.1:1317")
    journal = env.get("JOBS_JOURNAL") or "/root/jobs-live/jobs-journal.jsonl"
    state_path = env.get("JOBS_STATE") or "/root/jobs-live/jobs-state.json"
    registry = env.get("JOBS_REGISTRY") or REGISTRY
    league = env.get("JOBS_LEAGUE", LEAGUE)
    names = dict(p.split("=", 1) for p in (env.get("JOBS_NAMES") or "").split(",")
                 if "=" in p)
    interval = int(env.get("JOBS_INTERVAL") or 60)
    st = load_state(state_path)
    while True:
        try:
            recs = run_once(lcd, st, journal, a.backfill, registry, names,
                            league)
            save_state(state_path, st)
            for r in recs:
                log.info("%s %s", r.get("stage") or r["kind"], r.get("job", ""))
        except Exception as e:  # noqa: BLE001 — сеть: следующий проход
            log.warning("сторож заданий: %s", e)
        if a.once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()
