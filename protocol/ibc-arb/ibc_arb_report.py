#!/usr/bin/env python3
"""Окна межсетевого арбитража по записям pool_watch.py двух сетей.

Только расчёт, без транзакций. Обе сети пишет тот же pool_watch.py
(протокол/agent), каждой свой каталог: у сети B (форк CrossFi со спотом
на контрактах Axiome SPOT, или любая сеть с пулами того же кода) — свой
POOL_WATCH_LCD и POOL_WATCH_DIR.

    python3 ibc_arb_report.py ibc-arb.json [YYYYMMDD] [-o report.md]

Конфиг (пример — ibc-arb.example.json):
    a, b        — {"name", "dir", "gas"}: каталог записей и газ сделки в AXM;
    assets      — {номинал в A: номинал в B}; AXM обязателен (uaxm → ibc/…
                  в B), счёт ведётся в AXM;
    ibc_cost    — AXM за один IBC-перевод (газ отправки + плата релееру);
    rebalance_every — после скольких сделок перегоняем запасы обратно;
    latency     — с, перевод по IBC до зачисления в другой сети;
    min_gain    — AXM, ниже — не окно.

Два способа, оба на пулах AXM/X, которые есть в обеих сетях:

  * запасы (основной): у агента заранее лежат AXM и X в обеих сетях. В
    дешёвой сети покупаем X за AXM, в дорогой одновременно продаём столько
    же X за AXM. Цену в момент сделки мы видим в обеих сетях — риска
    перевода нет. Запасы расходятся; раз в rebalance_every сделок два
    перевода IBC (X туда, AXM обратно) возвращают их — их цена делится на
    сделки.
  * перевод: купить X в A, перевести по IBC, продать в B через latency
    секунд — по срезу B, который наступил после зачисления. Капитала нужно
    вдвое меньше, но за время перевода окно может закрыться: отчёт
    показывает, как часто оно ещё открыто.

Пул — постоянное произведение, комиссия пула со входа (как в
pool_arb_report.py, сверено с котировкой пула), комиссии из fees.json
каждой сети.
"""
import glob
import json
import os
import sys
import time

AXM = "uaxm"
FEE = 0.012
GRID = [1, 2, 5, 10, 20, 30, 50, 75, 100, 150, 200, 300, 500]
STEP = 300          # с, шаг записи pool_watch
SKEW = 150          # с, насколько срезы двух сетей могут разойтись


def out(x_in, r_in, r_out, fee):
    x = x_in * (1 - fee)
    return r_out * x / (r_in + x)


def swap(pool, fees, frm, amount):
    """pool — (адрес, [token1, резерв1, token2, резерв2])."""
    addr, p = pool
    fee = fees.get(addr, FEE)
    t1, r1, r2 = p[0], int(p[1]), int(p[3])
    return out(amount, r1, r2, fee) if frm == t1 else out(amount, r2, r1, fee)


def live(p):
    return int(p[1]) > 0 and int(p[3]) > 0


def axm_pools(snap, axm):
    """{токен: лучший по глубине пул к AXM}."""
    res = {}
    for addr, p in snap.items():
        if not live(p) or axm not in (p[0], p[2]):
            continue
        tok = p[2] if p[0] == axm else p[0]
        depth = int(p[1]) if p[0] == axm else int(p[3])
        if tok not in res or depth > res[tok][1]:
            res[tok] = ((addr, p), depth)
    return {t: v[0] for t, v in res.items()}


def leg_pairs(snap_a, snap_b, assets):
    """[(токен в A, пул A, пул B)] для X, у которого есть пул к AXM в обеих."""
    axm_b = assets.get(AXM)
    if not axm_b:
        raise SystemExit("в assets нет AXM: счёт ведётся в AXM")
    pa, pb = axm_pools(snap_a, AXM), axm_pools(snap_b, axm_b)
    res = []
    for tok_a, tok_b in assets.items():
        if tok_a == AXM:
            continue
        if tok_a in pa and tok_b in pb:
            res.append((tok_a, tok_b, pa[tok_a], pb[tok_b]))
    return res


