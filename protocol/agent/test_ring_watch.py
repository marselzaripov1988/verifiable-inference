#!/usr/bin/env python3
"""Проверка сторожа колец без сети.

    python3 test_ring_watch.py
"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ring_watch  # noqa: E402

AXM = "uaxm"
U, S, R, M = "ibc/USDC", "axm1ausd", "axm1rip", "axm1meme"


def pool(t1, r1, t2, r2, lp="1", proto="0.2"):
    nat = lambda t: {"native": t} if t == AXM or t.startswith("ibc/") else {"cw20": t}
    return {"info": {"token1_denom": nat(t1), "token1_reserve": str(r1),
                     "token2_denom": nat(t2), "token2_reserve": str(r2)},
            "fee": {"lp_fee_percent": lp, "protocol_fee_percent": proto}}


class FakeLcd:
    """Коды → контракты → ответы на info/fee. Не пулы отвечают None."""

    def __init__(self, codes):
        self.by_code = codes
        self.calls = 0

    def codes(self):
        return sorted(self.by_code)

    def contracts(self, code):
        return list(self.by_code.get(code, {}))

    def smart(self, addr, msg):
        self.calls += 1
        for pools in self.by_code.values():
            if addr in pools:
                return (pools[addr] or {}).get(next(iter(msg)))
        return None


def base_codes():
    G = 10 ** 12
    return {
        2: {"p_axm_ausd": pool(AXM, G, S, G // 1000),         # 1 AUSD = 1000 AXM
            "p_axm_rip": pool(AXM, G, R, 5 * G),              # 1 RIP = 0.2 AXM
            "p_ausd_rip": pool(S, G // 1000, R, 5 * G)},      # дерево, не кольцо
        304: {"t_rip_meme": pool(R, 5 * G, M, G, proto="25")},
        1: {"cw20_token": None},                              # не пул
    }


class RingWatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.now = [1_000_000]
        self.cfg = dict(ring_watch.DEFAULTS, dir=self.dir, pool_codes=[2, 304],
                        min_depth_axm=100)

    def watch(self, lcd):
        return ring_watch.Watch(self.cfg, lcd=lcd, clock=lambda: self.now[0])

    def alerts(self):
        p = os.path.join(self.dir, "alerts.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f]

    def test_tree_has_no_rings(self):
        found = self.watch(FakeLcd(base_codes())).step()
        self.assertEqual(found, {})
        self.assertEqual([a for a in self.alerts() if "ring" in a["kind"] or a["kind"] == "baseline"], [])

    def test_new_pool_closing_ring_alerts_once(self):
        codes = base_codes()
        w = self.watch(FakeLcd(codes))
        w.step()
        G = 10 ** 12
        codes[304]["t_usdc_ausd"] = pool(U, G // 1000, S, G // 1000)
        codes[304]["t_usdc_rip"] = pool(U, G // 1000, R, 5 * G)
        self.now[0] += 600
        w.step()
        new = [a for a in self.alerts() if a["kind"] == "ring_new"]
        self.assertEqual(len(new), 1)
        r = new[0]
        self.assertNotIn(AXM, r["tokens"])
        self.assertEqual(r["tokens"][0], r["tokens"][-1])
        self.assertEqual(sorted(r["pools"]), ["p_ausd_rip", "t_usdc_ausd", "t_usdc_rip"])
        self.assertIn(304, r["codes"])
        self.now[0] += 600
        w.step()
        self.assertEqual(len([a for a in self.alerts() if a["kind"] == "ring_new"]), 1)

    def test_first_run_marks_existing_rings_as_baseline(self):
        codes = base_codes()
        G = 10 ** 12
        codes[2]["p_usdc_ausd"] = pool(U, G // 1000, S, G // 1000)
        codes[2]["p_usdc_rip"] = pool(U, G // 1000, R, 5 * G)
        self.watch(FakeLcd(codes)).step()
        kinds = [a["kind"] for a in self.alerts()]
        self.assertEqual(kinds.count("baseline"), 1)
        self.assertNotIn("ring_new", kinds)

    def test_shallow_pool_does_not_close_ring(self):
        codes = base_codes()
        w = self.watch(FakeLcd(codes))
        w.step()
        codes[304]["t_usdc_ausd"] = pool(U, 10, S, 10)            # пыль
        codes[304]["t_usdc_rip"] = pool(U, 10, R, 50000)
        self.now[0] += 600
        self.assertEqual(w.step(), {})

    def test_ring_gone(self):
        codes = base_codes()
        G = 10 ** 12
        codes[2]["p_usdc_ausd"] = pool(U, G // 1000, S, G // 1000)
        codes[2]["p_usdc_rip"] = pool(U, G // 1000, R, 5 * G)
        w = self.watch(FakeLcd(codes))
        w.step()
        del codes[2]["p_usdc_rip"]
        self.now[0] += 600
        w.step()
        self.assertEqual([a["kind"] for a in self.alerts()][-1], "ring_gone")

    def test_discovers_new_pool_code_once(self):
        codes = base_codes()
        G = 10 ** 12
        codes[777] = {"x_pool": pool(AXM, G, M, G)}
        w = self.watch(FakeLcd(codes))
        w.step()
        self.assertEqual([a["code"] for a in self.alerts() if a["kind"] == "baseline_code"], [777])
        self.assertIn(1, w.state["not_pool_codes"])
        self.now[0] += 600                     # до следующего поиска далеко
        codes[778] = {"y_pool": pool(AXM, G, M, G)}
        w.step()
        self.assertEqual([a for a in self.alerts() if a["kind"] == "pool_code_new"], [])
        self.now[0] += 86400                   # пора искать снова
        w.step()
        self.assertEqual([a["code"] for a in self.alerts() if a["kind"] == "pool_code_new"], [778])

    def test_fee_sums_lp_and_protocol_and_is_cached(self):
        lcd = FakeLcd(base_codes())
        w = self.watch(lcd)
        w.step()
        self.assertAlmostEqual(w.state["fees"]["t_rip_meme"], 0.26)
        self.now[0] += 600
        before = lcd.calls
        w.step()
        self.assertEqual(lcd.calls - before, 4)   # только info, без fee


if __name__ == "__main__":
    unittest.main()
