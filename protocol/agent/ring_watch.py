#!/usr/bin/env python3
"""Сторож колец без AXM: только чтение, без ключей и транзакций.

Круги арбитража через AXM бот уже видит все: выгодность круга не зависит
от того, с какого токена его начать. Новые связки дадут только кольца,
которые совсем не заходят в AXM (например, USDC→AUSD→CLX→RIP→…→USDC).
Сейчас таких на Axiome нет: пулы без AXM образуют дерево.

Сторож раз в `interval` секунд:
  * собирает пулы всех кодов с интерфейсом пула spot (Axiome Spot — код 2,
    Trickle — 304 и 260, POOO, ASH, AloePump; раз в `discover_every` ищет
    новые такие коды среди всех кодов цепочки);
  * строит граф токенов без AXM из пулов глубже `min_depth_axm`;
  * ищет простые кольца до `max_hops` шагов и пишет в журнал запись,
    когда появляется кольцо, которого не было в прошлый раз.

Первый запуск записывает уже существующие кольца как `baseline`; дальше
каждое новое — `ring_new`, исчезнувшее — `ring_gone`. В канал ничего не
отправляется: только файл `alerts.jsonl`.

    python3 ring_watch.py [--once] [--dir /root/ring-watch] [--lcd URL]
"""

import argparse
import base64
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import routes  # noqa: E402

AXM = routes.AXM
DEFAULTS = {
    "lcd": "http://127.0.0.1:1317",
    "dir": "/root/ring-watch",
    "interval": 600,
    "discover_every": 86400,
    "pool_codes": [2, 304, 260, 238, 354, 110, 117],
    "min_depth_axm": 100,
    "max_hops": 6,
}
log = logging.getLogger("ring_watch")


class Lcd:
    def __init__(self, base, timeout=30):
        self.base, self.timeout = base.rstrip("/"), timeout

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            return {"error": e.code}

    def smart(self, contract, msg):
        q = base64.b64encode(json.dumps(msg).encode()).decode()
        d = self.get(f"/cosmwasm/wasm/v1/contract/{contract}/smart/{q}")
        return d.get("data") if isinstance(d, dict) else None

    def paged(self, path, field):
        out, key = [], None
        while True:
            sep = "&" if "?" in path else "?"
            p = f"{path}{sep}pagination.limit=500"
            if key:
                p += "&pagination.key=" + urllib.parse.quote(key)
            d = self.get(p)
            out += d.get(field) or []
            key = (d.get("pagination") or {}).get("next_key")
            if not key:
                return out

    def codes(self):
        return [int(c["code_id"]) for c in self.paged("/cosmwasm/wasm/v1/code", "code_infos")]

    def contracts(self, code):
        return self.paged(f"/cosmwasm/wasm/v1/code/{int(code)}/contracts", "contracts")


def pool_info(lcd, addr):
    """[token1, резерв1, token2, резерв2] или None, если это не пул."""
    i = lcd.smart(addr, {"info": {}})
    if not isinstance(i, dict) or "token1_reserve" not in i:
        return None
    dn = lambda x: (x or {}).get("native") or (x or {}).get("cw20")
    t1, t2 = dn(i.get("token1_denom")), dn(i.get("token2_denom"))
    if not t1 or not t2:
        return None
    return [t1, int(i["token1_reserve"]), t2, int(i["token2_reserve"])]


def pool_fee(lcd, addr):
    f = lcd.smart(addr, {"fee": {}}) or {}
    try:
        return (float(f.get("lp_fee_percent", 0)) +
                float(f.get("protocol_fee_percent", 0))) / 100
    except (TypeError, ValueError):
        return routes.DEFAULT_FEE


def discover(lcd, known, skip):
    """Новые коды пулов: у кода есть контракт, отвечающий на `info` резервами.
    `skip` — коды, уже проверенные и оказавшиеся не пулами."""
    found = []
    for code in lcd.codes():
        if code in known or code in skip:
            continue
        cs = lcd.contracts(code)
        if cs and pool_info(lcd, cs[0]) is not None:
            found.append(code)
        else:
            skip.add(code)
    return found


def ring_key(route):
    return "|".join(sorted(h.pool for h in route))