def round_trip(buy, sell, fees_buy, fees_sell, x_buy, x_sell, axm_buy, axm_sell, n):
    """AXM, полученные за n AXM: купить X в пуле buy, продать в пуле sell."""
    x = swap(buy, fees_buy, axm_buy, n)
    return swap(sell, fees_sell, x_sell, x), x


def best(fn, cost):
    """(выигрыш в AXM, вход в AXM) лучший по сетке, вход и выход в uaxm."""
    top = (float("-inf"), 0)
    for s in GRID:
        g = fn(s * 1e6) / 1e6 - s - cost
        top = max(top, (g, s))
    return top


def transfer_gain(buy, fbuy, abuy, sell_addr, fsell, xsell, sell_snaps, t_arrive,
                  size, cost):
    """Итог в AXM способа «перевод» или None, если среза после зачисления нет."""
    later = nearest(sell_snaps, t_arrive, after=True)
    p = later and later[1].get(sell_addr)
    if not p or not live(p):
        return None
    x = swap(buy, fbuy, abuy, size * 1e6)
    return swap((sell_addr, p), fsell, xsell, x) / 1e6 - size - cost


class Chain:
    def __init__(self, cfg, axm):
        self.name = cfg.get("name", "?")
        self.dir = cfg["dir"]
        self.gas = float(cfg.get("gas", 0.0007))
        self.axm = axm
        try:
            self.fees = json.load(open(os.path.join(self.dir, "fees.json")))
        except OSError:
            self.fees = {}
        try:
            self.names = json.load(open(os.path.join(self.dir, "names.json")))
        except OSError:
            self.names = {}

    def snaps(self, day=None):
        pat = f"prices-{day}.jsonl" if day else "prices-*.jsonl"
        res = []
        for fn in sorted(glob.glob(os.path.join(self.dir, pat))):
            for line in open(fn):
                r = json.loads(line)
                res.append((r["t"], r["pools"]))
        res.sort(key=lambda x: x[0])
        return res


def nearest(snaps, t, after=False):
    """Срез B к моменту t: ближайший в пределах SKEW, либо (after) первый
    не раньше t."""
    if after:
        for ts, s in snaps:
            if ts >= t:
                return ts, s
        return None
    cand = min(snaps, key=lambda x: abs(x[0] - t), default=None)
    if cand and abs(cand[0] - t) <= SKEW:
        return cand
    return None


