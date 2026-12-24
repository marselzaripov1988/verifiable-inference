#!/usr/bin/env python3
"""Проверка чтения мемпула без сети. Транзакции и резервы настоящие: блок
15603681 от 21.12.2026, крупная продажа AUSD и круг конкурента за ней.

    python3 test_mempool_arb.py
"""
import base64
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import mempool_arb as m  # noqa: E402

BREAD_POOL = "axm1exwyecck27jw6dhhwucgtfq8qgs66da7w07mquqqg4m6wvmxsszq9avge5"
AUSD_POOL = "axm1gy4hevyszv5mggqzg44k2er8yed6dvm3k8kz8sd4u4npcl2segxstw5ge6"
CROSS_POOL = "axm1x5d20ur0ndsg25rrpq5fu5x4v3n74eyrugknxtncspmcpmrz5clqzxwmzy"

POOLS = {                          # резервы на блоке 15603680
    BREAD_POOL: [
        "uaxm", "14924817466472",
        "axm1hktxylnelvuph4xyhpj59g4e2r09lv7kt7y8v9j4gtcxnmu00zvqkgg449", "9249621392687"],
    AUSD_POOL: [
        "uaxm", "1386323015768",
        "axm1y7h3zqplr0c9edj9w9rnkejfwjrxjrmetktjr9qrynaxrkchvg0q8v59lj", "1059442170"],
    CROSS_POOL: [
        "axm1y7h3zqplr0c9edj9w9rnkejfwjrxjrmetktjr9qrynaxrkchvg0q8v59lj", "8851409549",
        "axm1hktxylnelvuph4xyhpj59g4e2r09lv7kt7y8v9j4gtcxnmu00zvqkgg449", "7185659928908"],
}
FEES = {AUSD_POOL: (12000, 2000), BREAD_POOL: (12000, 2000),
        CROSS_POOL: (24000, 4000)}
RIVAL_SENDER = "axm1ngm4eajdmvadywz6sewqvccr62m6p47whrv0xx"

# Продажа 182,53 AUSD за AXM.
TRIGGER = base64.b64decode(
    "CoQECo8CCiQvY29zbXdhc20ud2FzbS52MS5Nc2dFeGVjdXRlQ29udHJhY3QS5gEKKmF4bTE4"
    "bTNhenpobnAwdTB0Zmt3NjNzZ3BhajM0ZWx0OTh4emw2cTU3ZxI+YXhtMXk3aDN6cXBscjBj"
    "OWVkajl3OXJua2VqZndqcnhqcm1ldGt0anI5cXJ5bmF4cmtjaHZnMHE4djU5bGoaeHsiaW5j"
    "cmVhc2VfYWxsb3dhbmNlIjp7ImFtb3VudCI6IjE4MjUzMjc1MCIsInNwZW5kZXIiOiJheG0x"
    "Z3k0aGV2eXN6djVtZ2dxemc0NGsyZXI4eWVkNmR2bTNrOGt6OHNkNHU0bnBjbDJzZWd4c3R3"
    "NWdlNiJ9fQrvAQokL2Nvc213YXNtLndhc20udjEuTXNnRXhlY3V0ZUNvbnRyYWN0EsYBCiph"
    "eG0xOG0zYXp6aG5wMHUwdGZrdzYzc2dwYWozNGVsdDk4eHpsNnE1N2cSPmF4bTFneTRoZXZ5"
    "c3p2NW1nZ3F6ZzQ0azJlcjh5ZWQ2ZHZtM2s4a3o4c2Q0dTRucGNsMnNlZ3hzdHc1Z2U2Glh7"
    "InN3YXAiOnsiaW5wdXRfdG9rZW4iOiJUb2tlbjIiLCJpbnB1dF9hbW91bnQiOiIxODI1MzI3"
    "NTAiLCJtaW5fb3V0cHV0IjoiMTk3NjI1MDcwODc4In19EmoKUQpGCh8vY29zbW9zLmNyeXB0"
    "by5zZWNwMjU2azEuUHViS2V5EiMKIQK38MzGZShz4inEeCmxaxkucri8T2D5Nj1c9+2ijUxT"
    "PxIECgIIARjuAhIVCg8KBHVheG0SBzQyOTEwODMQpLIjGkCMF22iBCbHRkhbGcEac6dGbl8p"
    "aZzTSJyO6kdHp44gSm80Mn0l0hXKc+bsYAd57y9EKR10tS0BQ/aXU+Ivn+c8")
