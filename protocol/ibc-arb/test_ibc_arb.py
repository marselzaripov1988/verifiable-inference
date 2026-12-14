"""python3 -m unittest test_ibc_arb (из каталога protocol/ibc-arb)."""
import io
import json
import os
import tempfile
import unittest
import urllib.error

import ibc_arb_report as R
import ibc_probe as P

X_A, X_B, AXM_B = "axm1tokx", "ibc/X", "ibc/AXM"


def write_chain(d, rows, pool, a_denom, x_denom, fee):
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "prices-20261214.jsonl"), "w") as f:
        for t, ra, rx in rows:
            f.write(json.dumps({"t": t, "pools": {pool: [a_denom, str(ra), x_denom, str(rx)]}}) + "\n")
    json.dump({pool: fee}, open(os.path.join(d, "fees.json"), "w"))
    json.dump({x_denom: "X"}, open(os.path.join(d, "names.json"), "w"))


class Math(unittest.TestCase):
    def test_equal_prices_no_window(self):
        pa = ("pa", ["uaxm", "1000000000", X_A, "1000000000"])
        pb = ("pb", [AXM_B, "1000000000", X_B, "1000000000"])
        fn = lambda n: R.round_trip(pa, pb, {}, {}, X_A, X_B, "uaxm", AXM_B, n)[0]
        g, _ = R.best(fn, 0.0)
        self.assertLess(g, 0)            # одни комиссии

    def test_spread_gives_window(self):
        # В A X дешевле (AXM:X = 1:1.2), в B — 1:0.8: купить в A, продать в B.
        pa = ("pa", ["uaxm", "1000000000", X_A, "1200000000"])
        pb = ("pb", [AXM_B, "1000000000", X_B, "800000000"])
        fn = lambda n: R.round_trip(pa, pb, {"pa": 0.003}, {"pb": 0.003},
                                    X_A, X_B, "uaxm", AXM_B, n)[0]
        g, size = R.best(fn, 0.0014)
        self.assertGreater(g, 1)
        self.assertIn(size, R.GRID)

    def test_reserve_order_does_not_matter(self):
        p1 = ("p", ["uaxm", "1000", X_A, "2000"])
        p2 = ("p", [X_A, "2000", "uaxm", "1000"])
        self.assertAlmostEqual(R.swap(p1, {}, "uaxm", 10), R.swap(p2, {}, "uaxm", 10))


class Report(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        da, db = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "b")
        # Окно на первых двух срезах; к третьему цена в B выровнялась.
        write_chain(da, [(0, 10**9, 12 * 10**8), (300, 10**9, 12 * 10**8),
                         (600, 10**9, 12 * 10**8)], "pa", "uaxm", X_A, 0.003)
        write_chain(db, [(10, 10**9, 8 * 10**8), (310, 10**9, 8 * 10**8),
                         (610, 10**9, 12 * 10**8)], "pb", AXM_B, X_B, 0.003)
        self.cfg = {"a": {"name": "A", "dir": da}, "b": {"name": "B", "dir": db},
                    "assets": {"uaxm": AXM_B, X_A: X_B}, "latency": 60,
                    "ibc_cost": 0.02, "rebalance_every": 10, "min_gain": 0.01}

    def run_(self):
        a = R.Chain(self.cfg["a"], R.AXM)
        b = R.Chain(self.cfg["b"], AXM_B)
        return R.analyse(self.cfg, a, b), a, b

    def test_window_and_transfer(self):
        (stat, na, nb, *_), a, b = self.run_()
        st = stat["X: купить в A, продать в B"]
        self.assertEqual((na, nb, st["n"], st["win"]), (3, 3, 3, 2))
        self.assertEqual(len(st["ep"]), 1)
        # Первая сделка: продажа в B на срезе 310 — окно ещё открыто;
        # вторая: срез 610 — цена выровнялась, перевод в минус.
        self.assertEqual((st["tr_try"], st["tr_ok"]), (2, 1))
        self.assertEqual(stat["X: купить в B, продать в A"]["win"], 0)

    def test_render(self):
        res, a, b = self.run_()
        text = R.render(self.cfg, a, b, res)
        self.assertIn("1 из 2", text)

    def test_no_common_pairs(self):
        self.cfg["assets"] = {"uaxm": AXM_B}
        res, a, b = self.run_()
        self.assertIn("Общих пар", R.render(self.cfg, a, b, res))


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener(routes):
    def op(req, timeout=0):
        path = req.full_url.split("example", 1)[1].split("?")[0]
        if path not in routes:
            raise urllib.error.HTTPError(req.full_url, 501, "Not Implemented", {},
                                         io.BytesIO(b'{"code":12,"message":"Not Implemented"}'))
        v = routes[path]
        if isinstance(v, Exception):
            raise v
        return FakeResp(json.dumps(v).encode())
    return op


class Probe(unittest.TestCase):
    NODE = {"/cosmos/base/tendermint/v1beta1/node_info": {
        "default_node_info": {"network": "axiome-3"},
        "application_version": {"version": "2.3.0"}}}

    def test_no_ibc(self):
        r = P.probe(P.Lcd("http://example", opener(self.NODE)))
        self.assertEqual(r["ibc"], P.ABSENT)
        self.assertEqual(r["ica_controller"], P.ABSENT)
        self.assertIn("нет в сборке", P.report(r))

    def test_channels(self):
        routes = dict(self.NODE)
        routes.update({
            "/ibc/core/channel/v1/channels": {"channels": [{
                "port_id": "transfer", "channel_id": "channel-0", "state": "STATE_OPEN",
                "connection_hops": ["connection-0"],
                "counterparty": {"channel_id": "channel-7"}}], "pagination": {}},
            "/ibc/core/channel/v1/channels/channel-0/ports/transfer/client_state": {
                "identified_client_state": {"client_state": {"chain_id": "crossfi-1"}}},
            "/ibc/core/connection/v1/connections": {"connections": [{}], "pagination": {}},
            "/ibc/apps/transfer/v1/params": {"params": {"send_enabled": True}},
            "/ibc/apps/transfer/v1/denoms": {"denoms": [{"base": "uatom", "trace": [
                {"port_id": "transfer", "channel_id": "channel-0"}]}], "pagination": {}},
            "/ibc/apps/interchain_accounts/controller/v1/params": {
                "params": {"controller_enabled": True}},
            "/ibc/apps/interchain_accounts/host/v1/params": {
                "params": {"host_enabled": False, "allow_messages": []}},
        })
        r = P.probe(P.Lcd("http://example", opener(routes)))
        self.assertEqual(r["channels"][0]["counterparty_chain"], "crossfi-1")
        text = P.report(r)
        self.assertIn("открытых 1", text)
        self.assertIn("crossfi-1", text)
        self.assertIn("uatom (transfer/channel-0)", text)
        self.assertIn("контроллер: да; хост: выключен", text)

    def test_network_failure_is_not_absence(self):
        routes = dict(self.NODE)
        routes["/ibc/core/channel/v1/channels"] = OSError("timeout")
        r = P.probe(P.Lcd("http://example", opener(routes)))
        self.assertEqual(r["ibc"], P.FAIL)


if __name__ == "__main__":
    unittest.main()
