#!/usr/bin/env python3
"""Проверка поиска кругов и арбитражного бота без сети.

    python3 test_routes.py
"""
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import routes  # noqa: E402
import arb_bot  # noqa: E402

AXM = "uaxm"
A, B, C = "axm1aaaa", "axm1bbbb", "axm1cccc"


def snap_triangle(skew=1.10):
    """AXM/A, A/B, AXM/B. В A/B токен A дешевле на skew: круг AXM→A→B→AXM
    выгоден, обратный — нет."""
    return {
        "p_a": [AXM, "1000000000", A, "2000000000"],          # 1 AXM = 2 A
        "p_ab": [A, "2000000000", B, str(int(1000000000 * skew))],
        "p_b": [AXM, "1000000000", B, "1000000000"],          # 1 AXM = 1 B
    }


FEES = {"p_a": 0.012, "p_ab": 0.024, "p_b": 0.012}


class Math(unittest.TestCase):
    def test_composition_is_exact(self):
        h1 = routes.hop_curve(1000, 3000, 0.012)
        h2 = routes.hop_curve(5000, 700, 0.024)
        c = routes.compose(h1, h2)
        for x in (1, 10, 123.4, 1000, 99999):
            direct = routes.apply(h2, routes.apply(h1, x))
            self.assertAlmostEqual(routes.apply(c, x), direct, places=9)

    def test_best_input_is_the_maximum(self):
        route = routes.cycles(routes.edges(snap_triangle(), FEES))
        best = None
        for r in route:
            x, g = routes.best_input(routes.curve_of(r))
            if g > 0:
                best = (r, x, g)
        r, x, g = best
        cur = routes.curve_of(r)
        for k in (0.5, 0.9, 0.99, 1.01, 1.1, 2):
            self.assertLessEqual(routes.apply(cur, x * k) - x * k, g + 1e-6)

    def test_balanced_pools_give_nothing(self):
        found = routes.best_routes(snap_triangle(skew=1.0), FEES)
        self.assertEqual(found, [])

    def test_fees_eat_small_skew(self):
        # 3 % перекоса меньше, чем 1,2 + 2,4 + 1,2 % комиссий.
        self.assertEqual(routes.best_routes(snap_triangle(1.03), FEES), [])
        self.assertTrue(routes.best_routes(snap_triangle(1.06), FEES))


class Cycles(unittest.TestCase):
    def test_two_three_four_hops(self):
        snap = dict(snap_triangle())
        snap["p_a2"] = [A, "2000000", AXM, "1000000"]        # второй пул AXM/A
        snap["p_bc"] = [B, "1000000", C, "1000000"]
        snap["p_c"] = [C, "1000000", AXM, "1000000"]
        cyc = routes.cycles(routes.edges(snap, {}), AXM, 2, 4)
        lens = sorted({len(c) for c in cyc})
        self.assertEqual(lens, [2, 3, 4])
        for c in cyc:
            self.assertEqual(c[0].given, AXM)
            self.assertEqual(c[-1].got, AXM)
            pools = [h.pool for h in c]
            self.assertEqual(len(pools), len(set(pools)))
            mids = [h.got for h in c[:-1]]
            self.assertEqual(len(mids), len(set(mids)))
            for h1, h2 in zip(c, c[1:]):
                self.assertEqual(h1.got, h2.given)
        self.assertFalse(any(len(c) == 4 for c in routes.cycles(
            routes.edges(snap, {}), AXM, 2, 3)))

    def test_whitelist(self):
        g = routes.edges(snap_triangle(), FEES, pools={"p_a", "p_b"})
        self.assertEqual(routes.cycles(g), [])

    def test_message(self):
        o = routes.best_routes(snap_triangle(), FEES)[0]
        self.assertEqual(o.name(), "AXM→m1aaaa→m1bbbb→AXM")
        m = o.message(50)["route"]
        self.assertEqual([h["pool"] for h in m["hops"]], ["p_a", "p_ab", "p_b"])
        self.assertEqual([h["input"] for h in m["hops"]], ["token1", "token1", "token2"])
        self.assertGreater(int(m["min_return"]), int(m["amount"]))
        self.assertLessEqual(int(m["min_return"]), o.out)

    def test_cap_and_gas(self):
        free = routes.best_routes(snap_triangle(), FEES)[0]
        capped = routes.best_routes(snap_triangle(), FEES, cap=1_000_000)[0]
        self.assertEqual(capped.amount, 1_000_000)
        self.assertLess(capped.gross, free.gross)
        taxed = routes.best_routes(snap_triangle(), FEES, gas=lambda h: 10 ** 12)
        self.assertLess(taxed[0].net, 0)


