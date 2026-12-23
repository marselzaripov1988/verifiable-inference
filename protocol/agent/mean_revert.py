#!/usr/bin/env python3
"""Возврат к среднему без сделок: что сделал бы агент в пулах AXM/X.

Только чтение. Раз в `interval` секунд читает резервы выбранных пулов
AXM/X. Если с прошлого замера токен X подешевел к AXM на `threshold` и
больше, агент «покупает» X за AXM: лот подбирается по кривой пула так,
чтобы выигрыш при возврате цены к прежней был наибольшим (не больше
`max_lot` AXM и `pool_share` пула), и вход делается, только если этот
выигрыш больше газа двух обменов. Выход — когда цена вернулась к прежней
с допуском `exit_band` или прошло `max_hold_h` часов. Потолок открытой
позиции на токен — `cap_per_token` AXM.

Транзакций нет: всё пишется в журнал (jsonl). Это спот-торговля с
рыночным риском, а не арбитраж.
"""
import argparse
import json
import logging
import time
import urllib.request
import base64

log = logging.getLogger("mean_revert")

DEFAULTS = {
    "rest": "http://127.0.0.1:1317",
    "pools": {},                   # имя → адрес пула AXM/X (AXM — token1)
    "interval": 30,
    "threshold": 0.03,             # падение X к AXM за замер
    "exit_band": 0.005,            # возврат к прежней цене с допуском
    "max_hold_h": 24,
    "max_lot": 500.0,              # AXM
    "pool_share": 0.005,           # доля AXM в пуле
    "cap_per_token": 1000.0,       # AXM в открытой позиции на токен
    "gas_axm": 0.97,               # один обмен через сейф
    "journal": "mr-journal.jsonl",
    "state": "mr-state.json",
}


def out(a, r_in, r_out, fee):
    """Выход обмена в пуле x·y=k с комиссией."""
    a = a * (1 - fee)
    return r_out * a / (r_in + a)


def best_lot(r1, r2, f1, f2, fee, cap):
    """Лот AXM (мин. ед.) с наибольшим выигрышем: купить X сейчас по
    резервам (r1, r2), продать по прежним (f1, f2). Возвращает (лот,
    выигрыш)."""
    gain = lambda a: out(out(a, r1, r2, fee), f2, f1, fee) - a
    lo, hi = 0.0, float(cap)
    for _ in range(100):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if gain(m1) < gain(m2):
            lo = m1
        else:
            hi = m2
    return lo, gain(lo)


class MeanRevert:
    def __init__(self, cfg, read_pool, clock=time.time):
        self.cfg, self.read_pool, self.clock = cfg, read_pool, clock
        self.last = {}         # имя → [r1, r2]
        self.pos = {}          # имя → позиция
        self.stats = {"entries": 0, "exits": 0, "pnl": 0.0}
        self._load()

    # --- состояние и журнал ------------------------------------------------
    def _load(self):
        try:
            with open(self.cfg["state"]) as f:
                st = json.load(f)
            self.last, self.pos = st.get("last", {}), st.get("pos", {})
            self.stats.update(st.get("stats", {}))
        except (OSError, ValueError):
            pass

    def _save(self):
        with open(self.cfg["state"], "w") as f:
            json.dump({"last": self.last, "pos": self.pos, "stats": self.stats}, f)

    def journal(self, kind, **kw):
        rec = {"t": int(self.clock()), "kind": kind, "dry_run": True}
        rec.update(kw)
        with open(self.cfg["journal"], "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    # --- шаг ---------------------------------------------------------------
    def step(self):
        now = self.clock()
        gas = float(self.cfg["gas_axm"]) * 1e6
        for name, pool in self.cfg["pools"].items():
            try:
                r1, r2, fee = self.read_pool(pool)
            except Exception as e:          # noqa: BLE001  пул недоступен — дальше
                log.warning("пул %s: %s", name, e)
                continue
            p = self.pos.get(name)
            if p:
                a1, a2 = r1 + p["d1"], r2 + p["d2"]
                timeout = now - p["t"] >= float(self.cfg["max_hold_h"]) * 3600
                back = a1 / a2 >= p["fair"] * (1 - float(self.cfg["exit_band"]))
                if timeout or back:
                    got = out(p["x"], a2, a1, fee)
                    pnl = got - p["axm"] - 2 * gas
                    self.stats["exits"] += 1
                    self.stats["pnl"] += pnl / 1e6
                    self.journal("exit", token=name, pool=pool,
                                 why="время" if timeout and not back else "цена вернулась",
                                 axm_in=round(p["axm"] / 1e6, 3),
                                 axm_out=round(got / 1e6, 3),
                                 gas=round(2 * gas / 1e6, 3),
                                 pnl=round(pnl / 1e6, 3),
                                 held_h=round((now - p["t"]) / 3600, 2))
                    del self.pos[name]
            prev = self.last.get(name)
            self.last[name] = [r1, r2]
            if not prev or name in self.pos:
                continue
            f1, f2 = prev
            fair, price = f1 / f2, r1 / r2          # AXM за единицу X
            move = price / fair - 1
            if move > -float(self.cfg["threshold"]):
                continue
            cap = min(float(self.cfg["max_lot"]) * 1e6,
                      r1 * float(self.cfg["pool_share"]),
                      float(self.cfg["cap_per_token"]) * 1e6)
            lot, gain = best_lot(r1, r2, f1, f2, fee, cap)
            if lot <= 0 or gain <= 2 * gas:
                self.journal("skip", token=name, pool=pool, move=round(move * 100, 2),
                             why="выигрыш при возврате меньше газа двух обменов",
                             gain=round(gain / 1e6, 3))
                continue
            x = out(lot, r1, r2, fee)
            self.pos[name] = {"t": now, "axm": lot, "x": x, "d1": lot, "d2": -x,
                              "fair": fair}
            self.stats["entries"] += 1
            self.journal("enter", token=name, pool=pool, move=round(move * 100, 2),
                         axm=round(lot / 1e6, 3), expect=round(gain / 1e6, 3),
                         fee=fee)
        self._save()


# --- чтение пулов -----------------------------------------------------------
def lcd_reader(rest):
    fees = {}

    def smart(pool, q):
        b = base64.b64encode(json.dumps(q).encode()).decode()
        with urllib.request.urlopen(f"{rest}/cosmwasm/wasm/v1/contract/{pool}/smart/{b}",
                                    timeout=20) as r:
            return json.load(r)["data"]

    def read(pool):
        i = smart(pool, {"info": {}})
        if (i["token1_denom"].get("native") or "") != "uaxm":
            raise ValueError("в пуле AXM не первый токен")
        if pool not in fees:
            f = smart(pool, {"fee": {}})
            fees[pool] = (float(f.get("lp_fee_percent", 0)) +
                          float(f.get("protocol_fee_percent", 0))) / 100
        return int(i["token1_reserve"]), int(i["token2_reserve"]), fees[pool]
    return read


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(a.config) as f:
        cfg = dict(DEFAULTS, **json.load(f))
    bot = MeanRevert(cfg, lcd_reader(cfg["rest"]))
    log.info("без сделок: %s пулов, порог %.1f %%", len(cfg["pools"]), cfg["threshold"] * 100)
    while True:
        bot.step()
        if a.once:
            return
        time.sleep(int(cfg["interval"]))


if __name__ == "__main__":
    main()
