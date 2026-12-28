#!/usr/bin/env python3
"""Проверка диспетчера без сети: `python3 test_host.py`."""

import json
import os
import stat
import sys
import tempfile
import threading
import http.server
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import host as h  # noqa: E402

FAILS = []


def check(name, ok, info=""):
    print(("ok   " if ok else "FAIL ") + name + (f" — {info}" if info and
                                                  not ok else ""))
    if not ok:
        FAILS.append(name)


V1, V2, V3 = ("axm1" + c * 58 for c in "qpz")
REG, FACT, TOKEN = "axm1registry", "axm1factory", "axm1token"
PAIR = ["axm1pool", {"orders": "axm1orders", "token1": {"native": "uaxm"},
                     "token2": {"cw20": TOKEN}}]
LIMIT = ["native:uaxm", {"per_trade": "5000000", "daily": "3000000",
                         "day": 0, "spent": "0"}]


class Chain:
    def __init__(self):
        self.down = False
        self.acc = {v: {"registry": REG, "ownership_epoch": 0,
                        "runtime": None} for v in (V1, V2)}
        self.policy = {"pairs": [PAIR], "limits": [LIMIT]}

    def __call__(self, contract, q):
        if self.down:
            raise h.chain.ChainUnavailable("нет связи")
        if "creator_of" in q:
            a = q["creator_of"]["account"]
            return "axm1creator" if a in self.acc else None
        if "account" in q:
            return json.loads(json.dumps(self.acc[contract]))
        if "trade_policy" in q:
            return self.policy
        if "token_info" in q:
            return {"symbol": "AU SD\n{x}"}
        raise AssertionError(q)


class Proc:
    def __init__(self, args, **kw):
        self.args, self.kw, self.returncode = args, kw, None
        ALL.append(self)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, *_):
        return self.returncode


ALL = []
T = [1_000_000.0]


def make(**env):
    ALL.clear()
    d = tempfile.mkdtemp()
    cfg = h.Config({"REGISTRY": REG, "FACTORY": FACT, "API_TOKEN": "secret",
                    "PUBLIC_URI": "https://host.example/", "DIR": d, **env})
    c = Chain()
    procs = h.Processes(cfg, popen=Proc, now=lambda: T[0])
    return h.Host(cfg, h.Store(os.path.join(d, "host.sqlite")), procs,
                  query=c, now=lambda: T[0]), c


def grant(c, v, address, days=30):
    c.acc[v]["runtime"] = {"address": address,
                           "expires_at": int(T[0]) + days * 86400}


def alive():
    return [p for p in ALL if p.returncode is None]


def refused(fn):
    try:
        fn()
    except h.Refused as e:
        return e.code


# --- выдача ключа
host, c = make()
a = host.issue(V1)
check("ключ выдан, агент ждёт разрешения", a["state"] == h.WAITING)
check("повторная просьба даёт тот же адрес",
      host.issue(V1)["runtime"] == a["runtime"])
check("у другого сейфа другой адрес",
      host.issue(V2)["runtime"] != a["runtime"])
key = os.path.join(host.cfg.dir, "agents", "1", "runtime.key")
check("файл ключа даёт выданный адрес", h.sign.address(
    h.sign.pubkey(h.sign.load_key(key))) == a["runtime"])
check("права ключа 600", stat.S_IMODE(os.stat(key).st_mode) == 0o600)
check("ключа нет в ответе", open(key).read().strip() not in json.dumps(a))
check("чужой контракт отклонён", refused(lambda: host.issue(V3)) == 404)
check("не адрес отклонён", refused(lambda: host.issue("../x")) == 400)
c.acc[V2]["registry"] = "axm1other"
check("другой реестр отклонён", refused(lambda: host.issue(V2)) == 409)

# --- запуск только по разрешению в цепочке
host.tick()
check("без разрешения процессов нет", not ALL)
grant(c, V1, "axm1someoneelse")
host.tick()
check("разрешение чужому ключу не запускает", not ALL)
grant(c, V1, a["runtime"])
host.tick()
check("разрешение запускает прокси и трейдера", len(alive()) == 2)
check("состояние «работает»", host.status(V1)["state"] == h.RUNNING
      and host.status(V1)["healthy"])
host.tick()
check("второй круг не плодит процессы", len(ALL) == 2)
conf = json.load(open(os.path.join(host.cfg.dir, "agents/1/trader.json")))
check("по умолчанию без сделок", conf["dry_run"] is True)
penv = ALL[0].kw["env"]
check("прокси без сделок не тратит", penv["MAX_SPEND_DAY_BARTR"] == "0"
      and penv["MAX_SPEND_DAY"] == "0" and penv["AUTO_BUY"] == "0")
check("токен диспетчера агентам не виден", "secret" not in
      [v for p in ALL for v in p.kw["env"].values()])
check("размер сделки не больше суточного предела",
      conf["pairs"][0]["max_trade"] == "3000000")
