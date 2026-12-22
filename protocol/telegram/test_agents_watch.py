#!/usr/bin/env python3
"""Проверка сторожа агентов без сети: `python3 test_agents_watch.py`."""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agents_watch as aw  # noqa: E402

FAILS = []
SAFE = "axm1xyus9mq0gugegw739q4af7cx2kzrn8fyjnah2wlxlpg2dhkcq5jq05h9cp"
OWNER = "axm1srx5xs9rvf0apyszq6kfs9fg9zl474evmjjtpr"
NEW = "axm1lnvrtvp7jk2uxfqk3f765nwy57ln6rgquqp5k8"


def check(name, ok, info=""):
    print(("ok   " if ok else "FAIL ") + name + (f" — {info}" if not ok else ""))
    if not ok:
        FAILS.append(name)


def ev(addr, **kv):
    return {"type": "wasm", "attributes":
            [{"key": "_contract_address", "value": addr}] +
            [{"key": k, "value": v} for k, v in kv.items()]}


def resp(h, height, events, code=0):
    return {"txhash": h, "height": str(height), "code": code,
            "timestamp": "2026-12-18T12:46:45Z", "events": events}


CREATE = ({"body": {"messages": [{"contract": aw.FACTORY, "msg": {
    "create_account": {"daily_limit": "2000000", "token_uri": "https://x/1.json"}},
    "funds": [{"denom": "uaxm", "amount": "2000000"}]}]}},
    resp("86D1", 15550424, [
        ev(aw.FACTORY, action="create_account", owner=OWNER),
        ev(SAFE, owner=OWNER, token_id="1"),
        ev(aw.FACTORY, account=SAFE),
        ev(aw.COLLECTION, action="mint", minter=aw.FACTORY, owner=OWNER,
           token_id=SAFE)]))
TRANSFER = ({"body": {"messages": []}}, resp("AA11", 15570000, [
    ev(aw.COLLECTION, action="transfer_nft", sender=OWNER, recipient=NEW,
       token_id=SAFE)]))
NAME = ({"body": {"messages": []}}, resp("C0", 15580000, [
    ev(aw.ZONE, action="register", name="crypto.axm", owner=NEW,
       expires="1829258388")]))
OTHER = ({"body": {"messages": []}}, resp("9C", 15560000, [
    ev(aw.ZONE, action="register", name="spot.axm", owner="axm1uqk9",
       expires="1829212046")]))


class FakeLcd:
    def __init__(self):
        self.calls = []

    def height(self):
        return 15999999

    def txs(self, contract, after):
        self.calls.append((contract, after))
        allt = {aw.FACTORY: [CREATE], aw.COLLECTION: [CREATE, TRANSFER],
                aw.ZONE: [OTHER, NAME]}[contract]
        return [p for p in allt if int(p[1]["height"]) > after]

    def smart(self, contract, msg):
        n = msg["resolve"]["name"]
        own = NEW if n == "crypto.axm" else "axm1uqk9"
        return {"name": n, "owner": own, "address": own,
                "expires": "1829258388544580331"}


def main():
    d = tempfile.mkdtemp()
    j = os.path.join(d, "j.jsonl")
    lcd, st = FakeLcd(), {}
    recs = aw.run_once(lcd, st, j, backfill=True)
    kinds = [r["kind"] for r in recs]
    check("история по порядку", kinds == ["agent_new", "name_set",
                                         "owner_change", "name_set"], kinds)
    a = recs[0]
    check("новый агент", a["safe"] == SAFE and a["owner"] == OWNER
          and a["cert"] == SAFE and a["collection"] == aw.COLLECTION
          and a["daily_limit"] == "2000000" and a["funds"] == 2000000
          and a["tx"] == "86D1" and a["t"] == 1797598005, a)
    check("чужое имя без агента", recs[1]["agent"] is None, recs[1])
    oc = recs[2]
    check("смена владельца", oc["from"] == OWNER and oc["to"] == NEW
          and oc["cert"] == SAFE, oc)
    nm = recs[3]
    check("имя нового владельца привязано к агенту", nm["agent"] == SAFE
          and nm["role"] == "owner" and nm["address"] == NEW, nm)
    check("высота сохранена", st["height"] == 15580000 and st["agents"] == {SAFE: NEW})
    with open(j) as f:
        check("журнал записан", len(f.readlines()) == 4)
    again = aw.run_once(lcd, st, j)
    check("повтор без дублей", again == [] and lcd.calls[-1][1] == 15580000)
    st2 = {}
    aw.run_once(FakeLcd(), st2, os.path.join(d, "k.jsonl"))
    check("без --backfill с текущей высоты", st2["height"] == 15999999)
    failed = ({"body": {}}, resp("FF", 50, CREATE[1]["events"], code=5))
    check("неуспешная транзакция пропущена", aw.parse_tx(*failed, {}) == [])
    print(f"\n{'ВСЁ ПРОШЛО' if not FAILS else 'ПРОВАЛЫ: ' + ', '.join(FAILS)}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
