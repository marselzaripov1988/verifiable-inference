#!/usr/bin/env python3
"""Сторож событий агентов в сети Axiome → журнал для ленты.

Смотрит три контракта (поиск транзакций LCD по событиям wasm):

* фабрика агентов — `create_account`: новый сейф агента, его владелец
  и сертификат (NFT в коллекции, номер сертификата = адрес сейфа);
* коллекция сертификатов — `transfer_nft` / `send_nft`: смена владельца
  агента (сейф сам отключает прежнего владельца при следующем вызове);
* зона имён .axm — `register`, `set_records`, `set_primary`: имя агента.

Каждое событие — строка в журнале (`agents-journal.jsonl`):

    {"kind": "agent_new", "safe", "owner", "collection", "cert", "token_uri",
     "daily_limit", "funds", "tx", "height", "t"}
    {"kind": "owner_change", "safe", "cert", "from", "to", "tx", ...}
    {"kind": "name_set", "action", "name", "owner", "address", "expires",
     "agent", "role", "tx", ...}

`agent` у имени — адрес сейфа, если имя принадлежит сейфу, указывает на
него или на владельца известного агента (`role`: safe | owner); имена
посторонних в журнал идут с `agent: null`, лента их не публикует.

Место в сети (последняя обработанная высота) и известные агенты —
в файле состояния. Первый запуск без состояния начинает с текущей
высоты; `--backfill` проходит историю с высоты фабрики.

    python3 agents_watch.py --once --backfill   # история один раз
    python3 agents_watch.py                     # без конца

Настройки — переменные окружения: AGENTS_LCD, AGENTS_JOURNAL,
AGENTS_STATE, AGENTS_INTERVAL. Только стандартная библиотека.
"""

import argparse
import base64
import calendar
import gzip
import json
import logging
import os
import time
import urllib.parse
import urllib.request

log = logging.getLogger("agents")

FACTORY = "axm1z4n0utw0vg86v34gfadhfq5nt3gx789sc2jlhlwj0cjvd8vhp9wsr8ewyx"
COLLECTION = "axm157h8hyl5hn9r3rpg0yunkekp5pcdwpucdr84k640upeupa24kjrqkmu074"
ZONE = "axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2"
START_HEIGHT = 15400000            # фабрика создана 17.12.2026 (ниже — пусто)
NAME_ACTIONS = ("register", "set_records", "set_primary")


