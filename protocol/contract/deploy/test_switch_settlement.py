#!/usr/bin/env python3
"""Переключение расчёта: скрипт видит все незакрытые задания, а ключ
читает в обоих видах. Без сети.

Запуск:  python protocol/contract/deploy/test_switch_settlement.py
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import switch_settlement as s  # noqa: E402


class Chain:
    def __init__(self, states):
        self.jobs = [{"job_id": i, "job": {"state": st, "client": "axm1c"}}
                     for i, st in enumerate(states, 1)]

    def jobs_page(self, rest, contract, start_after=None, limit=None):
        n = start_after or 0
        return self.jobs[n:n + limit], len(self.jobs) + 1


class Test(unittest.TestCase):
    def test_all_pages(self):
        ch = Chain(["settled"] * 60 + ["open", "settled", "answered"])
        self.assertEqual([x[0] for x in s.unsettled("r", "c", ch)], [61, 63])

    def test_clear(self):
        for states in ([], ["settled"] * 50, ["settled"] * 51):
            self.assertEqual(s.blockers("r", "c", Chain(states)), [])

    def test_message(self):
        self.assertEqual(s.message("bartr", 2500), {"update_config": {
            "settlement": {"cw20": s.BARTR}, "verifier_fee_bps": 2500}})

    def test_key(self):
        for text in ("address=axm1x\nprivkey_hex=" + "ab" * 32 + "\n",
                     "ab" * 32):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "k")
                with open(p, "w") as f:
                    f.write(text)
                self.assertEqual(s.read_key(p), b"\xab" * 32)


if __name__ == "__main__":
    unittest.main()