check("символ токена очищен", conf["pairs"][0]["name"] == "AXM/AUSDx")
check("адрес раздачи свой у агента",
      penv["PROMPT_URI"] == "https://host.example/a1")

# --- сбой связи, отзыв, срок, смена владельца
c.down = True
host.tick()
check("сбой связи не останавливает", len(alive()) == 2)
T[0] += 31 * 86400
host.tick()
check("срок действует и без связи", not alive()
      and host.status(V1)["state"] == h.EXPIRED)
c.down = False
grant(c, V1, a["runtime"])
host.tick()
check("продление запускает снова", len(alive()) == 2)
c.acc[V1]["runtime"] = None
host.tick()
check("отзыв останавливает", not alive()
      and host.status(V1)["state"] == h.WAITING)
grant(c, V1, a["runtime"])
host.tick()
c.acc[V1].update(ownership_epoch=1, runtime=None)
host.tick()
check("продажа останавливает", not alive())
b = host.issue(V1)
check("новому владельцу новый ключ", b["runtime"] != a["runtime"])
check("прежний ключ не стёрт", os.path.exists(key))
grant(c, V1, a["runtime"])
host.tick()
check("ключ прежнего владельца не запускает", not alive())
c.acc[V1].update(ownership_epoch=2, runtime=None)
grant(c, V1, b["runtime"])
host.tick()
check("ключ прошлого владения не запускает", not alive())

# --- выдача нового ключа, пока старый ещё работает
host, c = make()
a = host.issue(V1)
grant(c, V1, a["runtime"])
host.tick()
c.acc[V1].update(ownership_epoch=1, runtime=None)
host.issue(V1)
host.tick()
check("старые процессы остановлены и после нового ключа", not alive())

# --- настройки и падения
host, c = make()
a = host.issue(V1)
grant(c, V1, a["runtime"])
c.policy = {"pairs": [], "limits": [LIMIT]}
host.tick()
check("без пар агент ждёт настройки", not ALL
      and host.status(V1)["state"] == h.NEEDS_SETUP)
c.policy = {"pairs": [PAIR], "limits": []}
host.tick()
check("без предела агент ждёт настройки", not ALL
      and "предел" in host.status(V1)["note"])
c.policy = {"pairs": [PAIR], "limits": [LIMIT]}
host.tick()
ALL[1].returncode = 1
host.tick()
check("упавший не поднимается мгновенно", len(ALL) == 2
      and not host.status(V1)["healthy"])
T[0] += 11
host.tick()
check("упавший поднимается после паузы", len(ALL) == 3
      and host.status(V1)["healthy"])
c.policy = {"pairs": [PAIR], "limits": [["native:uaxm", dict(
    LIMIT[1], daily="9000000")]]}
host.tick()
check("новые пределы перезапускают агента", len(ALL) == 5
      and len(alive()) == 2)
c.policy["limits"][0][1].update(spent="777", day=5)
host.tick()
check("расход за день не перезапускает", len(ALL) == 5)

# --- общий сигнал
sig = os.path.join(host.cfg.dir, "agents/1/signal.json")
json.dump({"t": int(T[0]), "pairs": ["AXM/X"], "why": {"AXM/X": "цена"}},
          open(sig, "w"))
check("сигнал агента попадает в общий", host.merge_signals() == [1])
got = json.load(open(os.path.join(host.cfg.dir, "signal.json")))
check("формат будильника", got["pairs"] == ["a1:AXM/X"]
      and got["t"] == int(T[0]) and got["why"] == {"a1:AXM/X": "цена"})
T[0] += 1000
check("старый сигнал не считается", host.merge_signals() == [])

# --- места
host, c = make(MAX_AGENTS="1")
a, b = host.issue(V1), host.issue(V2)
grant(c, V1, a["runtime"])
grant(c, V2, b["runtime"])
host.tick()
check("сверх числа мест не запускается", len(alive()) == 2
      and "мест" in host.status(V2)["note"])
host.tick()
check("работающий не вытесняется", host.status(V1)["state"] == h.RUNNING)

# --- API
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h.make_handler(host))
threading.Thread(target=srv.serve_forever, daemon=True).start()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path, body=None, token="secret"):
    r = urllib.request.Request(
        f"http://127.0.0.1:{srv.server_port}{path}",
        None if body is None else body.encode(),
        {"Authorization": f"Bearer {token}"})
    try:
        with opener.open(r, timeout=5) as x:
            return x.status, json.load(x)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


check("API без токена закрыт", call(f"/v1/agents/{V1}", token="x")[0] == 401)
check("API отдаёт состояние",
      call(f"/v1/agents/{V1}")[1]["state"] == h.RUNNING)
check("API выдаёт ключ", call("/v1/agents", json.dumps({"vault": V1}))[1][
    "runtime"] == a["runtime"])
check("API: плохое тело — 400", call("/v1/agents", "[1]")[0] == 400)
check("API: неизвестный агент — 404", call(f"/v1/agents/{V3}")[0] == 404)
srv.shutdown()

print(f"\nпровалов: {len(FAILS)}")
sys.exit(bool(FAILS))
