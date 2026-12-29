#!/usr/bin/env python3
"""Проверка lane_arb.py без сети, на обмене и круге соперника из блока
15603681 (test_mempool_arb.py).

    python3 test_lane_arb.py
"""
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "daemon"))

import lane_arb as la  # noqa: E402
import mempool_arb as mem  # noqa: E402
import wallet as wl  # noqa: E402
from test_mempool_arb import RIVAL, TRIGGER, FakeNode  # noqa: E402

SAFE = "axm1" + "s" * 58
KEY = hashlib.sha256(b"test").digest()


class SafeNode(FakeNode):
    def __init__(self):
        super().__init__()
        self.limit = {"per_trade": "5000000000", "daily": "15000000000",
                      "day": 0, "spent": "0"}
        self.codes, self.coins = [2], 13_000_000_000
        self.fees = 100_000_000
        self.why = ""

    def refusal(self, raw):
        assert raw == TRIGGER
        return self.why

    def smart(self, contract, query):
        if "trade_policy" in query:
            return {"limits": [["native:uaxm", self.limit]],
                    "route_codes": self.codes}
        return super().smart(contract, query)

    def balance(self, address, denom):
        return self.coins if address == SAFE else self.fees


class FakeLane:
    def __init__(self):
        self.got, self.error = [], None

    def put(self, target, raw, until):
        if self.error:
            raise la.LaneError(self.error)
        self.got.append((target, raw, until))
        return mem.tx_hash(raw)