# Круг конкурента: AXM→AUSD→BREAD→AXM через authz, вход 138 156 AXM.
RIVAL = base64.b64decode(
    "Ct8FCtwFCh0vY29zbW9zLmF1dGh6LnYxYmV0YTEuTXNnRXhlYxK6BQoqYXhtMW5kamp4ZTd2"
    "N2RuZThwM3R0emtsczk0a2xsZzhocjNsd2xnbmQ2EpcCCiQvY29zbXdhc20ud2FzbS52MS5N"
    "c2dFeGVjdXRlQ29udHJhY3QS7gEKKmF4bTFuZ200ZWFqZG12YWR5d3o2c2V3cXZjY3I2Mm02"
    "cDQ3d2hydjB4eBI+YXhtMWd5NGhldnlzenY1bWdncXpnNDRrMmVyOHllZDZkdm0zazhrejhz"
    "ZDR1NG5wY2wyc2VneHN0dzVnZTYaansic3dhcCI6eyJpbnB1dF90b2tlbiI6IlRva2VuMSIs"
    "ImlucHV0X2Ftb3VudCI6IjEzODE1NjI0NzA1NSIsIm1pbl9vdXRwdXQiOiIxMjgxNTc1ODAi"
    "LCJleHBpcmF0aW9uIjpudWxsfX0qFAoEdWF4bRIMMTM4MTU2MjQ3MDU1EvECCiQvY29zbXdh"
    "c20ud2FzbS52MS5Nc2dFeGVjdXRlQ29udHJhY3QSyAIKKmF4bTFuZ200ZWFqZG12YWR5d3o2"
    "c2V3cXZjY3I2Mm02cDQ3d2hydjB4eBI+YXhtMXg1ZDIwdXIwbmRzZzI1cnJwcTVmdTV4NHYz"
    "bjc0ZXlydWdrbnh0bmNzcG1jcG1yejVjbHF6eHdtenka2QF7InBhc3NfdGhyb3VnaF9zd2Fw"
    "Ijp7Im91dHB1dF9hbW1fYWRkcmVzcyI6ImF4bTFleHd5ZWNjazI3anc2ZGhod3VjZ3RmcThx"
    "Z3M2NmRhN3cwN21xdXFxZzRtNnd2bXhzc3pxOWF2Z2U1IiwiaW5wdXRfdG9rZW4iOiJUb2tl"
    "bjEiLCJpbnB1dF90b2tlbl9hbW91bnQiOiIxMjgxNTc1ODAiLCJvdXRwdXRfbWluX3Rva2Vu"
    "IjoiMTM4MTk2MjQ3MDU1IiwiZXhwaXJhdGlvbiI6bnVsbH19EmoKUQpGCh8vY29zbW9zLmNy"
    "eXB0by5zZWNwMjU2azEuUHViS2V5EiMKIQJGR4lmNGbZD+iM1WM4MkTvynzk4HeqSYL1ojyh"
    "V7kGDhIECgIIARiSBBIVCg8KBHVheG0SBzE2MDUwMDAQsKdBGkDIIbX6/gaIeeu9xLI+krke"
    "BONs57BIbOVixnOP/sfCxBZ70gNAE4YYTb3Wif8+P182iNDK4wpJaBMnPT7rtdnf")


class FakeNode:
    def __init__(self):
        self.h, self.txs, self.blocks, self.reads = 100, [], {}, 0

    def height(self):
        return self.h

    def mempool(self):
        return list(self.txs)

    def block(self, height):
        return self.blocks.get(height, ([], []))

    def contracts(self, code):
        return list(POOLS)

    def smart(self, contract, query):
        if "info" in query:
            self.reads += 1
            t1, r1, t2, r2 = POOLS[contract]
            den = lambda t: {"native": t} if t == "uaxm" else {"cw20": t}
            return {"token1_denom": den(t1), "token1_reserve": r1,
                    "token2_denom": den(t2), "token2_reserve": r2}
        if "fee" in query:
            total, proto = FEES[contract]
            return {"lp_fee_percent": str((total - proto) / m.SCALE),
                    "protocol_fee_percent": str(proto / m.SCALE)}
        return {"symbol": contract[-4:]}


def watcher(node, **cfg):
    t = [1000.0]
    w = m.Watcher(dict(m.DEFAULTS, journal=None, **cfg), node, lambda: t[0])
    w.t, w.log = t, []
    w.journal = lambda kind, **d: w.log.append((kind, d))
    return w


def kinds(w, kind):
    return [d for k, d in w.log if k == kind]


