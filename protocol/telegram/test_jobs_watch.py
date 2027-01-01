#!/usr/bin/env python3
"""Проверка jobs_watch.py без сети: `python3 test_jobs_watch.py`."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jobs_watch as jw  # noqa: E402


def ev(contract, **a):
    return {"type": "wasm", "attributes": [{"key": "_contract_address", "value": contract}]
            + [{"key": k, "value": str(v)} for k, v in a.items()]}


def resp(events, code=0, h=10):
    return {"txhash": "H", "height": str(h), "code": code,
            "timestamp": "2026-12-31T17:35:37Z", "events": events}


TX = {"body": {"messages": [{"sender": "axm1payer"}]}}


class Parse(unittest.TestCase):
    def test_paid_in_bartr(self):
        r, = jw.parse_tx(TX, resp([
            ev(jw.BARTR, action="send", to=jw.REGISTRY, amount=15000000),
            ev(jw.REGISTRY, action="submit_job", job_id=59, price=12000000,
               verifier_fee=3000000, total=15000000, msg_index=0)]))
        self.assertEqual((r["stage"], r["job"], r["by"], r["denom"], r["total"]),
                         ("submit_job", 59, "axm1payer", "BARTR", "15000000"))

    def test_finalize_and_failed_tx(self):
        r, = jw.parse_tx(TX, resp([ev(jw.REGISTRY, action="finalize", job_id=59,
                                      mismatched=0, guilty="false", settled=12000000,
                                      verifier_fees=3000000)]))
        self.assertEqual((r["stage"], r["settled"]), ("finalize", "12000000"))
        self.assertEqual(jw.parse_tx(TX, resp([ev(jw.REGISTRY, action="finalize",
                                                  job_id=1)], code=5)), [])

    def test_rating_only_when_updated(self):
        class L:
            def smart(self, c, q):
                return [{"agent": "axm1a", "score": "7885632", "updated_at": "100",
                         "stats": {"pnl_uaxm": "21028354", "trades": 6,
                                   "max_drawdown_uaxm": "0"}}]
        st = {}
        r = jw.rating(L(), st, {"axm1a": "arb-2.agents.axm"}, now=1)
        self.assertEqual((r["rows"][0]["name"], r["rows"][0]["pnl"]),
                         ("arb-2.agents.axm", 21028354))
        self.assertIsNone(jw.rating(L(), st, now=2))


if __name__ == "__main__":
    unittest.main()
