#!/usr/bin/env python3
"""Маршруты арбитража по пулам спота Axiome: поиск кругов в 2–4 шага и
лучший объём входа. Только расчёт, без сети и без транзакций.

Пул спота — постоянное произведение, комиссия берётся со входа (так считает
сам пул, сверено с его котировкой в pool_arb_report.py):

    выход(x) = R_out · g·x / (R_in + g·x),   g = 1 − комиссия

Такая функция — дробно-линейная: A·x / (B + C·x). Композиция двух таких
функций снова такая же, поэтому весь круг из 2–4 шагов сводится к трём
числам (A, B, C) без приближений:

    f2(f1(x)) = A1·A2·x / (B1·B2 + (B2·C1 + C2·A1)·x)

Отсюда точно:
  * круг выгоден хоть на каком-то объёме, только если A > B (наклон в нуле
    больше 1: произведение курсов с комиссиями больше 1);
  * лучший объём x* = (√(A·B) − B) / C, выигрыш f(x*) − x*.

Срез пулов — словарь как в pool_watch.py:
    {пул: [token1, резерв1, token2, резерв2]},  комиссии {пул: доля}.

Бэктест по записям pool_watch.py:

    python3 routes.py [YYYYMMDD] [--dir /root/pool-watch] [--gas 0.0007]
                      [--max-hops 4] [--min-gain 0.01] [-o report.md]
"""

import glob
import json
import math
import os
import sys
import time

AXM = "uaxm"
DEFAULT_FEE = 0.012


# --- один пул и круг --------------------------------------------------------

def hop_curve(reserve_in, reserve_out, fee):
    """(A, B, C) одного свопа: выход(x) = A·x / (B + C·x)."""
    g = 1.0 - fee
    return (reserve_out * g, float(reserve_in), g)


def compose(f1, f2):
    """Сначала f1, потом f2. Числа делятся на B, чтобы не расти."""
    a1, b1, c1 = f1
    a2, b2, c2 = f2
    a, b, c = a1 * a2, b1 * b2, b2 * c1 + c2 * a1
    return (a / b, 1.0, c / b)


def apply(curve, x):
    a, b, c = curve
    return a * x / (b + c * x)


def best_input(curve):
    """Лучший объём входа и выигрыш на нём (в единицах входа). Невыгодный
    круг — (0, 0)."""
    a, b, c = curve
    if a <= b or c <= 0:
        return 0.0, 0.0
    x = (math.sqrt(a * b) - b) / c
    return x, apply(curve, x) - x