def analyse(cfg, a, b, day=None):
    assets = cfg["assets"]
    ibc_cost = float(cfg.get("ibc_cost", 0.02))
    every = max(1, int(cfg.get("rebalance_every", 10)))
    lat = int(cfg.get("latency", 60))
    min_gain = float(cfg.get("min_gain", 0.01))
    inv_cost = a.gas + b.gas + 2 * ibc_cost / every
    tr_cost = a.gas + b.gas + ibc_cost
    sa, sb = a.snaps(day), b.snaps(day)
    stat = {}
    for t, snap_a in sa:
        nb = nearest(sb, t)
        if not nb:
            continue
        snap_b = nb[1]
        for tok_a, tok_b, pool_a, pool_b in leg_pairs(snap_a, snap_b, assets):
            name = a.names.get(tok_a, tok_a[-6:])
            # A → B: купить в A, продать в B; B → A — наоборот.
            dirs = (
                (f"{name}: купить в {a.name}, продать в {b.name}",
                 pool_a, a.fees, tok_a, AXM, pool_b, b.fees, tok_b, b.axm, sb),
                (f"{name}: купить в {b.name}, продать в {a.name}",
                 pool_b, b.fees, tok_b, b.axm, pool_a, a.fees, tok_a, AXM, sa),
            )
            for key, buy, fbuy, xbuy, abuy, sell, fsell, xsell, asell, sell_snaps in dirs:
                fn = lambda n: round_trip(buy, sell, fbuy, fsell, xbuy, xsell,
                                          abuy, asell, n)[0]
                g, size = best(fn, inv_cost)
                st = stat.setdefault(key, {"n": 0, "win": 0, "max": (0, 0), "ep": [],
                                           "open": None, "tr_try": 0, "tr_ok": 0,
                                           "tr_sum": 0.0})
                st["n"] += 1
                if g >= min_gain:
                    st["win"] += 1
                    st["max"] = max(st["max"], (g, size))
                    st["open"] = [t, t] if st["open"] is None else [st["open"][0], t]
                    # Перевод: купили сейчас, X идёт по IBC, продаём по первому
                    # срезу продающей сети после зачисления.
                    gt = transfer_gain(buy, fbuy, abuy, sell[0], fsell, xsell,
                                       sell_snaps, t + lat, size, tr_cost)
                    if gt is not None:
                        st["tr_try"] += 1
                        st["tr_sum"] += gt
                        st["tr_ok"] += gt >= min_gain
                elif st["open"] is not None:
                    st["ep"].append(st["open"])
                    st["open"] = None
    for st in stat.values():
        if st["open"] is not None:
            st["ep"].append(st["open"])
            st["open"] = None
    return stat, len(sa), len(sb), inv_cost, tr_cost


def render(cfg, a, b, res):
    stat, na, nb, inv_cost, tr_cost = res
    L = [f"# Межсетевые окна: {a.name} ↔ {b.name}", "",
         f"Срезов: {na} в {a.name}, {nb} в {b.name}. Способ «запасы»: газ двух сделок и "
         f"доля перегона запасов — {inv_cost:.4f} AXM на сделку. Способ «перевод»: "
         f"{tr_cost:.4f} AXM, продажа через {cfg.get('latency', 60)} с. "
         f"Окно — выигрыш от {cfg.get('min_gain', 0.01)} AXM.", ""]
    rows = [(k, st) for k, st in stat.items() if st["win"]]
    if rows:
        L += ["| Направление | В плюсе, срезов | Окон | Окно, мин (сред./макс.) | "
              "Макс. выигрыш (запасы) | Перевод: окно дожило | Перевод: средний итог |",
              "|---|---|---|---|---|---|---|"]
        for k, st in sorted(rows, key=lambda r: -r[1]["win"]):
            durs = [(e - s + STEP) / 60 for s, e in st["ep"]] or [STEP / 60]
            tr = (f"{st['tr_ok']} из {st['tr_try']}" if st["tr_try"] else "нет среза")
            avg = (f"{st['tr_sum'] / st['tr_try']:+.3f} AXM" if st["tr_try"] else "—")
            L.append(f"| {k} | {st['win']} из {st['n']} ({st['win'] * 100 // st['n']} %) | "
                     f"{len(st['ep'])} | {sum(durs) / len(durs):.0f} / {max(durs):.0f} | "
                     f"+{st['max'][0]:.3f} AXM на {st['max'][1]} AXM | {tr} | {avg} |")
    else:
        L.append("Окон не было." if stat else
                 "Общих пар AXM/X в двух сетях нет: проверьте assets и записи обеих сетей.")
    return "\n".join(L) + "\n"


def main(argv):
    if not argv:
        raise SystemExit(__doc__)
    outp = None
    if "-o" in argv:
        i = argv.index("-o")
        outp = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    cfg = json.load(open(argv[0]))
    day = argv[1] if len(argv) > 1 else None
    a = Chain(cfg["a"], AXM)
    b = Chain(cfg["b"], cfg["assets"][AXM])
    text = render(cfg, a, b, analyse(cfg, a, b, day))
    if outp:
        open(outp, "w", encoding="utf-8").write(text)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
