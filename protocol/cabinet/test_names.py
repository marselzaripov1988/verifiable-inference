#!/usr/bin/env python3
"""Экран «Имена» на подставной зоне, через настоящий HTTP.

Проверяется то, из-за чего человек либо подписывает верную сделку, либо
теряет деньги или имя:

  * покупка: оплата ровно цена × годы, монета зоны, в строке Axiome
    Connect и в команде axmd; занятое и зарезервированное не продаётся;
  * имена и адреса сервиса проверяются до подписи, как в контракте;
  * передача — только на адрес с верной контрольной суммой;
  * «мои имена» — из цепочки: срок, записи, поддомены, основное имя.

Запуск:  python protocol/cabinet/test_names.py
"""

import base64
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402
import names   # noqa: E402
import sign    # noqa: E402

ZONE = names.ZONE
ME = sign.address(sign.pubkey(bytes.fromhex("11" * 32)))
BOT = sign.address(sign.pubkey(bytes.fromhex("22" * 32)))
CONFIG = {"admin": ME, "zone": "axm", "denom": "uaxm", "treasury": BOT,
          "prices": {"short": "100000000000", "four": "10000000000",
                     "base": "1000000000"},
          "grace_seconds": 2592000, "max_years": 10}
FAILS = []


def ok(cond, what):
    print(("ок   " if cond else "ПРОВАЛ ") + what)
    if not cond:
        FAILS.append(what)


class Chain:
    ChainUnavailable = server.chain.ChainUnavailable

    def __init__(self):
        self.calls = []

    def query_smart(self, rest, contract, q):
        assert contract == ZONE, contract
        self.calls.append(q)
        (kind, arg), = q.items()
        if kind == "config":
            return CONFIG
        if kind == "domain":
            state = {"crossfi": "reserved", "agent": "active"}.get(
                arg["name"], "available")
            d = {"name": arg["name"] + ".axm", "state": state,
                 "owner": None, "expires": None}
            if state == "active":
                d.update(owner=ME, expires="1797000000000000000")
            return d
        if kind == "resolve":
            if arg["name"] in ("agent", "agent.axm"):
                return {"name": "agent.axm", "owner": ME, "address": ME,
                        "endpoint": {"host": "a.example.org", "path": "/v1"},
                        "texts": {"telegram": "@agent_bot"},
                        "expires": "1797000000000000000"}
            return None
        if kind == "tokens":
            return {"tokens": ["agent"] if arg["owner"] == ME else []}
        if kind == "subdomains":
            return [{"name": "bot1.agent.axm", "owner": BOT,
                     "records": {}}]
        if kind == "primary":
            return "agent.axm" if arg["address"] == ME else None
        raise AssertionError(q)


def decode(link):
    return json.loads(base64.b64decode(link[len("axiomesign://"):]))


def refused(n, kind, args, what):
    try:
        n.action(kind, args)
        ok(False, what)
    except ValueError:
        ok(True, what)