def swap_exact(reserve_in, reserve_out, fee, x):
    """Выход свопа в целых, с округлением вниз, как у пула."""
    xg = int(x) * (1.0 - fee)
    return int(reserve_out * xg // (reserve_in + xg))


# --- ликвидность ------------------------------------------------------------

def prices(snap, start=AXM):
    """Цена токена в стартовом активе по самому глубокому его пулу к нему."""
    best = {}
    for p in snap.values():
        t1, r1, t2, r2 = p[0], int(p[1]), p[2], int(p[3])
        if r1 <= 0 or r2 <= 0 or start not in (t1, t2) or t1 == t2:
            continue
        tok, r_tok, r_s = (t2, r2, r1) if t1 == start else (t1, r1, r2)
        if r_s > best.get(tok, (0, 0))[0]:
            best[tok] = (r_s, r_s / r_tok)
    out = {t: v[1] for t, v in best.items()}
    out[start] = 1.0
    return out


def liquidity(snap, start=AXM):
    """Глубина каждого пула в мин. ед. стартового актива: обе стороны по
    цене из `prices`. Сторона без цены считается равной другой (пул в
    равновесии); у пула, где не оценить ни одну сторону, глубина 0."""
    px = prices(snap, start)
    out = {}
    for pool, p in snap.items():
        v1 = px.get(p[0])
        v2 = px.get(p[2])
        a = int(p[1]) * v1 if v1 is not None else None
        b = int(p[3]) * v2 if v2 is not None else None
        if a is None and b is None:
            out[pool] = 0
        else:
            out[pool] = int((a if a is not None else b) + (b if b is not None else a))
    return out


# --- граф пулов -------------------------------------------------------------

class Hop:
    """Шаг маршрута: пул, сторона входа, что даём и что получаем."""
    __slots__ = ("pool", "side", "given", "got", "r_in", "r_out", "fee")

    def __init__(self, pool, side, given, got, r_in, r_out, fee):
        self.pool, self.side = pool, side
        self.given, self.got = given, got
        self.r_in, self.r_out, self.fee = r_in, r_out, fee

    def msg(self):
        return {"pool": self.pool, "input": self.side}

    def __repr__(self):
        return f"Hop({self.pool[-6:]}:{self.side})"


def edges(snap, fees, pools=None):
    """Токен → список шагов из него. `pools` — разрешённые пулы (белый
    список сейфа); None — все. Пустые пулы пропускаются."""
    out = {}
    for pool, p in snap.items():
        if pools is not None and pool not in pools:
            continue
        t1, r1, t2, r2 = p[0], int(p[1]), p[2], int(p[3])
        if r1 <= 0 or r2 <= 0 or t1 == t2:
            continue
        fee = float(fees.get(pool, DEFAULT_FEE))
        out.setdefault(t1, []).append(Hop(pool, "token1", t1, t2, r1, r2, fee))
        out.setdefault(t2, []).append(Hop(pool, "token2", t2, t1, r2, r1, fee))
    return out


def cycles(graph, start=AXM, min_hops=2, max_hops=4):
    """Все простые круги из `start` в `start` длиной min_hops…max_hops:
    ни пул, ни промежуточный токен не повторяются (так требует и сейф)."""
    found = []

    def walk(token, path, seen_tokens, seen_pools):
        for h in graph.get(token, ()):
            if h.pool in seen_pools:
                continue
            if h.got == start:
                if len(path) + 1 >= min_hops:
                    found.append(path + [h])
                continue
            if h.got in seen_tokens or len(path) + 1 >= max_hops:
                continue
            walk(h.got, path + [h], seen_tokens | {h.got},
                 seen_pools | {h.pool})

    walk(start, [], {start}, frozenset())
    return found


def curve_of(route):
    c = hop_curve(route[0].r_in, route[0].r_out, route[0].fee)
    for h in route[1:]:
        c = compose(c, hop_curve(h.r_in, h.r_out, h.fee))
    return c


def simulate(route, amount):
    """Пошаговый проход круга в целых. Список выходов каждого шага."""
    outs, x = [], int(amount)
    for h in route:
        x = swap_exact(h.r_in, h.r_out, h.fee, x)
        outs.append(x)
    return outs


def requote(route, snap, fees):
    """Тот же путь (пулы и стороны) на свежих резервах. Пул пропал или
    опустел — None."""
    out = []
    for h in route:
        p = snap.get(h.pool)
        if not p or int(p[1]) <= 0 or int(p[3]) <= 0:
            return None
        r1, r2 = int(p[1]), int(p[3])
        r_in, r_out = (r1, r2) if h.side == "token1" else (r2, r1)
        out.append(Hop(h.pool, h.side, h.given, h.got, r_in, r_out,
                       float(fees.get(h.pool, h.fee))))
    return out


def at_size(route, amount, gas=0):
    """Круг на заданном лоте: Opportunity с точным выходом."""
    return Opportunity(route, int(amount), simulate(route, int(amount))[-1], gas)


class Opportunity:
    """Круг и лучший для него объём с учётом пределов и газа."""

    def __init__(self, route, amount, out, gas):
        self.route, self.amount, self.out, self.gas = route, amount, out, gas

    @property
    def gross(self):
        return self.out - self.amount

    @property
    def net(self):
        return self.gross - self.gas

    def key(self):
        return "|".join(f"{h.pool}:{h.side}" for h in self.route)

    def name(self, names=None):
        nm = (lambda d: (names or {}).get(d) or ("AXM" if d == AXM else d[-6:]))
        return "→".join([nm(self.route[0].given)] + [nm(h.got) for h in self.route])

    def message(self, slippage_bps=50):
        """Сообщение сейфу `{"route": …}`. `min_return` — ожидаемый выход
        минус допуск, но строго больше входа: сейф иначе откажет, и круг в
        минус не пройдёт."""
        floor = int(self.out * (10000 - slippage_bps) // 10000)
        return {"route": {"hops": [h.msg() for h in self.route],
                          "amount": str(self.amount),
                          "min_return": str(max(floor, self.amount + 1))}}


def gas_cost(hops, gas_base, gas_per_hop, gas_price):
    """Оценка газа круга в мин. ед. стартового актива (AXM)."""
    return int((gas_base + gas_per_hop * hops) * gas_price)


def best_routes(snap, fees, start=AXM, pools=None, max_hops=4, cap=None,
                gas=lambda hops: 0, skip_tokens=()):
    """Выгодные круги, лучшие первыми. `cap` — потолок входа (мин. ед.):
    при x* больше потолка берётся потолок, выигрыш на нём меньше, но всё
    ещё положителен, если круг выгоден (функция выпукла вверх)."""
    graph = edges(snap, fees, pools)
    res = []
    for route in cycles(graph, start, 2, max_hops):
        if any(h.got in skip_tokens for h in route[:-1]):
            continue
        x, _ = best_input(curve_of(route))
        if x < 1:
            continue
        amount = int(min(x, cap) if cap else x)
        if amount < 1:
            continue
        out = simulate(route, amount)[-1]
        opp = Opportunity(route, amount, out, gas(len(route)))
        if opp.gross > 0:
            res.append(opp)
    res.sort(key=lambda o: -o.net)
    return res


# --- бэктест по записям pool_watch.py ---------------------------------------

def backtest(files, fees, names, max_hops=4, gas_axm=0.0007, min_gain=0.01,
             step=300, cap_axm=None):
    """Для каждого круга: сколько срезов он был в плюсе после газа, окна
    подряд идущих выгодных срезов, лучший выигрыш и объём."""
    gas = lambda hops: int(gas_axm * 1e6)          # одна транзакция на круг
    cap = int(cap_axm * 1e6) if cap_axm else None
    stat, snaps, ts = {}, 0, []
    for fn in files:
        with open(fn) as f:
            lines = f.readlines()
        for line in lines:
            r = json.loads(line)
            snaps += 1
            ts.append(r["t"])
            seen = set()
            for o in best_routes(r["pools"], fees, max_hops=max_hops, cap=cap,
                                 gas=gas):
                name = o.name(names) + f" ({len(o.route)} ш.)"
                if name in seen:          # тот же путь через другие пулы
                    name += " " + "/".join(h.pool[-4:] for h in o.route)
                seen.add(name)
                st = stat.setdefault(name, {"win": 0, "best": None, "ep": [],
                                            "open": None, "last": -1,
                                            "hops": len(o.route)})
                if o.net / 1e6 >= min_gain:
                    st["win"] += 1
                    if st["best"] is None or o.net > st["best"][0]:
                        st["best"] = (o.net, o.amount)
                    if st["open"] and st["last"] == snaps - 1:
                        st["open"][1] = r["t"]
                    else:
                        if st["open"]:
                            st["ep"].append(st["open"])
                        st["open"] = [r["t"], r["t"]]
                    st["last"] = snaps
    for st in stat.values():
        if st["open"]:
            st["ep"].append(st["open"])
    return stat, snaps, ts


def report(stat, snaps, ts, gas_axm, min_gain, step=300):
    when = lambda t: time.strftime("%d.%m %H:%M", time.gmtime(t))
    lines = ["# Круги арбитража в 2–4 шага на споте Axiome", "",
             f"Срезов: {snaps}" + (f", с {when(ts[0])} по {when(ts[-1])} UTC" if ts else "") +
             f". Газ {gas_axm} AXM за круг (одна транзакция), окно — чистый "
             f"выигрыш от {min_gain} AXM. Объём — лучший для круга (точная "
             f"формула), комиссия каждого пула своя.", ""]
    rows = [(st["win"], n, st) for n, st in stat.items() if st["win"]]
    if not rows:
        lines.append("Выгодных кругов не было.")
        return "\n".join(lines) + "\n"
    lines += ["| Круг | Шагов | В плюсе, срезов | Окон | Окно, мин (сред./макс.) | "
              "Лучший чистый выигрыш | На объёме |",
              "|---|---|---|---|---|---|---|"]
    for win, name, st in sorted(rows, key=lambda r: -r[0])[:40]:
        durs = [(b - a + step) / 60 for a, b in st["ep"]] or [step / 60]
        lines.append(
            f"| {name} | {st['hops']} | {win} из {snaps} ({win * 100 // max(snaps, 1)} %) | "
            f"{len(st['ep'])} | {sum(durs) / len(durs):.0f} / {max(durs):.0f} | "
            f"+{st['best'][0] / 1e6:.4f} AXM | {st['best'][1] / 1e6:.2f} AXM |")
    by_hops = {}
    for _, _, st in rows:
        by_hops[st["hops"]] = by_hops.get(st["hops"], 0) + 1
    lines += ["", "Кругов с окнами по числу шагов: " +
              ", ".join(f"{k} — {v}" for k, v in sorted(by_hops.items()))]
    return "\n".join(lines) + "\n"


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Бэктест кругов в 2–4 шага")
    ap.add_argument("day", nargs="?")
    ap.add_argument("--dir", default=os.environ.get("POOL_WATCH_DIR", "/root/pool-watch"))
    ap.add_argument("--gas", type=float, default=0.0007, help="AXM за круг")
    ap.add_argument("--max-hops", type=int, default=4)
    ap.add_argument("--min-gain", type=float, default=0.01, help="AXM")
    ap.add_argument("--cap", type=float, default=None, help="потолок входа, AXM")
    ap.add_argument("-o", dest="out")
    a = ap.parse_args(argv)
    pat = f"prices-{a.day}.jsonl" if a.day else "prices-*.jsonl"
    files = sorted(glob.glob(os.path.join(a.dir, pat)))
    load = lambda n: json.load(open(os.path.join(a.dir, n))) \
        if os.path.exists(os.path.join(a.dir, n)) else {}
    stat, snaps, ts = backtest(files, load("fees.json"), load("names.json"),
                               a.max_hops, a.gas, a.min_gain, cap_axm=a.cap)
    text = report(stat, snaps, ts, a.gas, a.min_gain)
    if a.out:
        open(a.out, "w", encoding="utf-8").write(text)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