class Base(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(mem.time, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = os.path.join(d.name, "state.json")
        self.node, self.lane = SafeNode(), FakeLane()
        self.wallet = wl.Wallet(SAFE, KEY, gas_prices="1.5uaxm")
        self.wallet.account = lambda: (7, 41)
        self.sent = []
        self.wallet._broadcast = self.sent.append

    def bot(self, live=True, **cfg):
        t = [1000.0]
        b = la.LaneBot({**la.DEFAULTS, "journal": None, "state": self.state,
                        "account": SAFE, "dry_run": not live, **cfg},
                       self.node, self.lane, self.wallet if live else None,
                       clock=lambda: t[0])
        b.t, b.log = t, []
        b.journal = lambda kind, **d: b.log.append((kind, d))
        return b

    def kinds(self, b, kind):
        return [d for k, d in b.log if k == kind]


class Rounds(Base):
    def test_rival_in_the_mempool_does_not_matter(self):
        b = self.bot()
        self.node.txs = [TRIGGER, RIVAL]
        b.step()
        (target, raw, until), = self.lane.got
        self.assertEqual(target, mem.tx_hash(TRIGGER))
        self.assertEqual(until, 102)
        (sender, contract, msg), = mem.tx_calls(raw)
        self.assertEqual((sender, contract), (self.wallet.address(), SAFE))
        r = msg["trade"]["route"]
        self.assertEqual(r["amount"], "5000000000")
        self.assertEqual(r["min_return"], "5000000001")
        b.step()
        self.assertEqual(len(self.lane.got), 1)

    def test_signed_with_the_next_sequence_and_fee(self):
        b = self.bot()
        self.node.txs = [TRIGGER]
        b.step()
        raw = self.lane.got[0][1]
        info = dict(mem.fields(raw))[2]
        parts = dict(mem.fields(info))
        self.assertEqual(dict(mem.fields(parts[1]))[3], 41)
        fee = dict(mem.fields(parts[2]))
        self.assertEqual(fee[2], 2_250_000)
        self.assertEqual(dict(mem.fields(fee[1]))[2], b"3375000")

    def test_dry_run_sends_nothing(self):
        b = self.bot(live=False)
        self.node.txs = [TRIGGER]
        b.step()
        self.assertEqual(self.lane.got, [])
        self.assertEqual(len(self.kinds(b, "lane_dry")), 1)

    def test_room(self):
        for change, room in (({"per_trade": "70000000"}, 70_000_000),
                             ({"spent": "14950000000"}, 50_000_000),
                             ({"spent": "15000000000"}, 0)):
            with self.subTest(change):
                self.setUp()
                self.node.limit.update(change)
                b = self.bot()
                self.node.txs = [TRIGGER]
                b.step()
                self.assertEqual(b.room, room)
                amounts = [int(mem.tx_calls(raw)[0][2]["trade"]["route"]["amount"])
                           for _, raw, _ in self.lane.got]
                self.assertEqual(amounts, [room] if room else [])

    def test_balance_and_route_codes(self):
        self.node.coins = 0
        self.node.txs = [TRIGGER]
        self.bot().step()
        self.node.coins, self.node.codes = 10 ** 12, []
        self.bot().step()
        self.assertEqual(self.lane.got, [])

    def test_own_pending_transaction(self):
        own = self.wallet._build({"withdraw": {"amount": "1"}}, None, SAFE, 41,
                                 300000, 7)
        b = self.bot()
        self.node.txs = [own, TRIGGER]
        b.step()
        self.assertEqual(self.lane.got, [])
        self.assertEqual(len(self.kinds(b, "skip")), 1)

    def test_swap_that_will_fail(self):
        self.node.why = "чужая сделка не пройдёт: insufficient funds"
        b = self.bot()
        self.node.txs = [TRIGGER]
        b.step()
        self.assertEqual(self.lane.got, [])
        self.assertIn("insufficient", self.kinds(b, "skip")[0]["why"])

    def test_account_is_not_read(self):
        def fail():
            raise la.tx.TxFailed("connection: LCD не ответил")
        b = self.bot()
        self.wallet.account = fail
        self.node.txs = [TRIGGER]
        b.run(once=True)
        self.assertEqual(len(self.kinds(b, "error")), 1)
        self.assertEqual(self.lane.got, [])

    def test_fees_run_out(self):
        self.node.fees = 9_000_000         # комиссия 3,375 и запас 6
        b = self.bot()
        self.node.txs = [TRIGGER]
        b.step()
        self.assertEqual(self.lane.got, [])
        self.assertIn("комиссий", self.kinds(b, "skip")[0]["why"])

    def test_node_refuses(self):
        self.lane.error = "until_height"
        b = self.bot()
        self.node.txs = [TRIGGER]
        b.step()
        self.assertEqual(len(self.kinds(b, "send_failed")), 1)
        self.assertEqual(b.waiting, {})


class Mempool(Base):
    def test_same_transaction_both_ways(self):
        b = self.bot(send_to=["lane", "mempool"])
        self.node.txs = [TRIGGER]
        b.step()
        self.assertEqual([g[1] for g in self.lane.got], self.sent)
        # общая сеть первой: медленный канал к узлу не должен её задерживать
        self.assertEqual(self.kinds(b, "sent")[0]["ways"], ["mempool", "lane"])
        self.assertEqual(b.day["sent"], 1)

    def late(self, after, **cfg):
        """Во время паузы в мемпуле становится `after`."""
        self.node.txs = [TRIGGER]
        order = []
        put, cast = self.lane.put, self.wallet._broadcast
        self.lane.put = lambda *a: (order.append("lane"), put(*a))[1]
        self.wallet._broadcast = lambda x: (order.append("mempool"), cast(x))
        b = self.bot(send_to=["lane", "mempool"], mempool_delay=0.3,
                     min_profit="50000000", **cfg)
        with mock.patch.object(la.time, "sleep",
                               lambda s: setattr(self.node, "txs", after)):
            b.step()
        return b, order

    def test_pause_before_the_mempool(self):
        b, order = self.late([TRIGGER])
        self.assertEqual(order, ["lane", "mempool"])
        self.assertIs(self.kinds(b, "sent")[0]["late_pays"], True)

    def test_rival_during_the_pause(self):
        b, order = self.late([TRIGGER, RIVAL])
        self.assertEqual(order, ["lane", "mempool"])
        self.assertIs(self.kinds(b, "sent")[0]["late_pays"], False)

    def test_rival_during_the_pause_with_recheck(self):
        b, order = self.late([TRIGGER, RIVAL], mempool_recheck=True)
        self.assertEqual(order, ["lane"])
        self.assertEqual(self.kinds(b, "sent")[0]["ways"], ["lane"])
        self.assertEqual(len(next(iter(b.day["open"].values()))), 3)

    def test_swap_is_in_a_block_after_the_pause(self):
        b, order = self.late([], mempool_recheck=True)
        self.assertEqual(order, ["lane", "mempool"])
        self.assertIsNone(self.kinds(b, "sent")[0]["late_pays"])

    def test_not_behind_a_rival(self):
        b = self.bot(send_to=["lane", "mempool"], min_profit="50000000")
        self.node.txs = [TRIGGER, RIVAL]
        b.step()
        self.assertEqual((len(self.lane.got), self.sent), (1, []))
        b = self.bot(send_to=["mempool"], min_profit="50000000")
        b.step()
        self.assertEqual(self.sent, [])
        self.assertIn("соперник", self.kinds(b, "skip")[0]["why"])

    def test_one_way_may_fail(self):
        self.lane.error = "узел не ответил"
        b = self.bot(send_to=["lane", "mempool"])
        self.node.txs = [TRIGGER]
        b.step()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.kinds(b, "sent")[0]["ways"], ["mempool"])
        self.assertEqual(len(self.kinds(b, "send_failed")), 1)

    def test_several_nodes(self):
        two = {"a": FakeLane(), "b": FakeLane()}
        self.lane = la.Lanes(two)
        self.node.txs = [TRIGGER]
        b = self.bot()
        b.step()
        self.assertEqual(two["a"].got, two["b"].got)
        self.assertEqual(len(two["a"].got), 1)
        self.assertEqual(b.day["sent"], 1)
        self.assertEqual(self.kinds(b, "send_failed"), [])

    def test_one_of_the_nodes_is_down(self):
        two = {"a": FakeLane(), "b": FakeLane()}
        two["a"].error = "узел не ответил"
        self.lane = la.Lanes(two)
        self.node.txs = [TRIGGER]
        b = self.bot()
        b.step()
        self.assertEqual(len(two["b"].got), 1)
        self.assertEqual(self.kinds(b, "sent")[0]["ways"], ["lane"])
        self.assertIn("a: ", self.kinds(b, "send_failed")[0]["errors"][0])

    def test_all_nodes_are_down(self):
        one = FakeLane()
        one.error = "узел не ответил"
        self.lane = la.Lanes({"a": one})
        self.node.txs = [TRIGGER]
        b = self.bot()
        b.step()
        self.assertEqual(self.kinds(b, "sent"), [])
        self.assertEqual(len(self.kinds(b, "send_failed")), 1)

    def test_lane_only_by_default(self):
        self.node.txs = [TRIGGER]
        self.bot().step()
        self.assertEqual((len(self.lane.got), self.sent), (1, []))


class Outcomes(Base):
    def run_block(self, b, order, codes):
        self.node.txs = [TRIGGER]
        b.step()
        raw = self.lane.got[-1][1]
        self.node.txs, self.node.h = [], 101
        self.node.blocks[101] = ([{"t": TRIGGER, "o": raw, "r": RIVAL}[x]
                                  for x in order], codes)
        b.step()
        return self.kinds(b, "outcome")[0]

    def test_ours_after_the_swap(self):
        b = self.bot()
        o = self.run_block(b, "tor", [0, 0, 5])
        self.assertEqual((o["own"]["after"], o["own"]["ok"]), (1, True))
        self.assertIsNone(o["same_block_rival"])
        self.assertEqual(b.day["failed"], 0)

    def test_block_of_another_validator(self):
        o = self.run_block(self.bot(), "tr", [0, 0])
        self.assertIsNone(o["own"])
        self.assertIsNotNone(o["same_block_rival"])

    def give(self, b):
        self.node.txs = [TRIGGER]
        b.step()
        self.node.txs = []
        return self.lane.got[-1][1]

    def block(self, b, height, txs, codes):
        self.node.h = height
        self.node.blocks[height] = (txs, codes)
        b.step()

    def test_failure_in_a_later_block(self):
        b = self.bot()
        raw = self.give(b)
        self.block(b, 101, [TRIGGER], [0])
        self.assertEqual((b.day["failed"], len(b.day["open"])), (0, 1))
        self.block(b, 102, [raw], [5])
        self.assertEqual((b.day["failed"], b.day["open"]), (1, {}))
        self.assertEqual(self.kinds(b, "settled")[0]["height"], 102)

    def test_failure_before_the_swap(self):
        b = self.bot()
        raw = self.give(b)
        self.block(b, 101, [raw, TRIGGER], [5, 0])
        self.assertEqual(b.day["failed"], 1)

    def test_failure_without_the_swap(self):
        b = self.bot()
        raw = self.give(b)
        self.block(b, 101, [raw], [5])
        self.assertEqual(b.day["failed"], 1)

    def test_failure_found_after_a_restart(self):
        raw = self.give(self.bot())
        b = self.bot()
        self.block(b, 101, [raw, TRIGGER], [5, 0])
        self.assertEqual(b.day["failed"], 1)

    def test_unknown_rounds_count_towards_the_limit(self):
        self.give(self.bot(max_failed_day=1))
        b = self.bot(max_failed_day=1)
        self.node.txs = [TRIGGER]
        b.step()
        self.assertEqual(len(self.lane.got), 1)
        self.assertIn("неудач", self.kinds(b, "skip")[0]["why"])
        b.t[0] += 901
        b.step()
        self.assertEqual(b.day["open"], {})

    def test_lane_round_is_over_after_its_last_block(self):
        b = self.bot()
        self.give(b)
        self.block(b, 101, [TRIGGER], [0])
        self.assertEqual(len(b.day["open"]), 1)
        self.block(b, 102, [], [])
        self.assertEqual((b.day["failed"], b.day["open"]), (0, {}))
        self.assertIsNone(self.kinds(b, "settled")[0]["ok"])

    def test_lane_round_is_over_after_a_restart(self):
        self.give(self.bot())
        b = self.bot()
        self.node.blocks[101] = ([], [])
        self.block(b, 102, [], [])
        self.assertEqual(b.day["open"], {})

    def test_mempool_round_stays_open(self):
        b = self.bot(send_to=["lane", "mempool"])
        raw = self.give(b)
        self.block(b, 101, [TRIGGER], [0])
        self.block(b, 102, [], [])
        self.block(b, 103, [], [])
        self.assertEqual(len(b.day["open"]), 1)
        self.block(b, 104, [raw], [5])
        self.assertEqual((b.day["failed"], b.day["open"]), (1, {}))

    def test_limit_after_failures_in_later_blocks(self):
        b = self.bot(max_failed_day=5, route_cooldown=0)
        n = 0
        for i in range(12):
            self.node.txs = [TRIGGER]
            self.wallet.account = lambda i=i: (7, 41 + i)
            b.done.clear()
            b.last = ()
            before = len(self.lane.got)
            b.step()
            self.node.txs = []
            new = self.lane.got[before:]
            n += len(new)
            self.block(b, self.node.h + 1, [], [])
            self.block(b, self.node.h + 1, [x[1] for x in new], [5] * len(new))
        self.assertEqual((n, b.day["failed"]), (5, 5))

    def again(self, b, seq):
        self.node.txs = [TRIGGER]
        self.wallet.account = lambda: (7, seq)
        b.done.clear()
        b.last = ()
        b.safe_at = -1
        b.step()
        self.node.txs = []

    def test_lane_only_round_does_not_block_the_next_one(self):
        b = self.bot(max_failed_day=2)
        for i in range(3):
            self.again(b, 41)
        self.assertEqual(len(self.lane.got), 3)
        self.assertEqual(self.kinds(b, "skip"), [])

    def test_not_behind_the_copies_of_the_rival(self):
        sender = mem.tx_calls(TRIGGER)[0][0]
        self.node.txs = [TRIGGER]
        b = self.bot(skip_senders=[sender])
        b.step()
        self.assertEqual(self.lane.got, [])
        self.assertEqual(self.kinds(b, "sent"), [])
        self.bot(skip_senders=[]).step()
        self.assertEqual(len(self.lane.got), 1)

    def test_low_profit_goes_to_the_node_only(self):
        self.node.txs = [TRIGGER]
        b = self.bot()
        b.step()
        net = self.kinds(b, "sent")[0]["net"]
        os.remove(self.state)
        self.lane.got.clear()
        both = dict(send_to=["lane", "mempool"], min_profit=str(net + 1))
        b = self.bot(**both)
        b.step()
        self.assertEqual((self.lane.got, self.sent), ([], []))
        b = self.bot(**both, lane_min_profit="1000000")
        b.step()
        self.assertEqual((len(self.lane.got), self.sent), (1, []))
        self.assertEqual(self.kinds(b, "sent")[0]["ways"], ["lane"])
        self.assertEqual(len(next(iter(b.day["open"].values()))), 3)

    def test_same_route_is_not_given_twice(self):
        b = self.bot(send_to=["lane", "mempool"])
        self.give(b)
        b.t[0] += 10
        self.again(b, 42)
        self.assertEqual(len(self.lane.got), 1)
        self.assertIn("уже отдан", self.kinds(b, "skip")[-1]["why"])

    def test_failed_route_waits(self):
        b = self.bot()
        raw = self.give(b)
        self.block(b, 101, [raw], [5])
        b.t[0] += 120
        self.again(b, 42)
        self.assertEqual(len(self.lane.got), 1)
        self.assertIn("сорвался", self.kinds(b, "skip")[-1]["why"])
        b = self.bot()                       # после перезапуска тоже
        b.t[0] += 900
        self.again(b, 42)
        self.assertEqual(len(self.lane.got), 2)

    def test_failures_stop_the_bot_after_a_restart_too(self):
        b = self.bot(max_failed_day=1)
        self.run_block(b, "to", [0, 5])
        self.assertEqual(b.day["failed"], 1)
        self.node.h, self.node.txs = 100, [TRIGGER]
        b = self.bot(max_failed_day=1)
        b.step()
        self.assertEqual(len(self.lane.got), 1)
        self.assertIn("неудач", self.kinds(b, "skip")[0]["why"])
        b = self.bot(max_failed_day=1)
        b.t[0] += 86400
        b.step()
        self.assertEqual(len(self.lane.got), 2)


class Http(unittest.TestCase):
    def test_lane_client(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def reply(self, code, d):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(d).encode())

            def do_GET(self):
                ok = self.headers["Authorization"] == "Bearer t"
                self.reply(200 if ok else 401, {"height": 5} if ok else
                           {"error": "token"})

            def do_POST(self):
                n = int(self.headers["Content-Length"])
                seen.append(json.loads(self.rfile.read(n)))
                self.reply(200, {"tx": "AB"})

            def log_message(self, *a):
                pass

        s = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        url = f"http://127.0.0.1:{s.server_port}"
        self.assertEqual(la.Lane(url, "t").status(), {"height": 5})
        self.assertEqual(la.Lane(url, "t").put("CD", b"raw", 9), "AB")
        self.assertEqual(seen, [{"target": "CD", "until_height": 9,
                                 "tx": base64.b64encode(b"raw").decode()}])
        with self.assertRaisesRegex(la.LaneError, "401"):
            la.Lane(url, "x").status()
        with self.assertRaisesRegex(la.LaneError, "не ответил"):
            la.Lane("http://127.0.0.1:1", "t").status()


class Simulation(unittest.TestCase):
    """Узел уже ждёт следующий номер: сделка симулируется с ним."""

    def node(self, *replies):
        n, sent = la.Node("http://rpc", "http://rest"), []

        def simulate(req, timeout):
            raw = base64.b64decode(json.loads(req.data)["tx_bytes"])
            sent.append(raw)
            code, d = replies[len(sent) - 1]
            body = io.BytesIO(json.dumps(d).encode())
            if code != 200:
                raise la.urllib.error.HTTPError(req.full_url, code, "", {}, body)
            return body
        p = mock.patch.object(la.urllib.request, "urlopen", simulate)
        p.start()
        self.addCleanup(p.stop)
        return n, sent

    OK = (200, {"gas_info": {"gas_used": "300000"}})
    NUMBER = (500, {"message": "account sequence mismatch, expected 367, got 366"})

    def test_same_bytes_with_the_same_sequence(self):
        self.assertEqual(la.with_sequence(TRIGGER, 366), TRIGGER)

    def test_next_sequence(self):
        n, sent = self.node(self.NUMBER, self.OK)
        self.assertEqual(n.refusal(TRIGGER), "")
        self.assertEqual(sent, [TRIGGER, la.with_sequence(TRIGGER, 367)])
        self.assertEqual(mem.tx_calls(sent[1]), mem.tx_calls(TRIGGER))

    def test_refused_and_out_of_gas(self):
        n, _ = self.node(self.NUMBER, (500, {"message": "Cannot Sub"}))
        self.assertIn("Cannot Sub", n.refusal(TRIGGER))
        n, _ = self.node((200, {"gas_info": {"gas_used": "99000000"}}))
        self.assertIn("не хватит газа", n.refusal(TRIGGER))


class Config(unittest.TestCase):
    def load(self, **cfg):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump(cfg, f)
            f.flush()
            return la.load_config(f.name)

    def test_no_trades_unless_asked(self):
        cfg = self.load(account=SAFE, key_file="/нет/такого")
        self.assertTrue(cfg["dry_run"])
        self.assertIsNone(la.build(cfg).wallet)

    def test_ways(self):
        for bad in ([], ["wire"]):
            with self.assertRaisesRegex(SystemExit, "send_to"):
                self.load(account=SAFE, send_to=bad)
        self.load(account=SAFE, dry_run=False, key_file="k", send_to=["mempool"])

    def test_lanes(self):
        a = {"name": "a", "url": "http://x:1", "token_file": "t"}
        live = dict(account=SAFE, dry_run=False, key_file="k")
        self.load(**live, lanes=[a, {**a, "name": "b", "url": "http://x:2"}])
        for bad in ([{"name": "a"}], [a, a], [a, {**a, "name": "b"}]):
            with self.assertRaisesRegex(SystemExit, "lanes"):
                self.load(**live, lanes=bad)
        with self.assertRaisesRegex(SystemExit, "lanes"):
            self.load(**live, lanes=[a], lane_token_file="t")

    def test_required(self):
        with self.assertRaises(SystemExit):
            self.load()
        with self.assertRaisesRegex(SystemExit, "key_file, lane_token_file"):
            self.load(account=SAFE, dry_run=False)


if __name__ == "__main__":
    unittest.main()
