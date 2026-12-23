#!/usr/bin/env python3
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import mean_revert  # noqa: E402

FEE = 0.012


class Pools:
    def __init__(self, r):
        self.r = dict(r)

    def read(self, pool):
        r1, r2 = self.r[pool]
        return r1, r2, FEE


class Clock:
    t = 1_000_000.0

    def __call__(self):
        return self.t


def make(d, pools, **kw):
    cfg = dict(mean_revert.DEFAULTS, pools={"EUSD": "p1"},
               journal=os.path.join(d, "j.jsonl"), state=os.path.join(d, "s.json"))
    cfg.update(kw)
    clk = Clock()
    return mean_revert.MeanRevert(cfg, pools.read, clock=clk), clk


def journal(d):
    with open(os.path.join(d, "j.jsonl")) as f:
        return [json.loads(x) for x in f]


R1, R2 = 1_000_000 * 10**6, 700 * 10**6      # 1 млн AXM и 700 EUSD


class MeanRevertTest(unittest.TestCase):
    def test_enter_on_dip_and_exit_on_return(self):
        with tempfile.TemporaryDirectory() as d:
            pools = Pools({"p1": (R1, R2)})
            bot, clk = make(d, pools)
            bot.step()                                   # первый замер — цена
            pools.r["p1"] = (R1 * 0.95, R2 / 0.95)       # X подешевел ~10 %
            bot.step()
            j = journal(d)
            self.assertEqual(j[-1]["kind"], "enter")
            self.assertLessEqual(j[-1]["axm"], 500)
            self.assertTrue(j[-1]["dry_run"])
            pools.r["p1"] = (R1, R2)                     # цена вернулась
            clk.t += 600
            bot.step()
            j = journal(d)
            self.assertEqual(j[-1]["kind"], "exit")
            self.assertEqual(j[-1]["why"], "цена вернулась")
            self.assertGreater(j[-1]["pnl"], 0)

    def test_small_move_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            pools = Pools({"p1": (R1, R2)})
            bot, _ = make(d, pools)
            bot.step()
            pools.r["p1"] = (R1 * 0.995, R2 / 0.995)     # ~1 %
            bot.step()
            self.assertFalse(os.path.exists(os.path.join(d, "j.jsonl")))
            self.assertEqual(bot.pos, {})

    def test_timeout_exit_and_cap(self):
        with tempfile.TemporaryDirectory() as d:
            pools = Pools({"p1": (R1, R2)})
            bot, clk = make(d, pools, cap_per_token=100.0)
            bot.step()
            pools.r["p1"] = (R1 * 0.95, R2 / 0.95)
            bot.step()
            self.assertLessEqual(journal(d)[-1]["axm"], 100)
            clk.t += 25 * 3600                           # цена так и не вернулась
            bot.step()
            j = journal(d)[-1]
            self.assertEqual((j["kind"], j["why"]), ("exit", "время"))

    def test_skip_when_gain_below_gas(self):
        with tempfile.TemporaryDirectory() as d:
            small = (5_000 * 10**6, 3_500_000)           # мелкий пул
            pools = Pools({"p1": small})
            bot, _ = make(d, pools)
            bot.step()
            pools.r["p1"] = (small[0] * 0.98, int(small[1] / 0.98))
            bot.step()
            self.assertEqual(journal(d)[-1]["kind"], "skip")

    def test_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            pools = Pools({"p1": (R1, R2)})
            bot, _ = make(d, pools)
            bot.step()
            pools.r["p1"] = (R1 * 0.95, R2 / 0.95)
            bot.step()
            bot2, _ = make(d, pools)
            self.assertIn("EUSD", bot2.pos)


if __name__ == "__main__":
    unittest.main()