class Decode(unittest.TestCase):
    def test_plain_swap(self):
        calls = m.tx_calls(TRIGGER)
        self.assertEqual([c[1] for c in calls][1], AUSD_POOL)
        self.assertEqual(calls[1][2]["swap"]["input_amount"], "182532750")

    def test_authz_is_unwrapped(self):
        calls = m.tx_calls(RIVAL)
        self.assertEqual([c[0] for c in calls], [RIVAL_SENDER] * 2)
        self.assertEqual([c[1] for c in calls], [AUSD_POOL, CROSS_POOL])

    def test_garbage_is_ignored(self):
        for raw in (b"", b"\xff" * 40, TRIGGER[:100], b"\x0a\x05abc"):
            self.assertEqual(m.tx_calls(raw), [])


class Reserves(unittest.TestCase):
    def test_matches_the_chain(self):
        """Выходы совпадают с событиями блока до единицы."""
        s, touched = m.apply_calls(POOLS, FEES, m.tx_calls(TRIGGER))
        self.assertEqual(touched, {AUSD_POOL})
        s = dict(s)
        got = m.swap(s, FEES, AUSD_POOL, "token1", 138156247055)
        self.assertEqual(got, 128279178)
        got = m.swap(s, FEES, CROSS_POOL, "token1", 128157580)
        self.assertEqual(got, 100127681245)
        got = m.swap(s, FEES, BREAD_POOL, "token2", got)
        self.assertEqual(got, 157934129439)

    def test_failed_min_output_changes_nothing(self):
        calls = m.tx_calls(RIVAL)       # без продажи AUSD круг не сходится
        s, touched = m.apply_calls(POOLS, FEES, calls)
        self.assertEqual((s, touched), (POOLS, set()))

    def test_input_is_not_modified(self):
        before = {k: list(v) for k, v in POOLS.items()}
        m.apply_calls(POOLS, FEES, m.tx_calls(TRIGGER))
        self.assertEqual(POOLS, before)


class Watch(unittest.TestCase):
    def test_round_after_pending_swap(self):
        node = FakeNode()
        w = watcher(node, max_trade=str(10 ** 12))
        w.step()
        self.assertEqual(kinds(w, "would_send"), [])   # до продажи круга нет
        node.txs = [TRIGGER]
        w.step()
        o, = kinds(w, "would_send")
        self.assertEqual(o["trigger"], m.tx_hash(TRIGGER))
        self.assertGreater(o["net"], 19_700_000_000)   # у конкурента 19 778
        w.step()
        self.assertEqual(len(kinds(w, "would_send")), 1)

    def test_cap(self):
        node = FakeNode()
        w = watcher(node)
        node.txs = [TRIGGER]
        w.step()
        o, = kinds(w, "would_send")
        self.assertEqual(o["amount"], 5_000_000_000)

    def test_rival_already_in_mempool(self):
        node = FakeNode()
        w = watcher(node, min_profit="50000000")
        node.txs = [TRIGGER, RIVAL]
        w.step()
        self.assertEqual(kinds(w, "would_send"), [])

    def test_outcome_names_the_rival(self):
        node = FakeNode()
        w = watcher(node)
        node.txs = [TRIGGER]
        w.step()
        w.t[0] += 1
        node.txs, node.h = [], 101
        node.blocks[101] = ([TRIGGER, RIVAL, RIVAL], [0, 5, 0])
        w.step()
        o, = kinds(w, "outcome")
        self.assertEqual((o["height"], o["position"]), (101, 0))
        self.assertEqual(o["same_block_rival"]["sender"], RIVAL_SENDER)
        self.assertEqual(o["same_block_rival"]["after"], 2)
        self.assertFalse(o["same_block_rival"]["seen_before_us"])
        self.assertEqual(w.waiting, {})

    def test_outcome_gives_up(self):
        node = FakeNode()
        w = watcher(node)
        node.txs = [TRIGGER]
        w.step()
        w.t[0] += 61
        node.txs, node.h = [], 101
        w.step()
        self.assertIsNone(kinds(w, "outcome")[0]["height"])

    def test_reserves_are_read_once_per_block(self):
        node = FakeNode()
        w = watcher(node)
        w.step()
        n = node.reads
        w.step()
        self.assertEqual(node.reads, n)
        node.h += 1
        w.step()
        self.assertEqual(node.reads, n + 3)

    def test_nothing_can_be_sent(self):
        with open(m.__file__, encoding="utf-8") as f:
            text = f.read()
        for word in ("import wallet", "broadcast", "key_file"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