class Liquidity(unittest.TestCase):
    def test_depth_in_axm(self):
        depth = routes.liquidity(snap_triangle())
        self.assertEqual(depth["p_a"], 2_000_000_000)        # 1000 AXM + 2000 A по 0,5
        self.assertEqual(depth["p_b"], 2_000_000_000)
        # A/B: A по 0,5 AXM, B по 1 AXM.
        self.assertEqual(depth["p_ab"], 1_000_000_000 + 1_100_000_000)
        snap = {"lonely": [A, "5", C, "7"]}
        self.assertEqual(routes.liquidity(snap)["lonely"], 0)


class Backtest(unittest.TestCase):
    def test_windows(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "prices-20261214.jsonl")
            with open(path, "w") as f:
                for i, skew in enumerate([1.0, 1.1, 1.1, 1.0, 1.1]):
                    f.write(json.dumps({"t": 1000 + 300 * i,
                                        "pools": snap_triangle(skew)}) + "\n")
            stat, snaps, ts = routes.backtest([path], FEES, {A: "A", B: "B"})
            self.assertEqual(snaps, 5)
            st = stat["AXM→A→B→AXM (3 ш.)"]
            self.assertEqual(st["win"], 3)
            self.assertEqual(len(st["ep"]), 2)
            text = routes.report(stat, snaps, ts, 0.0007, 0.01)
            self.assertIn("AXM→A→B→AXM", text)


# --- бот --------------------------------------------------------------------

class FakeLcd:
    """whitelist=False: белый список пуст, сейф разрешил код 2, и бот сам
    находит все пулы кода."""

    def __init__(self, snap, balance=50_000_000, limit=None, whitelist=False):
        self.snap = snap
        self.whitelist = whitelist
        self.codes = [] if whitelist else [2]
        self.bal = balance
        self.limit = limit or {"per_trade": "10000000", "daily": "30000000",
                               "day": 0, "spent": "0"}

    def smart(self, contract, q):
        if "trade_policy" in q:
            tok = lambda t: {"native": t} if t == AXM else {"cw20": t}
            pairs = [[p, {"orders": "o", "token1": tok(v[0]),
                          "token2": tok(v[2])}] for p, v in self.snap.items()]
            return {"pairs": pairs if self.whitelist else [],
                    "limits": [["native:uaxm", self.limit]],
                    "route_codes": self.codes}
        if "fee" in q:
            return {"lp_fee_percent": str(FEES[contract] * 100),
                    "protocol_fee_percent": "0"}
        if "token_info" in q:
            return {"symbol": contract[-4:].upper()}
        if "info" in q:
            p = self.snap[contract]
            tok = lambda t: {"native": t} if t == AXM else {"cw20": t}
            return {"token1_denom": tok(p[0]), "token1_reserve": p[1],
                    "token2_denom": tok(p[2]), "token2_reserve": p[3]}
        raise AssertionError(q)

    def balance(self, address, asset):
        return self.bal

    def _get(self, path):
        assert path.startswith("/cosmwasm/wasm/v1/code/2/contracts"), path
        return {"contracts": sorted(self.snap), "pagination": {}}


class FakeWallet:
    gas_adjustment = 1.3

    def __init__(self, gas=900_000, fail=False):
        self.sent, self.gas, self.fail = [], gas, fail

    def simulate(self, msg, contract=None, sequence=None):
        if self.fail:
            raise RuntimeError("route return below min_return")
        return self.gas

    def send(self, msg, contract=None):
        self.sent.append(msg)
        return {"txhash": "ABC", "tx": {"tx": {"auth_info": {"fee": {
            "amount": [{"denom": "uaxm", "amount": "2925"}]}}}}}


