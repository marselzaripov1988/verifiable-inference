#!/usr/bin/env python3
"""Окна арбитража по записям pool_watch.py. Только расчёт, без транзакций.

    python3 pool_arb_report.py [YYYYMMDD] [-o report.md]

Круги:
  * AXM → A → B → AXM — через пул A/B без AXM;
  * AXM → A → AXM — купить A в одном пуле к AXM, продать в другом (если у
    токена несколько пулов к AXM).
Пул — постоянное произведение, комиссия пула со входа (так считает сам пул:
сверено с его котировкой до единицы). Комиссия у пулов разная (0,12 %,
1,2 %, 2,4 % …) — из fees.json, которую пишет pool_watch.py; нет записи —
FEE. Газ — GAS_TX за транзакцию. Для каждого среза
берётся лучший размер входа из SIZES. Окно — подряд идущие срезы с
выигрышем не меньше MIN_GAIN; его длительность — от первого до последнего
среза окна плюс шаг записи.
"""
import glob
import json
import os
import sys
import time

DIR = os.environ.get("POOL_WATCH_DIR", "/root/pool-watch")
AXM = "uaxm"
FEE = 0.012
GAS_TX = 0.0007              # AXM за транзакцию через свой узел (газ 0.0025uaxm)
SIZES = [1, 10, 50, 100]
GRID = [1, 2, 5, 10, 20, 30, 50, 75, 100, 150, 200]
MIN_GAIN = 0.01              # AXM
STEP = 300                   # с, шаг записи


FEES = {}                    # пул → комиссия (доля), из fees.json


def out(x_in, r_in, r_out, fee):
    x = x_in * (1 - fee)
    return r_out * x / (r_in + x)


def swap(pool, frm, amount):
    """pool — (адрес, [token1, резерв1, token2, резерв2])."""
    addr, p = pool
    fee = FEES.get(addr, FEE)
    t1, r1, r2 = p[0], int(p[1]), int(p[3])
    return out(amount, r1, r2, fee) if frm == t1 else out(amount, r2, r1, fee)


def live(p):
    return int(p[1]) > 0 and int(p[3]) > 0


def loops(snap):
    """{имя: (функция «вход AXM → выход AXM», число транзакций)}."""
    axm = {}
    for addr, p in snap.items():
        if p[0] == AXM and live(p):
            axm.setdefault(p[2], []).append((addr, p))
    res = {}
    for addr, p in snap.items():
        a, b = p[0], p[2]
        if AXM in (a, b) or not live(p):
            continue
        mid = (addr, p)
        for x, y in ((a, b), (b, a)):
            if x in axm and y in axm:
                px, py = axm[x][0], axm[y][0]
                res[(x, y, None)] = (lambda n, px=px, mid=mid, py=py, x=x, y=y:
                                     swap(py, y, swap(mid, x, swap(px, AXM, n))), 3)
    for tok, lst in axm.items():
        for i, e1 in enumerate(lst):
            for e2 in lst[i + 1:]:
                for pa, pb in ((e1, e2), (e2, e1)):
                    tag = pa[0][-6:] + "→" + pb[0][-6:]
                    res[(tok, None, tag)] = (lambda n, pa=pa, pb=pb, tok=tok:
                                             swap(pb, tok, swap(pa, AXM, n)), 2)
    return res


def gain(fn, txs, size):
    n = size * 1e6
    return fn(n) / 1e6 - size - txs * GAS_TX


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    outp = sys.argv[sys.argv.index("-o") + 1] if "-o" in sys.argv else None
    if outp in args:
        args.remove(outp)
    pat = f"prices-{args[0]}.jsonl" if args else "prices-*.jsonl"
    files = sorted(glob.glob(os.path.join(DIR, pat)))
    try:
        names = json.load(open(os.path.join(DIR, "names.json")))
    except OSError:
        names = {}
    try:
        FEES.update(json.load(open(os.path.join(DIR, "fees.json"))))
    except OSError:
        pass
    nm = lambda d: names.get(d, d[-6:])
    stat, snaps, ts = {}, 0, []
    for fn in files:
        for line in open(fn):
            r = json.loads(line)
            snaps += 1
            ts.append(r["t"])
            for key, (f, txs) in loops(r["pools"]).items():
                x, y, tag = key
                name = (f"AXM→{nm(x)}→{nm(y)}→AXM" if y else
                        f"AXM→{nm(x)}→AXM (пулы {tag})")
                best = max(((gain(f, txs, s), s) for s in GRID))
                st = stat.setdefault(name, {"n": 0, "win": 0, "max": (0, 0),
                                            "sizes": {s: 0.0 for s in SIZES},
                                            "ep": [], "open": None})
                st["n"] += 1
                if best[0] >= MIN_GAIN:
                    st["win"] += 1
                    st["max"] = max(st["max"], best)
                    for s in SIZES:
                        st["sizes"][s] = max(st["sizes"][s], gain(f, txs, s))
                    if st["open"] is None:
                        st["open"] = [r["t"], r["t"]]
                    else:
                        st["open"][1] = r["t"]
                elif st["open"] is not None:
                    st["ep"].append(st["open"])
                    st["open"] = None
    when = lambda t: time.strftime("%d.%m %H:%M", time.gmtime(t))
    lines = [f"# Окна арбитража на споте Axiome", "",
             f"Срезов: {snaps}" + (f", с {when(ts[0])} по {when(ts[-1])} UTC" if ts else "") +
             f". Комиссия — своя у каждого пула (из fees.json, по умолчанию "
             f"{FEE * 100:g} %), газ {GAS_TX} AXM за транзакцию, "
             f"окно — выигрыш от {MIN_GAIN} AXM.", ""]
    rows = []
    for name, st in stat.items():
        if st["open"] is not None:
            st["ep"].append(st["open"])
        if not st["win"]:
            continue
        durs = [(b - a + STEP) / 60 for a, b in st["ep"]]
        rows.append((st["win"], name, st, durs))
    if rows:
        lines += ["| Круг | В плюсе, срезов | Окон | Окно, мин (сред./макс.) | Макс. выигрыш | " +
                  " | ".join(f"на {s} AXM" for s in SIZES) + " |",
                  "|---|---|---|---|---|" + "---|" * len(SIZES)]
        for _, name, st, durs in sorted(rows, key=lambda r: -r[0]):
            lines.append(
                f"| {name} | {st['win']} из {st['n']} ({st['win'] * 100 // st['n']} %) | "
                f"{len(durs)} | {sum(durs) / len(durs):.0f} / {max(durs):.0f} | "
                f"+{st['max'][0]:.3f} AXM на {st['max'][1]} AXM | " +
                " | ".join(f"{st['sizes'][s]:+.3f}" for s in SIZES) + " |")
    else:
        lines.append("Окон не было.")
    quiet = sorted(n for n, st in stat.items() if not st["win"])
    if quiet:
        lines += ["", f"Без окон ({len(quiet)}): " + ", ".join(quiet)]
    text = "\n".join(lines) + "\n"
    if outp:
        open(outp, "w", encoding="utf-8").write(text)
    print(text)


if __name__ == "__main__":
    main()
