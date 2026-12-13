#!/usr/bin/env python3
"""Запись резервов всех пулов спота Axiome: раз в 5 минут (systemd timer).

Только чтение, без транзакций. Пишет POOL_WATCH_DIR/prices-YYYYMMDD.jsonl,
одна строка на срез:
    {"t": unix, "lcd": адрес, "pools": {пул: [token1, резерв1, token2, резерв2]}}
Котировки обеих сторон из резервов считает pool_arb_report.py (постоянное
произведение, комиссия пула со входа — так считает сам пул). Комиссия у
пулов разная, она в fees.json.

Список пулов (контракты кода POOL_CODE) и символы токенов обновляются раз в
час: pools.json, names.json. LCD — свой узел, при отказе запасной.

    POOL_WATCH_LCD="http://127.0.0.1:1317,https://axm-lcd.trickle.pro"
    POOL_WATCH_DIR=/root/pool-watch
"""
import base64
import json
import os
import time
import urllib.parse
import urllib.request

LCDS = os.environ.get("POOL_WATCH_LCD",
                      "http://127.0.0.1:1317,https://axm-lcd.trickle.pro").split(",")
DIR = os.environ.get("POOL_WATCH_DIR", "/root/pool-watch")
POOL_CODE = int(os.environ.get("POOL_WATCH_CODE", "2"))


class Lcd:
    def __init__(self, url):
        self.url = url.rstrip("/")
        self.calls = 0

    def get(self, path):
        self.calls += 1
        req = urllib.request.Request(self.url + path,
                                     headers={"User-Agent": "pool-watch"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)

    def smart(self, c, q):
        b = urllib.parse.quote(base64.b64encode(json.dumps(q).encode()).decode())
        return self.get(f"/cosmwasm/wasm/v1/contract/{c}/smart/{b}")["data"]


def pick_lcd():
    for url in LCDS:
        lcd = Lcd(url)
        try:
            lcd.get("/cosmos/base/tendermint/v1beta1/node_info")
            return lcd
        except Exception:  # noqa: BLE001 — следующий
            continue
    raise SystemExit("ни один LCD не ответил")


def fresh(path, age=3600):
    try:
        return time.time() - os.path.getmtime(path) < age
    except OSError:
        return False


def pools(lcd):
    cache = os.path.join(DIR, "pools.json")
    if fresh(cache):
        return json.load(open(cache))
    out, key = [], None
    while True:
        p = f"/cosmwasm/wasm/v1/code/{POOL_CODE}/contracts?pagination.limit=200"
        if key:
            p += "&pagination.key=" + urllib.parse.quote(key)
        d = lcd.get(p)
        out += d.get("contracts", [])
        key = (d.get("pagination") or {}).get("next_key")
        if not key:
            break
    json.dump(out, open(cache, "w"))
    return out


def denom(d):
    return d.get("native") or d.get("cw20")


def update_names(lcd, snap):
    path = os.path.join(DIR, "names.json")
    names = json.load(open(path)) if os.path.exists(path) else {}
    if fresh(path):
        return
    for p in snap.values():
        for tok in (p[0], p[2]):
            if tok in names:
                continue
            if not tok.startswith("axm1"):
                names[tok] = "AXM" if tok == "uaxm" else tok
                continue
            try:
                names[tok] = lcd.smart(tok, {"token_info": {}}).get("symbol", tok[-6:])
            except Exception:  # noqa: BLE001
                names[tok] = tok[-6:]
    json.dump(names, open(path, "w"), ensure_ascii=False)


def update_fees(lcd, snap):
    """Комиссия каждого пула (lp + protocol), доля: у пулов она разная
    (0,12 %, 1,2 %, 2,4 % …). Раз в час — fees.json."""
    path = os.path.join(DIR, "fees.json")
    if fresh(path) and os.path.exists(path):
        return
    fees = {}
    for p in snap:
        try:
            f = lcd.smart(p, {"fee": {}})
            fees[p] = (float(f.get("lp_fee_percent", 0)) +
                       float(f.get("protocol_fee_percent", 0))) / 100
        except Exception:  # noqa: BLE001
            continue
    json.dump(fees, open(path, "w"))


def main():
    os.makedirs(DIR, exist_ok=True)
    lcd = pick_lcd()
    snap = {}
    for p in pools(lcd):
        try:
            i = lcd.smart(p, {"info": {}})
            snap[p] = [denom(i["token1_denom"]), i["token1_reserve"],
                       denom(i["token2_denom"]), i["token2_reserve"]]
        except Exception:  # noqa: BLE001 — один пул не повод терять срез
            continue
    update_names(lcd, snap)
    update_fees(lcd, snap)
    t = int(time.time())
    day = time.strftime("%Y%m%d", time.gmtime(t))
    with open(os.path.join(DIR, f"prices-{day}.jsonl"), "a") as f:
        f.write(json.dumps({"t": t, "lcd": lcd.url, "calls": lcd.calls,
                            "pools": snap}) + "\n")


if __name__ == "__main__":
    main()