def rings(snap, fees, min_depth, max_hops=6):
    """Простые кольца без AXM из достаточно глубоких пулов: ключ → описание."""
    depth = routes.liquidity(snap, AXM)
    deep = {p for p, v in depth.items() if v >= min_depth}
    graph = routes.edges(snap, fees, deep)
    sub = {t: [h for h in hs if h.got != AXM] for t, hs in graph.items() if t != AXM}
    out = {}
    for start in sorted(sub):
        for route in routes.cycles(sub, start, 2, max_hops):
            k = ring_key(route)
            if k in out:
                continue
            a, b, _ = routes.curve_of(route)
            out[k] = {"tokens": [start] + [h.got for h in route],
                      "pools": [h.pool for h in route],
                      "fees": [round(h.fee, 4) for h in route],
                      "depth_axm": [round(depth.get(h.pool, 0) / 1e6, 1) for h in route],
                      "edge": round(a / b, 6)}      # > 1 — круг выгоден сейчас
    return out


class Watch:
    def __init__(self, cfg, lcd=None, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.lcd = lcd or Lcd(cfg["lcd"])
        os.makedirs(cfg["dir"], exist_ok=True)
        self.state_path = os.path.join(cfg["dir"], "state.json")
        self.alerts_path = os.path.join(cfg["dir"], "alerts.jsonl")
        self.state = self._load()

    def _load(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    def alert(self, kind, **data):
        rec = dict(t=int(self.clock()), kind=kind, **data)
        with open(self.alerts_path, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log.info("%s %s", kind, json.dumps(data, ensure_ascii=False)[:300])

    def codes(self):
        st = self.state
        codes = sorted(set(self.cfg["pool_codes"]) | set(st.get("extra_codes", [])))
        if self.clock() - st.get("discovered_at", 0) >= int(self.cfg["discover_every"]):
            skip = set(st.get("not_pool_codes", []))
            first = "discovered_at" not in st
            new = discover(self.lcd, set(codes), skip)
            for c in new:
                self.alert("baseline_code" if first else "pool_code_new", code=c)
            st["extra_codes"] = sorted(set(st.get("extra_codes", [])) | set(new))
            st["not_pool_codes"] = sorted(skip)
            st["discovered_at"] = int(self.clock())
            codes = sorted(set(codes) | set(new))
        return codes

    def snapshot(self, codes):
        snap, fees, where = {}, {}, {}
        cache = self.state.setdefault("fees", {})
        for code in codes:
            for addr in self.lcd.contracts(code):
                p = pool_info(self.lcd, addr)
                if p is None:
                    continue
                snap[addr], where[addr] = p, code
                if addr not in cache:
                    cache[addr] = pool_fee(self.lcd, addr)
                fees[addr] = cache[addr]
        return snap, fees, where

    def step(self):
        codes = self.codes()
        snap, fees, where = self.snapshot(codes)
        found = rings(snap, fees, float(self.cfg["min_depth_axm"]) * 1e6,
                      int(self.cfg["max_hops"]))
        for r in found.values():
            r["codes"] = [where.get(p) for p in r["pools"]]
        first = "rings" not in self.state
        old = set(self.state.get("rings", []))
        for k in sorted(set(found) - old):
            self.alert("baseline" if first else "ring_new", **found[k])
        for k in sorted(old - set(found)):
            self.alert("ring_gone", pools=k.split("|"))
        self.state["rings"] = sorted(found)
        self.state["checked_at"] = int(self.clock())
        self.state["pools"] = len(snap)
        self._save()
        log.info("пулов %d (коды %s), колец без AXM %d", len(snap), codes, len(found))
        return found

    def run(self, once=False):
        while True:
            try:
                self.step()
            except Exception as e:          # сеть, LCD — повторим позже
                log.warning("ошибка шага: %s", e)
            if once:
                return
            time.sleep(int(self.cfg["interval"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--config")
    ap.add_argument("--dir")
    ap.add_argument("--lcd")
    a = ap.parse_args(argv)
    cfg = dict(DEFAULTS)
    if a.config:
        with open(a.config) as f:
            cfg.update(json.load(f))
    for k in ("dir", "lcd"):
        if getattr(a, k):
            cfg[k] = getattr(a, k)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Watch(cfg).run(once=a.once)


if __name__ == "__main__":
    main()
