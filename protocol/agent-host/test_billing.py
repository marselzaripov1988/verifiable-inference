#!/usr/bin/env python3
"""Проверка денег сервиса без сети: `python3 test_billing.py`.

Цепочка здесь — словари, но переводы собирает и подписывает настоящий
`wallet.Wallet`, а карты включает настоящий `budilnik.tick`."""

import base64
import hashlib
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "raspisanie"))
import billing        # noqa: E402
import budilnik       # noqa: E402
import host as h      # noqa: E402
import vecher         # noqa: E402
import wallet         # noqa: E402

FAILS = []
AXM = 1_000_000
T = [1_800_000_000.0]
OWNER, OWNER2 = "axm1" + "y" * 38, "axm1" + "x" * 38
SERVICE = "axm1" + "s" * 38
VAULTS = ["axm1" + c * 58 for c in "qpzr"]
REG, FACT = "axm1registry", "axm1factory"
FEE = 150_000                              # 100000 газа по 1,5


def check(name, ok, info=""):
    print(("ok   " if ok else "FAIL ") + name + (f" — {info}" if info and
                                                  not ok else ""))
    if not ok:
        FAILS.append(name)


def refused(fn):
    try:
        fn()
    except h.Refused as e:
        return e.code


class Ledger:
    """Цепочка: остатки, номера счетов, сделки. `mode` портит отправку."""

    def __init__(self):
        self.axm, self.bartr, self.seq, self.txs = {}, {}, {}, {}
        self.acc, self.mode, self.sent = {}, "ok", []
        self.usd = 2000

    def query(self, contract, q):
        if "creator_of" in q:
            return "axm1creator"
        if "account" in q:
            return json.loads(json.dumps(self.acc[contract]))
        if "accounts_of" in q:
            return {"accounts": []}
        if "trade_policy" in q:
            return {"pairs": [["axm1pool", {
                "orders": "axm1o", "token1": {"native": "uaxm"},
                "token2": {"cw20": "axm1t"}}]], "limits": [["native:uaxm", {
                    "per_trade": "5000000", "daily": "5000000"}]]}
        if "token1_for_token2_price" in q:
            if not self.usd:
                raise h.chain.ChainUnavailable("нет связи")
            n = int(q["token1_for_token2_price"]["token1_amount"])
            return {"token2_amount": str(n // self.usd)}
        if "balance" in q:
            return {"balance": str(self.bartr.get(
                q["balance"]["address"], 0))}
        if "token_info" in q:
            return {"symbol": "TST"}
        raise AssertionError(q)

    def wallet(self, key):
        w = wallet.Wallet(REG, key, gas_prices="1.5uaxm", http=None)
        w.gas_adjustment = 1
        me = w.address()
        orig = w.prepare_transfer

        def prepare(to, amount, denom, token=None, most=False):
            out = orig(to, amount, denom, token, most)
            if out[1]:
                self.txs.setdefault("plan", {})[out[1]] = (
                    me, to, out[3], token, out[2])
            return out
        w.prepare_transfer = prepare

        def http(method, path, body=None):
            if "node_info" in path:
                return 200, {"default_node_info": {"network": "axiome-3"}}
            if "/accounts/" in path:
                return 200, {"account": {"account_number": "7", "sequence":
                                         str(self.seq.get(me, 0))}}
            if "/balances/" in path:
                return 200, {"balance": {"amount": str(self.axm.get(me, 0))}}
            if path.endswith("/simulate"):
                return 200, {"gas_info": {"gas_used": "60000"}}
            if method == "POST":
                x = hashlib.sha256(base64.b64decode(
                    body["tx_bytes"])).hexdigest().upper()
                self.sent.append(x)
                if self.mode == "reject":
                    return 200, {"tx_response": {
                        "code": 32, "raw_log": "account sequence mismatch"}}
                if self.mode == "lost":
                    raise wallet.tx.TxFailed("connection: оборвалось")
                self.land(x)
                if self.mode == "landed-but-error":
                    raise wallet.tx.TxFailed("connection: оборвалось")
                return 200, {"tx_response": {"code": 0, "txhash": x}}
            x = path.rsplit("/", 1)[1]
            if self.mode == "blind":
                return 500, {"message": "LCD упал"}
            if x in self.txs:
                return 200, {"tx_response": self.txs[x]}
            return 404, {"message": "tx not found"}
        w.http = http
        return w

    def land(self, x):
        me, to, amount, token, seq = self.txs["plan"][x]
        if x in self.txs or seq != self.seq.get(me, 0):
            return
        self.seq[me] = seq + 1
        self.axm[me] -= FEE
        book = self.bartr if token else self.axm
        assert book[me] >= amount, "перевели больше, чем есть"
        book[me] -= amount
        book[to] = book.get(to, 0) + amount
        self.txs[x] = {"code": 0, "txhash": x}


class Proc:
    returncode = None

    def __init__(self, *a, **k):
        pass

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, *_):
        return 0


def make(n=1, limit=2000, balance=1000, **env):
    """Сервис с `n` включёнными агентами и настоящий будильник рядом."""
    d = tempfile.mkdtemp()
    cfg = h.Config({"REGISTRY": REG, "FACTORY": FACT, "RENT_USD": "0.45", "API_TOKEN": "x",
                    "PUBLIC_URI": "https://h", "DIR": d, "LIVE": "1",
                    "SERVICE_WALLET": SERVICE,
                    "ALARM_STATE": os.path.join(d, "budilnik.json"), **env})
    c = Ledger()
    procs = h.Processes(cfg, popen=Proc, now=lambda: T[0])
    host = h.Host(cfg, h.Store(os.path.join(d, "host.sqlite")), procs,
                  query=c.query, now=lambda: T[0],
                  balance=lambda a: c.axm.get(a, 0),
                  wallet_of=lambda row: c.wallet(h.sign.load_key(
                      os.path.join(procs.dir(row), "runtime.key"))))
    for v in VAULTS[:n]:
        c.acc[v] = {"registry": REG, "owner": OWNER, "ownership_epoch": 0,
                    "runtime": None}
        a = turn_on(host, c, v, limit)
        c.axm[a["runtime"]] = balance * AXM
    host.tick()
    return host, c


def turn_on(host, c, v, limit):
    a = host.issue(v, limit * AXM)
    c.acc[v]["runtime"] = dict(a["start_msg"]["set_runtime"])
    return a


def want(host, *slots):
    """Трейдеры этих агентов просят модель, остальные молчат."""
    for row in host.store.latest():
        s = row["slot"]
        with open(os.path.join(host.procs.dir(row), "signal.json"), "w") as f:
            json.dump({"t": int(T[0]), "pairs": ["AXM/TST"] if s in slots
                       else [], "why": {"AXM/TST": "цена"}}, f)


def common(host):
    return json.load(open(os.path.join(host.cfg.dir, "signal.json")))


class Alarm:
    """budilnik.tick с подставленной арендой."""

    def __init__(self, host, dph=0.45, rc=0):
        self.host, self.rc, self.calls, self.dph = host, rc, [], dph
        vecher.HOME = budilnik.vecher.HOME = __import__("pathlib").Path(
            host.cfg.dir)
        vecher.log = lambda *a: None
        self.conf = {"budilnik": {
            "signal_file": os.path.join(host.cfg.dir, "signal.json"),
            "gate_file": host.cfg.gate, "min_gap_h": 0, "max_per_day": 99}}

    def run(self, s, *args):
        self.calls.append(args)
        if args[0] == "up":
            t0 = T[0]
            vecher.load_state = lambda: {"node1": {"instance": 1},
                                         "node2": {"instance": 2}}
            vecher.show = lambda conf, i: {"dph_total": self.dph,
                                           "start_date": t0}
            T[0] += 600
            return self.rc
        return 0

    def tick(self):
        budilnik.tick(self.conf, clock=lambda: T[0], run=self.run)


def bal(host, c, v):
    return c.axm[host.store.get(v)["address"]]


def cycle(host, alarm, slots, minutes=20):
    """Полный запуск: сигнал, карты, вопрос, карты выключены, расчёт."""
    want(host, *slots)
    host.tick()
    alarm.tick()
    want(host, *slots)
    host.tick()
    T[0] += minutes * 60
    want(host)
    host.tick()
    alarm.tick()
    for _ in range(3):
        T[0] += 30
        host.tick()


# --- кто платит вместе
G = billing.group
check("один покрывает сам", G({1: 900}, 900) == ([1], 900))
check("один не покрывает", G({1: 899}, 900) == ([], 0))
check("двое делят поровну", G({1: 450, 2: 900}, 900) == ([1, 2], 450))
check("кому доля не по силам, того не берут",
      G({1: 900, 2: 100}, 900) == ([1], 900))
check("берётся самая большая группа",
      G({1: 300, 2: 300, 3: 300, 4: 10}, 900) == ([1, 2, 3], 300))
check("вместе хватает, а поровну нет — не включаем",
      G({1: 800, 2: 100}, 900) == ([], 0))
check("нулевой предел не участвует", G({1: 0}, 0) == ([], 0))

# --- предел подписывает владелец
host, c = make(limit=0)
v = VAULTS[0]
want(host, 1)
host.tick()
check("без предела карты не включаются", common(host)["pairs"] == []
      and host.status(v)["rent"]["status"] == "off")
host.issue(v, 5000 * AXM)
host.tick()
check("просьба без подписи предел не меняет",
      host.status(v)["rent"]["max_uaxm"] == "0")
turn_on(host, c, v, 950)
want(host, 1)
host.tick()
check("подписанный предел действует", common(host)["agents"]["slots"] == [1])
c.acc[v]["runtime"]["expires_at"] += 77
host.tick()
check("чужой срок в сейфе — предел 0",
      host.status(v)["rent"]["max_uaxm"] == "0")
u = {host.issue(v, n)["start_msg"]["set_runtime"]["expires_at"]
     for n in (1, 2, 3)}
check("у разных пределов разные сроки", len(u) == 3)
check("GET не отдаёт сообщение на подпись", "start_msg" not in host.status(v))
for bad in (-1, "1.5", True, None, "9" * 14, [], "١"):
    check(f"предел {bad!r} отклонён",
          refused(lambda: host.issue(v, bad)) == 400)

# --- баланс решает, включать ли карты
host, c = make(balance=929)
want(host, 1)
host.tick()
check("запас на вопросы не тратится на аренду", common(host)["pairs"] == [])
st = host.status(v)["rent"]
check("видно, что нужны другие участники",
      (st["status"], st["needs_agents"], st["full_uaxm"])
      == ("needs_others", 2, str(900 * AXM)), st)
c.axm[host.store.get(v)["address"]] = 930 * AXM
host.tick()
check("хватило ровно — карты включаются", common(host)["pairs"]
      == ["a1:AXM/TST"])
c.usd = 0
host.tick()
check("нет курса — карты не включаются", common(host)["pairs"] == [])

# --- запуск одного агента: списана настоящая цена
host, c = make()
al = Alarm(host)
cycle(host, al, [1])
check("карты включались и выключались", al.calls == [("up",), ("down",)])
# две карты по 0,45 $/ч, 30 минут, 2000 AXM за доллар
check("списана настоящая цена", c.axm.get(SERVICE) == 900 * AXM,
      c.axm.get(SERVICE))
got = c.axm[SERVICE]
for _ in range(5):
    T[0] += 60
    host.tick()
check("второй раз не списывается", c.axm[SERVICE] == got)
L = host.status(v)["launches"][0]
check("запуск виден в истории", L["ok"] and L["state"] == "done"
      and L["share_uaxm"] == str(got) and len(L["txhash"]) == 64, L)

# --- дешевле и дороже предельной доли
host, c = make()
cycle(host, Alarm(host, dph=0.2), [1])
check("дешёвая аренда — списано меньше", c.axm[SERVICE] == 400 * AXM,
      c.axm[SERVICE])
host, c = make()
cycle(host, Alarm(host, dph=2), [1])
check("дорогая аренда — не больше названного", c.axm[SERVICE] == 900 * AXM,
      c.axm[SERVICE])

# --- трое делят, четвёртый не платит и карт не получает
host, c = make(n=4, limit=310)
turn_on(host, c, VAULTS[3], 10)
host.tick()
al = Alarm(host, dph=0.3)
want(host, 1, 2, 3, 4)
host.tick()
check("участвуют трое", common(host)["agents"]["slots"] == [1, 2, 3])
al.tick()
host.tick()
ready = [os.path.exists(os.path.join(host.cfg.dir, f"agents/{i}/nodes-ready"))
         for i in (1, 2, 3, 4)]
check("карты доступны только тем, кто платит",
      ready == [True, True, True, False], ready)
check("вывод во время запуска отклонён", (c.acc[v].update(runtime=None),
      refused(lambda: host.withdraw(v)))[1] == 409)
T[0] += 1200
want(host, 4)
host.tick()
check("сигнал неучастника карты не держит", common(host)["pairs"] == [])
al.tick()
for _ in range(3):
    T[0] += 30
    host.tick()
check("аренда поделена на троих", c.axm[SERVICE] == 600 * AXM
      and bal(host, c, VAULTS[3]) == 1000 * AXM, c.axm[SERVICE])
check("файлы готовности убраны", not os.path.exists(os.path.join(
    host.cfg.dir, "agents/2/nodes-ready")))
check("баланс = было − доля − комиссия",
      bal(host, c, VAULTS[1]) == 800 * AXM - FEE)

# --- карты не поднялись
host, c = make()
al = Alarm(host, rc=1)
want(host, 1)
host.tick()
al.tick()
for _ in range(3):
    T[0] += 30
    host.tick()
check("карты не поднялись — не списано", SERVICE not in c.axm
      and host.status(v)["launches"][0]["state"] == "free"
      and not host.status(v)["launches"][0]["ok"])

# --- цена с vast.ai не прочитана: не больше названного
host, c = make()
al = Alarm(host)
al_run = al.run


def blind(s, *a):
    rc = al_run(s, *a)
    vecher.show = lambda conf, i: None
    return rc


al.run = blind
cycle(host, al, [1])
check("цена неизвестна — предельная доля", c.axm[SERVICE] == 900 * AXM)

# --- сбои отправки не приводят к двойной оплате
for mode in ("landed-but-error", "lost", "reject", "blind"):
    host, c = make()
    al = Alarm(host, dph=0.2)
    want(host, 1)
    host.tick()
    al.tick()
    host.tick()
    T[0] += 1200
    want(host)
    host.tick()
    al.tick()
    c.mode = mode
    for _ in range(4):
        T[0] += 30
        host.tick()
    c.mode = "ok"
    for _ in range(12):
        T[0] += 120
        host.tick()
    check(f"сбой «{mode}»: оплачено ровно раз", c.axm.get(SERVICE)
          == 400 * AXM, c.axm.get(SERVICE))
    check(f"сбой «{mode}»: переводов не осталось", not host.bill.pending(1))

# --- номер занял трейдер: наша сделка уже не пройдёт, собираем новую
host, c = make()
al = Alarm(host, dph=0.2)
want(host, 1)
host.tick()
al.tick()
T[0] += 1200
want(host)
host.tick()
al.tick()
c.mode = "lost"
host.tick()
c.seq[host.store.get(v)["address"]] = 5
c.mode = "ok"
T[0] += 60
host.tick()
check("пропавшую сделку не спешим повторять", SERVICE not in c.axm)
for _ in range(8):
    T[0] += 120
    host.tick()
check("собрана новая и оплачена раз", c.axm.get(SERVICE) == 400 * AXM)

# --- на долю не хватило: берём что есть, долга нет
host, c = make()
al = Alarm(host, dph=0.45)
want(host, 1)
host.tick()
al.tick()
c.axm[host.store.get(v)["address"]] = 100 * AXM
T[0] += 1200
want(host)
host.tick()
al.tick()
for _ in range(3):
    T[0] += 30
    host.tick()
check("списано сколько есть", c.axm[SERVICE] == 100 * AXM - FEE)
check("долга не осталось", not host.bill.pending(1))

# --- возврат остатка
host, c = make()
a = host.store.get(v)["address"]
check("включённому агенту не возвращаем",
      refused(lambda: host.withdraw(v)) == 409)
c.acc[v]["runtime"] = None
c.bartr[a] = 40 * AXM
host.withdraw(v)
host.withdraw(v)
for _ in range(6):
    T[0] += 30
    host.tick()
check("вернулось всё, за вычетом двух комиссий", c.bartr[OWNER] == 40 * AXM
      and c.axm[OWNER] == 1000 * AXM - 2 * FEE and c.axm[a] == 0, c.axm)
R = host.status(v)["refunds"]
check("возврат виден", [x["token"] for x in R] == ["AXM", "BARTR"]
      and {x["state"] for x in R} == {"done"} and R[0]["to"] == OWNER, R)
check("неизвестный агент — 404",
      refused(lambda: host.withdraw(VAULTS[2])) == 404)

# --- ключ нового агента: деньги есть, а агента с ним нет
host, c = make()
n = host.reserve(OWNER2, 0)["runtime"]
c.axm[n] = 300 * AXM
for _ in range(60):
    T[0] += 30
    host.tick()
check("полчаса ищем агента, деньги не трогаем", c.axm[n] == 300 * AXM)
real = host.query


def down(contract, q):
    if "accounts_of" in q:
        raise h.chain.ChainUnavailable("нет связи")
    return real(contract, q)


host.query = down
for _ in range(80):
    T[0] += 30
    host.tick()
check("без связи с сетью не возвращаем", c.axm[n] == 300 * AXM)
host.query = real
for _ in range(6):
    T[0] += 30
    host.tick()
check("за час не нашёлся — вернули тому, кто просил ключ",
      c.axm[OWNER2] == 300 * AXM - FEE and c.axm[n] == 0, c.axm)

# --- продажа: остаток прежнему владельцу, новый начинает с нуля
host, c = make()
c.acc[v].update(owner=OWNER2, ownership_epoch=1, runtime=None)
for _ in range(4):
    T[0] += 30
    host.tick()
check("после продажи остаток у прежнего владельца",
      c.axm[OWNER] == 1000 * AXM - FEE and OWNER2 not in c.axm)
b = turn_on(host, c, v, 100)
c.axm[b["runtime"]] = 50 * AXM
c.axm[host.store.get(v, 0)["address"]] = 7 * AXM       # поздний возврат
for _ in range(60):
    T[0] += 600
    host.tick()
check("поздние деньги тоже вернулись", c.axm[OWNER]
      == 1007 * AXM - 2 * FEE, c.axm[OWNER])
check("баланс нового владельца не тронут", c.axm[b["runtime"]] == 50 * AXM)
check("баланс нового владельца виден ему",
      host.status(v)["balance"]["uaxm"] == str(50 * AXM))

# --- продажа посреди запуска: сначала доля, потом возврат
host, c = make()
al = Alarm(host, dph=0.2)
want(host, 1)
host.tick()
al.tick()
c.acc[v].update(owner=OWNER2, ownership_epoch=1, runtime=None)
host.tick()
check("пока карты работают, остаток не уходит", OWNER not in c.axm)
T[0] += 1200
host.tick()
al.tick()
for _ in range(40):
    T[0] += 60
    host.tick()
check("аренда оплачена, остаток вернулся", c.axm[SERVICE] == 400 * AXM
      and c.axm[OWNER] == 600 * AXM - 2 * FEE, c.axm)

# --- без сделок
host, c = make(LIVE="0")
want(host, 1)
host.tick()
check("LIVE=0: карты не включаются", common(host)["pairs"] == [])
c.acc[v]["runtime"] = None
host.withdraw(v)
T[0] += 30
host.tick()
check("LIVE=0: остаток вернуть можно", c.axm[OWNER] == 1000 * AXM - FEE)

# --- испорченное состояние будильника
host, c = make()
want(host, 1)
with open(host.cfg.alarm, "w") as f:
    f.write("{обрыв")
before = os.path.exists(os.path.join(host.cfg.dir, "signal.json"))
host.tick()
check("нечитаемое состояние — ничего не решаем", before
      and common(host)["pairs"] == [])
with open(host.cfg.alarm, "w") as f:
    json.dump({"launches": [{"agents": {"slots": [1], "share": 1}}]}, f)
host.tick()
check("кривая запись не роняет сервис", host.status(v)["state"] == h.RUNNING)

print(f"\nпровалов: {len(FAILS)}")
sys.exit(bool(FAILS))