def main():
    n = names.Names("rest", chainmod=Chain())

    # --- покупка ----------------------------------------------------------
    a = server.render_action(n.action("register", {
        "name": "MyAgent.axm", "years": "3",
        "endpoint": "https://agent.example.org/v1"}))
    body = decode(a["axiomesign"])
    ok(body["contract_addr"] == ZONE and body["funds"] ==
       [{"denom": "uaxm", "amount": "3000000000"}],
       "покупка: 3 года × 1 000 AXM монетой зоны в строке Axiome Connect")
    ok(body["msg"] == {"register": {"name": "myagent", "years": 3, "records": {
        "endpoint": {"host": "agent.example.org", "path": "/v1"}}}},
       "покупка: имя без зоны, адрес сервиса в форме контракта")
    ok("--amount 3000000000uaxm " in a["axmd"],
       "покупка: та же сумма в команде axmd")
    a = n.action("register", {"name": "abcd"})
    ok(a["funds"][0]["amount"] == "10000000000", "4 знака — 10 000 AXM")
    a = n.action("register", {"name": "ab"})
    ok(a["funds"][0]["amount"] == "100000000000", "2 знака — 100 000 AXM")
    refused(n, "register", {"name": "agent"}, "занятое имя не продаётся")
    refused(n, "register", {"name": "crossfi"}, "резерв не продаётся")
    refused(n, "register", {"name": "bot.agent"}, "поддомен не покупается")
    refused(n, "register", {"name": "new", "years": "11"}, "больше 10 лет нельзя")
    for bad in ("-x", "x-", "домен", "xn--d1a", "a.b.c", "a" * 64, ""):
        refused(n, "register", {"name": bad}, f"имя {bad!r} отвергнуто")
    for bad in ("http://a.example.org/", "https://1.2.3.4/", "https://a.example.org:8443/",
                "https://a.example.org/?t=1", "https://localhost/", "https://a.example.org//x"):
        refused(n, "register", {"name": "fresh", "endpoint": bad},
                f"адрес сервиса {bad!r} отвергнут")

    # --- владение ---------------------------------------------------------
    a = server.render_action(n.action("renew", {"name": "agent", "years": "2"}))
    ok(decode(a["axiomesign"])["funds"] == [{"denom": "uaxm",
                                             "amount": "2000000000"}],
       "продление: 2 года × 1 000 AXM")
    a = n.action("records", {"name": "bot1.agent.axm", "endpoint":
                             "https://b.example.org/", "telegram": "agent_bot"})
    ok(a["msg"] == {"set_records": {"name": "bot1.agent.axm", "records": {
        "texts": {"telegram": "@agent_bot"},
        "endpoint": {"host": "b.example.org", "path": "/"}}}}
       and "funds" not in a, "записи поддомена без монет")
    a = n.action("subdomain", {"parent": "agent", "label": "bot2", "owner": BOT})
    ok(a["msg"] == {"set_subdomain": {"parent": "agent", "label": "bot2",
                                      "owner": BOT}}, "поддомен агенту")
    typo = BOT[:-1] + ("q" if BOT[-1] != "q" else "p")
    refused(n, "subdomain", {"parent": "agent", "label": "bot2", "owner": typo},
            "поддомен на адрес с опечаткой не выдаётся")
    refused(n, "transfer", {"name": "agent", "recipient": typo},
            "передача на адрес с опечаткой не выдаётся")
    a = n.action("transfer", {"name": "agent.axm", "recipient": BOT})
    ok(a["msg"] == {"transfer_nft": {"recipient": BOT, "token_id": "agent"}},
       "передача: transfer_nft, токен — метка без зоны")
    ok(n.action("primary", {"name": "agent"})["msg"] ==
       {"set_primary": {"name": "agent.axm"}}
       and n.action("primary", {})["msg"] == {"set_primary": {"name": None}},
       "основное имя ставится и снимается")

    # --- чтение -----------------------------------------------------------
    mine = n.of(ME)
    ok([x["name"] for x in mine["names"]] == ["agent.axm"]
       and mine["names"][0]["subdomains"][0]["name"] == "bot1.agent.axm"
       and mine["primary"] == "agent.axm", "мои имена: имя, поддомен, основное")
    look = n.lookup("crossfi")
    ok(look["state"] == "reserved" and look["price_text"] == "1 000",
       "поиск: резерв и цена")

    # --- HTTP -------------------------------------------------------------
    store = server.Store(":memory:")
    cab = server.Cabinet("rest", [], store, chainmod=Chain(), names=n)
    srv = ThreadingHTTPServer(("127.0.0.1", 0),
                              server.make_handler(cab, "t", dev=True))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(path):
        try:
            with urllib.request.urlopen(base + path, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    code, r = get("/api/names/info")
    ok(code == 200 and r["prices"]["base"] == "1 000" and r["grace_days"] == 30,
       "HTTP: цены зоны")
    code, r = get("/api/names/lookup?name=agent")
    ok(code == 200 and r["state"] == "active" and r["record"]["owner"] == ME,
       "HTTP: поиск занятого имени")
    code, r = get(f"/api/names/of/{ME}")
    ok(code == 200 and r["names"][0]["label"] == "agent", "HTTP: мои имена")
    code, r = get(f"/api/names/of/{typo}")
    ok(code == 400, "HTTP: кошелёк с опечаткой — 400")
    code, r = get("/api/names/action?kind=register&name=fresh&years=1")
    ok(code == 200 and decode(r["axiomesign"])["funds"][0]["amount"]
       == "1000000000", "HTTP: сделка покупки")
    code, r = get("/api/names/action?kind=register&name=agent")
    ok(code == 400 and "занято" in r["error"], "HTTP: занятое — понятный отказ")
    srv.shutdown()

    if FAILS:
        print(f"\nпровалов: {len(FAILS)}")
        return 1
    print("\nэкран «Имена» ведёт себя как задумано")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