class Lcd:
    def __init__(self, base, timeout=20):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def get(self, path, params=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = r.read()
        if data[:2] == b"\x1f\x8b":          # trickle.pro отдаёт gzip без спроса
            data = gzip.decompress(data)
        return json.loads(data)

    def smart(self, contract, msg):
        q = base64.b64encode(json.dumps(msg).encode()).decode()
        try:
            return self.get(f"/cosmwasm/wasm/v1/contract/{contract}/smart/{q}").get("data")
        except Exception as e:  # noqa: BLE001
            log.warning("запрос %s: %s", contract[-6:], e)
            return None

    def height(self):
        d = self.get("/cosmos/base/tendermint/v1beta1/blocks/latest")
        return int(d["block"]["header"]["height"])

    def txs(self, contract, after):
        """Все успешные транзакции с событием контракта выше высоты `after`."""
        out, page = [], 1
        while True:
            d = self.get("/cosmos/tx/v1beta1/txs", {
                "query": f"wasm._contract_address='{contract}' AND tx.height>{after}",
                "order_by": "ORDER_BY_ASC", "pagination.limit": "100",
                "page": str(page), "limit": "100"})
            got = list(zip(d.get("txs") or [], d.get("tx_responses") or []))
            out += got
            total = int(d.get("total") or 0)
            if not got or len(out) >= total:
                return out
            page += 1


def wasm_events(resp):
    """События wasm транзакции: список словарей атрибутов."""
    ev = []
    for e in resp.get("events") or []:
        if e.get("type") == "wasm":
            ev.append({a["key"]: a["value"] for a in e.get("attributes") or []})
    return ev


def tx_time(resp):
    ts = resp.get("timestamp") or ""
    try:
        return calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


def messages(tx):
    return ((tx or {}).get("body") or {}).get("messages") or []


def parse_tx(tx, resp, agents):
    """Записи журнала из одной транзакции. `agents` — сейф → владелец,
    пополняется новыми агентами (имена ищут владельцев по нему)."""
    if int(resp.get("code") or 0) != 0:
        return []
    base = {"tx": resp.get("txhash"), "height": int(resp.get("height") or 0),
            "t": tx_time(resp)}
    ev = wasm_events(resp)
    out = []
    # фабрика: новый агент
    for i, e in enumerate(ev):
        if e.get("_contract_address") != FACTORY or e.get("action") != "create_account":
            continue
        owner = e.get("owner")
        safe = next((x.get("account") for x in ev[i:]
                     if x.get("_contract_address") == FACTORY and x.get("account")), None)
        mint = next((x for x in ev if x.get("_contract_address") == COLLECTION
                     and x.get("action") == "mint" and x.get("token_id") == safe), {})
        msg = next((m.get("msg", {}).get("create_account") for m in messages(tx)
                    if m.get("contract") == FACTORY and
                    "create_account" in (m.get("msg") or {})), None) or {}
        funds = next((m.get("funds") for m in messages(tx)
                      if m.get("contract") == FACTORY), None) or []
        if not safe:
            continue
        agents[safe] = owner
        out.append(dict(base, kind="agent_new", safe=safe, owner=owner,
                        collection=COLLECTION if mint else None,
                        cert=mint.get("token_id"),
                        token_uri=msg.get("token_uri"),
                        daily_limit=msg.get("daily_limit"),
                        funds=sum(int(f.get("amount", 0)) for f in funds
                                  if f.get("denom") == "uaxm")))
    # коллекция: смена владельца
    for e in ev:
        if e.get("_contract_address") == COLLECTION and \
                e.get("action") in ("transfer_nft", "send_nft"):
            cert, to = e.get("token_id"), e.get("recipient")
            out.append(dict(base, kind="owner_change", action=e.get("action"),
                            safe=cert, cert=cert, collection=COLLECTION,
                            **{"from": e.get("sender") or agents.get(cert)},
                            to=to))
            if cert:
                agents[cert] = to
    # зона имён
    for e in ev:
        if e.get("_contract_address") == ZONE and e.get("action") in NAME_ACTIONS:
            out.append(dict(base, kind="name_set", action=e.get("action"),
                            name=e.get("name"), owner=e.get("owner"),
                            expires=e.get("expires")))
    return out


def enrich_name(rec, lcd, agents):
    """Адрес, на который указывает имя, и связь с агентом."""
    r = lcd.smart(ZONE, {"resolve": {"name": rec["name"]}}) if rec.get("name") else None
    if r:
        rec["owner"] = rec.get("owner") or r.get("owner")
        rec["address"] = r.get("address")
        if not rec.get("expires") and r.get("expires"):
            rec["expires"] = str(int(r["expires"]) // 10**9)
    owners = {o: s for s, o in agents.items() if o}
    rec["agent"], rec["role"] = None, None
    for addr in (rec.get("address"), rec.get("owner")):
        if addr in agents:
            rec["agent"], rec["role"] = addr, "safe"
            break
        if addr in owners:
            rec["agent"], rec["role"] = owners[addr], "owner"
            break
    return rec


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path, st):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def append(path, recs):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def run_once(lcd, st, journal, backfill=False):
    """Один проход. Высота в состоянии двигается только после записи
    журнала: сбой сети посреди прохода — проход повторится целиком."""
    agents = st.setdefault("agents", {})
    after = st.get("height")
    if after is None:
        after = START_HEIGHT if backfill else lcd.height()
    found = {}
    for c in (FACTORY, COLLECTION, ZONE):
        for tx, resp in lcd.txs(c, after):
            found[resp["txhash"]] = (tx, resp)
    batch = sorted(found.values(), key=lambda p: (int(p[1]["height"]),
                                                  p[1]["txhash"]))
    recs = []
    for tx, resp in batch:
        for r in parse_tx(tx, resp, agents):
            if r["kind"] == "name_set":
                enrich_name(r, lcd, agents)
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
                    help="без состояния — с высоты фабрики, а не с текущей")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    env = os.environ
    lcd = Lcd(env.get("AGENTS_LCD") or "http://127.0.0.1:1317")
    journal = env.get("AGENTS_JOURNAL") or "/root/agents-live/agents-journal.jsonl"
    state_path = env.get("AGENTS_STATE") or "/root/agents-live/agents-state.json"
    interval = int(env.get("AGENTS_INTERVAL") or 60)
    st = load_state(state_path)
    while True:
        try:
            recs = run_once(lcd, st, journal, backfill=a.backfill)
            save_state(state_path, st)
            for r in recs:
                log.info("%s %s", r["kind"], r.get("safe") or r.get("name"))
        except Exception as e:  # noqa: BLE001 — сеть: следующий проход
            log.warning("сторож агентов: %s", e)
        if a.once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()