class FakeModel:
    def __init__(self, text):
        self.text, self.prompts = text, []

    def decide(self, prompt):
        self.prompts.append(prompt)
        return {"action": "hold", "raw": self.text,
                "verification": {"job_id": 7, "verdict": "valid"}}


class Bot(unittest.TestCase):
    def cfg(self, d, **kw):
        c = dict(arb_bot.DEFAULTS)
        c.update({"account": "vault", "state": os.path.join(d, "s.json"),
                  "journal": os.path.join(d, "j.jsonl"),
                  "gas_prices": "0.0025uaxm", "mode": "auto"})
        c.update(kw)
        return c

    def journal(self, d):
        with open(os.path.join(d, "j.jsonl")) as f:
            return [json.loads(l) for l in f]

    def test_dry_run_writes_route(self):
        with tempfile.TemporaryDirectory() as d:
            bot = arb_bot.ArbBot(self.cfg(d), lcd=FakeLcd(snap_triangle()),
                                 clock=lambda: 86400 * 3)
            bot.step()
            rec = self.journal(d)[-1]
            self.assertEqual(rec["kind"], "dry_run")
            self.assertEqual(rec["hops"], 3)
            self.assertLessEqual(rec["amount"], 5_000_000)   # max_trade
            self.assertIn("route", rec["msg"]["trade"])

    def test_sends_within_vault_limits(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            lcd = FakeLcd(snap_triangle(), balance=50_000_000,
                          limit={"per_trade": "2000000", "daily": "30000000",
                                 "day": 3, "spent": "29000000"})
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=lcd,
                                 wallet=w, clock=lambda: 86400 * 3 + 5)
            bot.step()
            self.assertEqual(len(w.sent), 1)
            amount = int(w.sent[0]["trade"]["route"]["amount"])
            self.assertEqual(amount, 1_000_000)             # остаток суток
            self.assertEqual(self.journal(d)[-1]["kind"], "sent")
            self.assertEqual(bot.stats["sent"], 1)

    def test_hourly_digest_delayed(self):
        with tempfile.TemporaryDirectory() as d:
            clock = [86400 * 3 + 60]
            bot = arb_bot.ArbBot(self.cfg(d, min_profit=10**12),
                                 lcd=FakeLcd(snap_triangle()),
                                 clock=lambda: clock[0])
            for _ in range(3):                # час №1: три проверки
                bot.step()
                clock[0] += 30
            clock[0] += 3600                  # час №2 — сводки ещё нет
            bot.step()
            self.assertFalse(os.path.exists(os.path.join(d, "j.jsonl")) and
                             [r for r in self.journal(d)
                              if r["kind"] == "digest"])
            clock[0] += 3600                  # час №3 — сводка за час №1
            bot.step()
            dg = [r for r in self.journal(d) if r["kind"] == "digest"]
            self.assertEqual(len(dg), 1)
            self.assertEqual(dg[0]["hour"], (86400 * 3) // 3600)
            self.assertEqual(dg[0]["rounds"], 3)
            self.assertEqual(dg[0]["sent"], 0)
            self.assertEqual(dg[0]["best"]["hops"], 3)
            self.assertGreater(dg[0]["best"]["gross"], 0)
            self.assertEqual(dg[0]["min_profit"], 10**12)

    def test_static_mandate_follows_config(self):
        """Мандат из состояния старого запуска не перекрывает arb.json."""
        with tempfile.TemporaryDirectory() as d:
            bot = arb_bot.ArbBot(self.cfg(d, max_trade=5000000, min_profit=20000),
                                 lcd=FakeLcd(snap_triangle()),
                                 clock=lambda: 86400 * 3)
            bot.step()
            bot = arb_bot.ArbBot(self.cfg(d, max_trade=500000000,
                                          min_profit=1000000),
                                 lcd=FakeLcd(snap_triangle()),
                                 clock=lambda: 86400 * 3)
            self.assertEqual(bot.mandate["max_trade"], 500000000)
            self.assertEqual(bot.mandate["min_profit"], 1000000)

    def test_gas_adjustment_from_config(self):
        """Запас газа берётся из настроек; без него — 1,3."""
        sys.path.insert(0, os.path.join(HERE, "..", "daemon"))
        base = dict(arb_bot.DEFAULTS, account="axm1x", key="11" * 32)
        self.assertEqual(arb_bot.make_wallet(base).gas_adjustment, 1.3)
        base["gas_adjustment"] = 1.15
        self.assertEqual(arb_bot.make_wallet(base).gas_adjustment, 1.15)

    def test_no_gas_money_pauses(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            calls = []

            def broke(msg, contract=None):
                calls.append(msg)
                raise RuntimeError("insufficient funds: 640000uaxm < 2380000uaxm")
            w.send = broke
            clock = [86400 * 3]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=w, clock=lambda: clock[0])
            bot.step()
            rec = self.journal(d)[-1]
            self.assertEqual((rec["kind"], rec["pause"]), ("failed", 1800))
            for _ in range(10):                      # 5 минут по 30 с — без попыток
                clock[0] += 30
                bot.step()
            self.assertEqual(len(calls), 1)
            clock[0] += 1800
            bot.step()
            self.assertEqual(len(calls), 2)

    def test_trial_threshold_falls_back_after_two_burns(self):
        with tempfile.TemporaryDirectory() as d:
            clock = [86400 * 3]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False, min_profit="1000000",
                                          min_profit_try="400000"),
                                 lcd=FakeLcd(snap_triangle()), wallet=FakeWallet(),
                                 clock=lambda: clock[0])
            self.assertEqual(bot.threshold(), 400_000)
            bot.burned = [clock[0] - 3600]
            self.assertEqual(bot.threshold(), 400_000)
            bot.burned.append(clock[0] - 60)
            self.assertEqual(bot.threshold(), 1_000_000)
            clock[0] += 86400 - 3600 + 1                  # первый срыв вышел из суток
            self.assertEqual(bot.threshold(), 400_000)

    def test_burn_recorded_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            w.send = lambda msg, contract=None: (_ for _ in ()).throw(RuntimeError("code 5"))
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False, min_profit="20000",
                                          min_profit_try="10000"),
                                 lcd=FakeLcd(snap_triangle()), wallet=w,
                                 clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual(len(bot.burned), 1)

    def test_low_gas_warns_once(self):
        with tempfile.TemporaryDirectory() as d:
            env = os.path.join(d, "tg.env")
            with open(env, "w") as f:
                f.write("TG_TOKEN=t\nADMINS=1, 2\n")
            clock = [86400 * 3]
            lcd = FakeLcd(snap_triangle(), balance=3_000_000)   # 3 AXM у всех
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False, wallet_address="axm1gas",
                                          tg_env=env),
                                 lcd=lcd, wallet=FakeWallet(), clock=lambda: clock[0])
            sent = []
            patch = unittest.mock.patch.object(
                arb_bot.urllib.request, "urlopen",
                lambda req, timeout=20: sent.append(req) or io.BytesIO(b"{}"))
            patch.start()
            self.addCleanup(patch.stop)
            bot.step()
            warns = [r for r in self.journal(d) if r["kind"] == "warn"]
            self.assertEqual(len(warns), 1)
            self.assertEqual(warns[0]["gas_axm"], 3.0)
            self.assertEqual(len(sent), 2)                       # два админа
            clock[0] += 3600
            bot.step()
            self.assertEqual(len([r for r in self.journal(d) if r["kind"] == "warn"]), 1)
            clock[0] += 21600
            bot.step()
            self.assertEqual(len([r for r in self.journal(d) if r["kind"] == "warn"]), 2)

    def test_gas_topup_from_vault(self):
        with tempfile.TemporaryDirectory() as d:
            clock = [86400 * 3]
            lcd = FakeLcd(snap_triangle(), balance=3_000_000)   # 3 AXM на газ
            w = FakeWallet()
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False, wallet_address="axm1gas",
                                          gas_topup_axm=20, gas_topup_day_max=60),
                                 lcd=lcd, wallet=w, clock=lambda: clock[0])
            for _ in range(5):                       # проверка газа раз в 10 мин
                bot.step()
                clock[0] += 601
            pulls = [m for m in w.sent if "withdraw" in m]
            self.assertEqual(len(pulls), 3)          # 3 × 20 = предел 60 за сутки
            self.assertEqual(pulls[0], {"withdraw": {"amount": "20000000"}})
            j = self.journal(d)
            self.assertEqual(len([r for r in j if r["kind"] == "topup"]), 3)
            self.assertTrue(any("предел" in r.get("text", "") for r in j
                                if r["kind"] == "warn"))
            clock[0] += 86400                        # сутки прошли — снова можно
            bot.step()
            self.assertEqual(len([m for m in w.sent if "withdraw" in m]), 4)

    def test_gas_topup_from_other_vault(self):
        with tempfile.TemporaryDirectory() as d:
            to = []
            w = FakeWallet()
            real = w.send
            w.send = lambda msg, contract=None: to.append((contract, msg)) or real(msg, contract)
            cfg = self.cfg(d, dry_run=False, wallet_address="axm1gas",
                           gas_topup_axm=20, gas_topup_from="axm1trader")
            bot = arb_bot.ArbBot(cfg, lcd=FakeLcd(snap_triangle(), balance=3_000_000),
                                 wallet=w, clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual([c for c, m in to if "withdraw" in m], ["axm1trader"])
            self.assertEqual({c for c, m in to if "trade" in m} - {cfg["account"]}, set())

    def test_failed_topup_warns(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            w.send = lambda msg, contract=None: (_ for _ in ()).throw(RuntimeError("owner required"))
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False, wallet_address="axm1gas",
                                          gas_topup_axm=20),
                                 lcd=FakeLcd(snap_triangle(), balance=3_000_000),
                                 wallet=w, clock=lambda: 86400 * 3)
            said = []
            bot.notify = said.append
            bot.check_gas(86400 * 3)
            self.assertEqual(len(said), 1)
            self.assertIn("Автопополнение не прошло", said[0])

    def test_topup_on_insufficient_funds(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            real = w.send
            state = {"broke": True}

            def send(msg, contract=None):
                if "trade" in msg and state["broke"]:
                    raise RuntimeError("insufficient funds")
                if "withdraw" in msg:
                    state["broke"] = False
                return real(msg, contract)
            w.send = send
            clock = [86400 * 3]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False, wallet_address="axm1gas",
                                          gas_topup_axm=20),
                                 lcd=FakeLcd(snap_triangle(), balance=50_000_000),
                                 wallet=w, clock=lambda: clock[0])
            bot.step()                               # отказ → пополнение
            self.assertEqual(self.journal(d)[-1]["pause"], 30)
            clock[0] = bot.pause_until
            bot.step()                               # круг ушёл
            self.assertTrue(any("trade" in m for m in w.sent))

    def test_claim_one_bot_per_route(self):
        with tempfile.TemporaryDirectory() as d:
            bots = []
            for i in range(2):
                sub = os.path.join(d, str(i)); os.makedirs(sub)
                w = FakeWallet()
                bots.append((arb_bot.ArbBot(self.cfg(sub, dry_run=False,
                                                    claim_dir=os.path.join(d, "claims")),
                                            lcd=FakeLcd(snap_triangle()), wallet=w,
                                            clock=lambda: 86400 * 3), w))
            for b, _ in bots:
                b.step()
            sent = [sum("trade" in m for m in w.sent) for _, w in bots]
            self.assertEqual(sent, [1, 0])

    def test_no_gas_is_not_a_failure_streak(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            w.send = lambda msg, contract=None: (_ for _ in ()).throw(
                RuntimeError("insufficient funds"))
            clock = [86400 * 3]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=w, clock=lambda: clock[0])
            for _ in range(3):
                bot.step()
                clock[0] = bot.pause_until
            self.assertEqual(bot.fails, 0)

    def test_repeated_failures_back_off(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            w.send = lambda msg, contract=None: (_ for _ in ()).throw(RuntimeError("code 5"))
            clock = [86400 * 3]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=w, clock=lambda: clock[0])
            pauses = []
            for _ in range(4):
                bot.step()
                pauses.append(self.journal(d)[-1]["pause"])
                clock[0] = bot.pause_until
            self.assertEqual(pauses, [60, 120, 240, 480])

    def test_failed_in_block_route_waits(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            calls = []

            def late(msg, contract=None):
                calls.append(msg)
                raise RuntimeError("route return below min_return: execute wasm")
            w.send = late
            clock = [86400 * 3]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=w, clock=lambda: clock[0])
            bot.step()
            self.assertEqual(len(calls), 1)
            clock[0] = bot.pause_until            # пауза 60 с прошла
            for _ in range(20):                   # этот же круг ещё ждёт
                bot.step()
                clock[0] += 30
            self.assertEqual(len(calls), 1)
            clock[0] = 86400 * 3 + 901
            bot.step()
            self.assertEqual(len(calls), 2)

    def test_digest_says_why_not_sent(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            w.send = lambda msg, contract=None: (_ for _ in ()).throw(
                RuntimeError("insufficient funds"))
            clock = [86400 * 3 + 60]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=w, clock=lambda: clock[0])
            bot.step()
            clock[0] += 1200                  # в паузе: причина та же
            bot.step()
            for _ in range(2):                # сводка пишется часом позже
                clock[0] += 3600
                bot.step()
            dg = [r for r in self.journal(d) if r["kind"] == "digest"]
            self.assertEqual(dg[0]["why"], "нет AXM на газ")
            self.assertEqual(dg[0]["sent"], 0)

    def test_digest_counts_taken_route(self):
        with tempfile.TemporaryDirectory() as d:
            clock = [86400 * 3 + 60]
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=FakeWallet(), clock=lambda: clock[0])
            bot.step()
            for _ in range(2):
                clock[0] += 3600
                bot.step()
            dg = [r for r in self.journal(d) if r["kind"] == "digest"][0]
            self.assertEqual(dg["sent"], 1)
            self.assertEqual(dg["got_gas"], 2925)
            self.assertTrue(dg["best"]["taken"])
            self.assertEqual(dg["txs"], ["ABC"])

    def test_digest_says_daily_limit_is_spent(self):
        with tempfile.TemporaryDirectory() as d:
            clock = [86400 * 3 + 60]
            lim = {"per_trade": "10000000", "daily": "30000000",
                   "day": 3, "spent": "30000000"}
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False),
                                 lcd=FakeLcd(snap_triangle(), limit=lim),
                                 wallet=FakeWallet(), clock=lambda: clock[0])
            bot.step()
            for _ in range(2):
                clock[0] += 3600
                bot.step()
            dg = [r for r in self.journal(d) if r["kind"] == "digest"][0]
            self.assertEqual((dg["rounds"], dg["why"]),
                             (0, "дневной предел сейфа исчерпан"))

    def test_gas_estimate_learns_from_simulation(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet(gas=5_000_000)
            w.send = lambda msg, contract=None: (_ for _ in ()).throw(
                RuntimeError("insufficient funds"))
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=w, clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual(bot.gas_seen[3], int(5_000_000 * 1.3 * arb_bot.gas_price(bot.cfg["gas_prices"])))
            ok = FakeWallet()                 # круг ушёл: оценка — по комиссии
            bot.wallet, bot.pause_until = ok, 0
            bot.step()
            self.assertEqual(bot.gas_seen[3], 2925)

    def test_simulation_retries_sequence_of_other_bot(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet()
            seen = []

            def sim(msg, contract=None, sequence=None):
                seen.append(sequence)
                if sequence != 218:
                    raise RuntimeError("account sequence mismatch, expected 218, got 217")
                return 900_000
            w.simulate = sim
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False), lcd=FakeLcd(snap_triangle()),
                                 wallet=w, clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual(seen, [None, 218])
            self.assertEqual(len(w.sent), 1)

    def test_simulation_failure_skips(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet(fail=True)
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False),
                                 lcd=FakeLcd(snap_triangle()), wallet=w,
                                 clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual(w.sent, [])
            self.assertEqual(self.journal(d)[-1]["kind"], "skip")

    def test_expensive_gas_skips(self):
        with tempfile.TemporaryDirectory() as d:
            w = FakeWallet(gas=900_000)
            bot = arb_bot.ArbBot(self.cfg(d, dry_run=False, gas_prices="1.5uaxm"),
                                 lcd=FakeLcd(snap_triangle(1.07)), wallet=w,
                                 clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual(w.sent, [])

    def test_model_mandate_controls_bot(self):
        with tempfile.TemporaryDirectory() as d:
            model = FakeModel('<think>...</think> {"enabled": true, '
                              '"max_trade_axm": 1.5, "min_profit_axm": 0.001, '
                              '"max_hops": 9, "reason": "окна есть"}')
            bot = arb_bot.ArbBot(self.cfg(d, mandate="model"),
                                 lcd=FakeLcd(snap_triangle()), model=model,
                                 clock=lambda: 86400 * 3)
            self.assertFalse(bot.mandate["enabled"])         # до мандата выключен
            bot.step()
            m = bot.mandate
            self.assertTrue(m["enabled"])
            self.assertEqual(m["max_trade"], 1_500_000)
            self.assertEqual(m["min_profit"], 20_000)        # не ниже жёсткого
            self.assertEqual(m["max_hops"], 4)               # не выше жёсткого
            kinds = [r["kind"] for r in self.journal(d)]
            self.assertEqual(kinds, ["mandate", "dry_run"])
            self.assertEqual(self.journal(d)[0]["verification"]["job_id"], 7)
            self.assertEqual(self.journal(d)[1]["amount"], 1_500_000)
            bot.step()                                       # мандат на сутки
            self.assertEqual(len(model.prompts), 1)

    def test_model_can_switch_off(self):
        with tempfile.TemporaryDirectory() as d:
            model = FakeModel('{"enabled": false, "reason": "газ дороже"}')
            bot = arb_bot.ArbBot(self.cfg(d, mandate="model"),
                                 lcd=FakeLcd(snap_triangle()), model=model,
                                 clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual([r["kind"] for r in self.journal(d)], ["mandate"])

    # агент сам торгует связками
    def agent(self, d, model, gate=True, **kw):
        g = os.path.join(d, "ready")
        if gate:
            open(g, "w").close()
        cfg = self.cfg(d, mode="agent", model_gate=g,
                       signal_file=os.path.join(d, "signal.json"), **kw)
        clock = [86400 * 3]
        bot = arb_bot.ArbBot(cfg, lcd=FakeLcd(snap_triangle()), model=model,
                             wallet=FakeWallet(), clock=lambda: clock[0])
        return bot, clock

    def signal(self, d):
        with open(os.path.join(d, "signal.json")) as f:
            return json.load(f)

    def test_agent_picks_route_and_lot(self):
        with tempfile.TemporaryDirectory() as d:
            model = FakeModel('{"action": "route", "id": 2, "reason": "половина лота"}')
            model.decide = lambda p, m=model: (m.prompts.append(p), {
                "action": "route", "id": 2, "reason": "половина лота",
                "raw": m.text, "verification": {"job_id": 9}})[1]
            bot, _ = self.agent(d, model)
            bot.step()
            prompt = model.prompts[0]
            self.assertIn("1. AXM→", prompt)
            self.assertIn("комиссия 2.4%", prompt)
            self.assertIn("тейк-профит сейфа", prompt)
            self.assertLessEqual(len(prompt), 3500)
            recs = self.journal(d)
            self.assertEqual([r["kind"] for r in recs], ["decision", "dry_run"])
            opts = recs[0]["options"]
            self.assertEqual(opts[1]["amount"], opts[0]["amount"] // 2)
            self.assertEqual(recs[1]["amount"], opts[1]["amount"])
            self.assertEqual(recs[0]["verification"]["job_id"], 9)
            self.assertEqual(self.signal(d)["pairs"], [])   # спросили — узлы можно снять

    def test_agent_hold_and_no_reask(self):
        with tempfile.TemporaryDirectory() as d:
            model = FakeModel("")
            model.decide = lambda p, m=model: (m.prompts.append(p), {
                "action": "hold", "reason": "ловушка", "raw": ""})[1]
            bot, clock = self.agent(d, model)
            bot.step()
            self.assertEqual(self.journal(d)[-1]["kind"], "decision")
            clock[0] += 600
            bot.step()
            self.assertEqual(len(model.prompts), 1)          # та же связка — не спрашиваем
            clock[0] += 21600
            bot.step()
            self.assertEqual(len(model.prompts), 2)

    def test_agent_signal_without_nodes(self):
        with tempfile.TemporaryDirectory() as d:
            model = FakeModel("")
            bot, _ = self.agent(d, model, gate=False)
            bot.step()
            self.assertEqual(model.prompts, [])
            sig = self.signal(d)
            self.assertEqual(sig["source"], "arb")
            self.assertTrue(sig["pairs"])                    # будильник поднимет узлы

    def test_agent_rechecks_fresh_reserves(self):
        with tempfile.TemporaryDirectory() as d:
            model = FakeModel("")
            bot, _ = self.agent(d, model)
            def decide(p):
                bot.lcd.snap = snap_triangle(1.0)            # окно закрылось
                return {"action": "route", "id": 1, "raw": ""}
            model.decide = decide
            bot.step()
            self.assertEqual(self.journal(d)[-1]["kind"], "skip")

    def test_agent_bad_id(self):
        with tempfile.TemporaryDirectory() as d:
            model = FakeModel("")
            model.decide = lambda p: {"action": "route", "id": 0, "raw": ""}
            bot, _ = self.agent(d, model)
            bot.step()
            self.assertEqual(self.journal(d)[-1]["why"], "нет такого варианта")

    def test_whitelist_universe(self):
        with tempfile.TemporaryDirectory() as d:
            bot = arb_bot.ArbBot(self.cfg(d, universe="whitelist"),
                                 lcd=FakeLcd(snap_triangle(), whitelist=True),
                                 clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual(self.journal(d)[-1]["kind"], "dry_run")

    def test_all_without_codes_warns(self):
        with tempfile.TemporaryDirectory() as d:
            lcd = FakeLcd(snap_triangle())
            lcd.codes = []                          # ни белого списка, ни кодов
            bot = arb_bot.ArbBot(self.cfg(d), lcd=lcd, clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual([r["kind"] for r in self.journal(d)], ["warn"])

    def test_pool_codes_for_old_vault_dry_run(self):
        with tempfile.TemporaryDirectory() as d:
            lcd = FakeLcd(snap_triangle())
            lcd.codes = []                          # старый сейф без route_codes
            bot = arb_bot.ArbBot(self.cfg(d, pool_codes=[2]), lcd=lcd,
                                 clock=lambda: 86400 * 3)
            bot.step()
            self.assertEqual([r["kind"] for r in self.journal(d)], ["dry_run"])

    def test_shallow_pools_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            bot = arb_bot.ArbBot(self.cfg(d, min_liquidity_axm=5000),
                                 lcd=FakeLcd(snap_triangle()),
                                 clock=lambda: 86400 * 3)
            bot.step()                              # пулы по ~2000 AXM
            self.assertFalse(os.path.exists(os.path.join(d, "j.jsonl")))

    def test_garbage_mandate_means_off(self):
        m = arb_bot.clamp_mandate(arb_bot.parse_mandate("не знаю"),
                                  dict(arb_bot.DEFAULTS))
        self.assertFalse(m["enabled"])


if __name__ == "__main__":
    unittest.main()
