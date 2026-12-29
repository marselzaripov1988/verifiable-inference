"""Проверка proverka.py на поддельной сети: обрыв в случайном месте,
повторный запуск, и так до конца. Деньги не должны ни пропасть, ни уйти
дважды. Запуск: python3 test_proverka.py"""

import hashlib
import io
import contextlib
import os
import random
import tempfile

os.environ["PROVERKA_DIR"] = tempfile.mkdtemp()
import proverka as p  # noqa: E402

AXM, ME, FEE = p.AXM, "me", 200_000


class Crash(Exception):
    pass


class World:
    """Сеть и сервис сразу. Комиссии и траты считаются отдельно."""

    def __init__(self, rng, chance):
        self.rng, self.chance = rng, chance
        self.t = 1e9
        self.bal, self.tok = {ME: p.NEED + 5 * AXM}, {}
        self.v, self.svc, self.orders, self.txs = {}, {}, {}, {}
        self.seq = self.fees = self.rent = 0
        self.start = self.total()

    def total(self):
        return sum(self.bal.values()) + sum(
            o["amount"] for o in getattr(self, "orders", {}).values())

    def shake(self):
        if self.rng.random() < self.chance:
            raise Crash

    def move(self, a, b, n):
        assert 0 < n <= self.bal.get(a, 0), (a, b, n)
        self.bal[a] -= n
        self.bal[b] = self.bal.get(b, 0) + n

    def fee(self):
        self.seq += 1
        self.bal[ME] -= FEE
        self.fees += FEE

    # --- кошелёк
    def address(self):
        return ME

    def account(self):
        self.shake()
        return 1, self.seq

    def send(self, msg, funds=None, contract=None):
        self.shake()
        self.fee()
        (k, m), = msg.items()
        if k == "create_account":
            v = f"v{len(self.v) + 1}"
            self.v[v] = {"runtime": None, "pairs": [], "limits": []}
            self.move(ME, v, int(funds[:-4]))
        elif k == "trade":
            (k, m), = m.items()
            if k == "set_pair":
                self.v[contract]["pairs"] = [[m["pool"], m]]
            elif k == "set_limit":
                self.v[contract]["limits"] = [m]
            else:
                o = self.orders.pop(m["id"])
                assert o["owner"] == contract
                self.bal[contract] += o["amount"]
        elif k == "set_runtime":
            self.v[contract]["runtime"] = {"address": m["address"]}
        elif k == "revoke_runtime":
            self.v[contract]["runtime"] = None
        elif k == "withdraw":
            self.move(contract, ME, int(m["amount"]))
        elif k == "withdraw_cw20":
            n = self.tok.pop((m["token"], contract))
            assert n == int(m["amount"])
            self.tok[m["token"], ME] = self.tok.get((m["token"], ME), 0) + n
        elif k == "transfer":
            n = self.tok.pop((contract, ME))
            assert m["recipient"] == p.BACK
            self.tok[contract, p.BACK] = self.tok.get(
                (contract, p.BACK), 0) + n
        self.shake()

    def prepare_transfer(self, to, amount, most=False):
        self.shake()
        if most:
            amount = min(amount, self.bal[ME] - FEE)
            if amount <= 0:
                return None, None, self.seq, 0
        raw = f"{self.seq}|{to}|{amount}|{self.rng.random()}".encode()
        return raw, hashlib.sha256(raw).hexdigest(), self.seq, amount

    def _broadcast(self, raw):
        self.shake()
        seq, to, n, _ = raw.decode().split("|")
        if int(seq) != self.seq:
            raise p.tx.TxFailed("code=32: account sequence mismatch")
        self.fee()
        self.move(ME, to, int(n))
        self.txs[hashlib.sha256(raw).hexdigest()] = {"code": 0}
        self.shake()

    def find_tx(self, h):
        return self.txs.get(h)

    # --- сеть
    def smart(self, c, q):
        self.shake()
        (k, m), = q.items()
        if k == "accounts_of":
            return {"accounts": sorted(self.v)}
        if k == "trade_policy":
            if c == p.PAIRS_FROM:
                return {"pairs": [[x, {
                    "orders": "ord" + x, "token1": {"native": "uaxm"},
                    "token2": {"cw20": "tok" + x}}] for x in p.POOLS]}
            return self.v[c]
        if k == "account":
            return self.v[c]
        if k == "balance":
            return {"balance": str(self.tok.get((c, m["address"]), 0))}
        if k == "orders":
            return [[i, o] for i, o in sorted(self.orders.items())
                    if o["at"] == c and i > m.get("start_after", 0)][:30]
        raise AssertionError(q)

    # --- сервис: свой остаток он видит с опозданием
    def api(self, method, path, body=None, soft=()):
        self.shake()
        if body:
            v = body["vault"]
            self.svc.setdefault(v, {"runtime": "rt-" + v, "launches": [],
                                    "refunds": []})
            return {"runtime": "rt-" + v, "start_msg": {
                "set_runtime": {"address": "rt-" + v}}}
        v = path.split("/")[3]
        a = self.svc.get(v)
        if a is None:
            return None
        for x in a["refunds"]:
            if x["state"] == "pending" and self.rng.random() < 0.5:
                n = self.bal.get(a["runtime"], 0)
                if n > FEE:
                    self.bal[a["runtime"]] = 0
                    self.bal[ME] += n - FEE
                    self.fees += FEE
                x["state"] = "done"
        if path.endswith("/withdraw"):
            assert self.v[v]["runtime"] is None
            if self.rng.random() < 0.3:
                assert 409 in soft and 503 in soft
                return None
            a["refunds"].append({"state": "pending"})
        return a

    def sleep(self, s):
        self.t += s
        live = [v for v in self.v if self.v[v]["runtime"]]
        if s == 60 and len(live) == 2 and not self.rent:
            for i, v in enumerate(live):
                self.move("rt-" + v, "rent", 400 * AXM)
                self.svc[v]["launches"] = [
                    {"ok": True, "ended_at": 1, "state": "done"}]
                (pool, x), = self.v[v]["pairs"]
                self.tok[x["token2"]["cw20"], v] = 77
                for j in range(35):              # длиннее одной страницы
                    self.orders[1000 * i + j + 1] = {
                        "owner": v if j == 34 else "чужой", "at": x["orders"],
                        "amount": AXM if j == 34 else 0}
                self.bal[v] -= AXM
            self.rent = 800 * AXM


