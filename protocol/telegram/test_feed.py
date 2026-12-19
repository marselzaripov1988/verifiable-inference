#!/usr/bin/env python3
"""Проверка ленты без сети: `python3 test_feed.py`."""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402

FAILS = []


def check(name, ok, info=""):
    print(("ok   " if ok else "FAIL ") + name + (f" — {info}" if info and
                                                  not ok else ""))
    if not ok:
        FAILS.append(name)


class Box:
    def __init__(self):
        self.out = []

    def send(self, text):
        self.out.append(text)


def write(path, recs, partial=None):
    with open(path, "a") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        if partial:
            f.write(partial)


def main():
    os.environ.pop("FEED_TX_URL", None)
    tmp = tempfile.mkdtemp()
    tj, aj = os.path.join(tmp, "t.jsonl"), os.path.join(tmp, "a.jsonl")
    write(tj, [{"t": 1, "kind": "market", "pair": "AXM/AUSD"}])
    write(aj, [])
    journals = {"trader": tj, "arb": aj}
    state, box = {}, Box()

    # первый проход без истории: только запомнить конец
    n = feed.run_once(journals, state, box, pause=0)
    check("первый проход: старое не публикуется", n == 0 and state["trader"]
          == os.path.getsize(tj), state)

    write(tj, [
        {"t": 2, "kind": "decision", "decision": {
            "action": "place", "pair": "AXM/AUSD", "size": "5000",
            "price_pct": "5", "reason": "объём",
            "verification": {"job_id": 47, "verdict": "ok"}}},
        {"t": 3, "kind": "placed", "pair": "AXM/AUSD", "id": 12,
         "input": "token1", "amount": "5000000000"},
        {"t": 4, "kind": "skip", "reason": "служебное"},
        {"t": 5, "kind": "sent", "pair": "AXM/AUSD", "why": "keeper",
         "msg": {"trade": {"execute_order": {"pool": "p", "id": 12}}},
         "txhash": "AB12"},
        {"t": 6, "kind": "buyback", "pair": "AXM/AUSD", "sold": 5000000000,
         "back_min": 5100000000, "profit_min": 100000000},
    ], partial='{"t": 7, "kind": "leg_')
    write(aj, [
        {"t": 2, "kind": "sent", "route": "AXM→BSC→AUSD→AXM", "hops": 3,
         "amount": 195000000, "gross": 3850000, "fee": 2630000,
         "txhash": "CD34"},
        {"t": 3, "kind": "dry_run", "route": "x"},
        {"t": 4, "kind": "decision", "options": [
            {"id": 1, "route": "AXM→BSC→LSTB→AXM", "amount": 5000000,
             "net": 270000}],
         "decision": {"action": "route", "id": 1, "reason": "глубина"},
         "verification": {"job_id": 46}},
    ])
    n = feed.run_once(journals, state, box, pause=0)
    text = "\n=====\n".join(box.out)
    check("опубликовано 6 сообщений", n == 6, text)
    check("решение модели с наценкой и заданием",
          "продать 5000 AXM в паре AXM/AUSD на 5 % дороже" in text
          and "задание №47" in text, text)
    check("заявка без цены", "Заявка №12 поставлена: AXM/AUSD, 5 000 AXM"
          in text and "пока она открыта" in text, text)
    check("исполнение со сделкой", "Заявка №12 исполнена" in text
          and "AB12" in text, text)
    check("выкуп с прибылью", "Прибыль +100 AXM" in text, text)
    check("круг с чистыми", "AXM→BSC→AUSD→AXM" in text
          and "чистыми +1.22 AXM" in text, text)
    check("выбор связки моделью", "Агент выбрал связку: AXM→BSC→LSTB→AXM"
          in text and "задание №46" in text, text)
    check("служебное не публикуется", "служебное" not in text
          and "dry_run" not in text, text)

    # недописанная строка ждёт
    box.out.clear()
    with open(tj, "a") as f:
        f.write('open", "pair": "AXM/AUSD", "sold": 5000000000}\n')
    n = feed.run_once(journals, state, box, pause=0)
    check("недописанная строка дождалась конца", n == 1
          and "Продано 5 000 AXM" in box.out[0], box.out)

    # повтор прохода — ничего нового
    n = feed.run_once(journals, state, box, pause=0)
    check("без новых записей — тишина", n == 0)

    # журнал начат заново (стал короче)
    open(aj, "w").close()
    write(aj, [{"t": 9, "kind": "failed", "error": "min_return"}])
    box.out.clear()
    n = feed.run_once(journals, state, box, pause=0)
    check("журнал начат заново — читается с начала", n == 1
          and "min_return" in box.out[0], box.out)

    # состояние сохраняется
    sp = os.path.join(tmp, "st", "state.json")
    feed.save_state(sp, state)
    check("состояние на диске", feed.load_state(sp) == state)

    check("разбор FEED_JOURNALS", feed.parse_journals(
        "trader=/a.jsonl, arb=/b.jsonl") == {"trader": "/a.jsonl",
                                             "arb": "/b.jsonl"})

    print(f"\n{'ВСЁ ПРОШЛО' if not FAILS else 'ПРОВАЛЫ: ' + ', '.join(FAILS)}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
