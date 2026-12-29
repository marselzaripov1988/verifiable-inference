#!/usr/bin/env python3
"""Будильник без сети и без vast.ai: `python3 -m unittest test_budilnik`."""

import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import budilnik
import vecher

T0 = 2_000_000_000


class Tick(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.old = vecher.HOME
        vecher.HOME = Path(self.d)
        self.sig = os.path.join(self.d, "signal.json")
        self.gate = os.path.join(self.d, "nodes-ready")
        self.conf = {"budilnik": {"signal_file": self.sig,
                                  "gate_file": self.gate}}
        self.calls = []
        self.rc_up = 0
        self.logs = []
        self.old_log = vecher.log
        vecher.log = lambda name, msg: self.logs.append(msg)

    def tearDown(self):
        vecher.HOME = self.old
        vecher.log = self.old_log

    def run_(self, s, *args):
        self.calls.append(args)
        return self.rc_up if args[0] == "up" else 0

    def signal(self, t, pairs):
        with open(self.sig, "w") as f:
            json.dump({"t": t, "pairs": pairs, "why": {}}, f)

    def tick(self, t):
        budilnik.tick(self.conf, clock=lambda: t, run=self.run_)

    def test_no_signal_no_rent(self):
        self.tick(T0)
        self.signal(T0, [])
        self.tick(T0)
        self.signal(T0 - 3600, ["A"])            # устаревший сигнал
        self.tick(T0)
        self.assertEqual(self.calls, [])

    def test_up_then_down_when_asked(self):
        self.signal(T0, ["A"])
        self.tick(T0)
        self.assertEqual(self.calls, [("up",)])
        self.assertTrue(os.path.exists(self.gate))
        self.tick(T0 + 300)                       # сигнал ещё старый
        self.assertEqual(self.calls, [("up",)])
        self.signal(T0 + 600, [])                 # модель спросили
        self.tick(T0 + 600)
        self.assertEqual(self.calls, [("up",), ("down",)])
        self.assertFalse(os.path.exists(self.gate))

    def test_window_and_cap(self):
        self.signal(T0, ["A"])
        self.tick(T0)
        self.signal(T0 + 25 * 60, ["A"])
        self.tick(T0 + 25 * 60)                   # окно 25 мин прошло
        self.assertEqual(self.calls[-1], ("down",))
        st = budilnik.load()
        st.update(up_at=T0, ready_at=0)
        budilnik.save(st)
        self.tick(T0 + 50 * 60)                   # страховка
        self.assertEqual(self.calls[-1], ("down", "--no-drain"))

    def test_limits(self):
        self.signal(T0, ["A"])
        self.tick(T0)
        self.signal(T0 + 600, [])
        self.tick(T0 + 600)                       # сняты
        self.signal(T0 + 3600, ["A"])
        self.tick(T0 + 3600)                      # меньше 3 ч — ждём
        self.tick(T0 + 3900)
        self.assertEqual(self.calls.count(("up",)), 1)
        self.assertEqual(sum("жду ещё" in m for m in self.logs), 1)
        for k in (1, 2):                          # ещё два запуска
            t = T0 + k * 3 * 3600 + 60
            self.signal(t, ["A"])
            self.tick(t)
            self.signal(t + 300, [])
            self.tick(t + 300)
        t = T0 + 9 * 3600 + 120
        self.signal(t, ["A"])
        self.tick(t)                              # четвёртый за сутки — нет
        self.assertEqual(self.calls.count(("up",)), 3)
        t = T0 + 86400 + 60                       # сутки от первого прошли
        self.signal(t, ["A"])
        self.tick(t)
        self.assertEqual(self.calls.count(("up",)), 4)

    def test_dry_only_logs(self):
        self.signal(T0, ["A"])
        budilnik.tick(self.conf, clock=lambda: T0, run=self.run_, dry=True)
        self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(self.gate))
        self.assertEqual(budilnik.load(), {})
        self.assertTrue(any("поднял бы узлы" in m for m in self.logs),
                        self.logs)

    def test_low_balance_no_start(self):
        from unittest import mock
        self.conf["budilnik"]["wallets"] = {"node1": "a1", "агент": "a2"}
        bal = {"a1": 120_000, "a2": 6_000_000}
        with mock.patch.object(budilnik, "balance_uaxm",
                               lambda c, a: bal[a]):
            self.signal(T0, ["A"])
            self.tick(T0)
            self.tick(T0 + 300)
            self.assertEqual(self.calls, [])
            self.assertEqual(sum("мало AXM" in m for m in self.logs), 1)
            bal["a1"] = 5_000_000                 # пополнили
            self.signal(T0 + 600, ["A"])
            self.tick(T0 + 600)
            self.assertEqual(self.calls, [("up",)])

    def test_unreadable_balance_no_start(self):
        from unittest import mock
        self.conf["budilnik"]["wallets"] = {"node2": "a2"}

        def broken(c, a):
            raise ValueError("'utf-8' codec can't decode byte 0x8b")
        with mock.patch.object(budilnik, "balance_uaxm", broken):
            self.signal(T0, ["A"])
            self.tick(T0)
        self.assertEqual(self.calls, [])
        self.assertTrue(any("не прочитан" in m for m in self.logs), self.logs)

    def test_balance_gzip(self):
        import gzip
        from unittest import mock
        body = gzip.compress(b'{"balance":{"denom":"uaxm","amount":"270000"}}')

        class R:
            def read(self):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        with mock.patch.object(vecher.urllib.request, "urlopen",
                               lambda req, timeout=20: R()):
            self.assertEqual(budilnik.balance_uaxm({"rest": "http://x"}, "a"),
                             270000)

    def test_wallets_daily_warning(self):
        s = dict(budilnik.DEFAULTS, wallets={"node1": "a1", "агент": "a2"})
        sent, st = [], {}
        bal = {"a1": 2_500_000, "a2": 14_000_000}
        low = budilnik.check_wallets({}, s, st, T0,
                                     balance=lambda c, a: bal[a],
                                     notify=lambda c, t: sent.append(t))
        self.assertEqual(len(low), 1)
        self.assertIn("node1", sent[0])
        again = budilnik.check_wallets({}, s, st, T0 + 600,
                                       balance=lambda c, a: bal[a],
                                       notify=lambda c, t: sent.append(t))
        self.assertEqual((again, len(sent)), ([], 1))   # раз в сутки

    def test_failed_up_destroys_and_counts(self):
        self.rc_up = 1
        self.signal(T0, ["A"])
        self.tick(T0)
        self.assertEqual(self.calls, [("up",), ("down", "--no-drain")])
        self.assertFalse(os.path.exists(self.gate))
        st = budilnik.load()
        self.assertNotIn("up_at", st)
        self.assertEqual(st["starts"], [T0])
        self.assertIsNone(st["launches"][0]["ready_at"])
        self.assertIsNone(st["launches"][0]["usd"])

    def test_launch_record(self):
        from unittest import mock
        order = {"slots": [1, 2], "share": 5, "rate": 2000}
        self.signal(T0, ["A"])
        p = self.conf["budilnik"]["signal_file"]
        with open(p) as f:
            sig = dict(json.load(f), agents=order)
        with open(p, "w") as f:
            json.dump(sig, f)
        copy = os.path.join(os.path.dirname(p), "copy.json")
        self.conf["budilnik"]["state_copy"] = copy
        with mock.patch.object(budilnik, "machines", lambda c: [
                {"dph": 0.4, "start": T0}, {"dph": 0.5, "start": T0}]):
            self.tick(T0)
        self.signal(T0 + 1800, [])
        self.tick(T0 + 1800)
        rec, = budilnik.load()["launches"]
        self.assertEqual((rec["up_at"], rec["down_at"], rec["agents"],
                          rec["usd"]), (T0, T0 + 1800, order, 0.45))
        with open(copy) as f:
            self.assertEqual(json.load(f), {"launches": [rec]})


class Bill(unittest.TestCase):
    def test_download_is_in_the_bill(self):
        """Счёт vast.ai за 29.12.2026: карты 0,082 + 0,080, диски 0,008 +
        0,013, скачивание 0,378 + 0,566 — всего 1,127 $."""
        price = {1: {"gpu": 0.4099, "disk": 0.0278, "download": 0.377},
                 2: {"gpu": 0.4, "disk": 0.0444, "download": 0.5655}}
        start = 1_798_000_000
        with mock.patch.object(budilnik.vecher, "load_state", lambda: {
                f"node{i}": {"instance": i, "price": p}
                for i, p in price.items()}), \
                mock.patch.object(budilnik.vecher, "show", lambda c, i: {
                    "dph_total": 9, "start_date": start}):
            st = {"up_at": start, "machines": budilnik.machines({})}
        budilnik.finish(st, start + int(0.2 * 3600))
        self.assertAlmostEqual(st["launches"][0]["usd"], 1.127, delta=0.02)


if __name__ == "__main__":
    unittest.main()