def run(seed, chance):
    w = World(random.Random(seed), chance)
    for f in os.listdir(p.HOME):
        os.remove(os.path.join(p.HOME, f))
    p.smart, p.api, p.axm = w.smart, w.api, lambda a: w.bal.get(a, 0)
    p.env = lambda: {"FACTORY": "f"}
    p.time.time, p.time.sleep = lambda: w.t, w.sleep
    crashes = 0
    while True:
        try:
            p.vse(w)
            break
        except (Crash, SystemExit, p.tx.TxFailed):
            crashes += 1
            w.t += 60
            assert crashes < 5000, "не доходит до конца"
    assert w.total() == w.start - w.fees, "монеты не сходятся"
    assert w.bal["rent"] == 800 * AXM
    assert w.bal[p.NODE2] == 10 * AXM, "node2 пополнен не один раз"
    left = sum(n for a, n in w.bal.items()
               if a not in ("rent", p.NODE2, p.BACK))
    assert left < p.DUST, f"застряло {left}"
    assert {a for _, a in w.tok} == {p.BACK} and len(w.tok) == 2, w.tok
    return crashes


if __name__ == "__main__":
    n = 0
    with contextlib.redirect_stdout(io.StringIO()):
        for i in range(400):
            n += run(i, (0, 0.02, 0.05, 0.1)[i % 4])
    print(f"400 прогонов, {n} обрывов: деньги сошлись в каждом")
