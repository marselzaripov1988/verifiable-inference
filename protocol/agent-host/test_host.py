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
OWNER = "axm1" + "y" * 38
REG, FACT, TOKEN = "axm1registry", "axm1factory", "axm1token"
PAIR = ["axm1pool", {"orders": "axm1orders", "token1": {"native": "uaxm"},
                     "token2": {"cw20": TOKEN}}]
LIMIT = ["native:uaxm", {"per_trade": "5000000", "daily": "3000000",
                         "day": 0, "spent": "0"}]


class Chain:
    def __init__(self):
        self.down = False
        self.maker, self.looked = {}, 0
        self.acc = {v: {"registry": REG, "ownership_epoch": 0,
                        "owner": OWNER, "runtime": None} for v in (V1, V2)}
        self.policy = {"pairs": [PAIR], "limits": [LIMIT]}

    def __call__(self, contract, q):
        if self.down:
            raise h.chain.ChainUnavailable("нет связи")
        if "accounts_of" in q:                   # страницами по одному
            m, self.looked = q["accounts_of"], self.looked + 1
            got = sorted(v for v in self.acc if v > m.get("start_after", "")
                         and self.maker.get(v, OWNER) == m["creator"])
            return {"accounts": got[:m["limit"]]}
        if "creator_of" in q:
            a = q["creator_of"]["account"]
            return "axm1creator" if a in self.acc else None
        if "account" in q:
            return json.loads(json.dumps(self.acc[contract]))
        if "trade_policy" in q:
            return self.policy
        if "token1_for_token2_price" in q:       # 2000 AXM за доллар
            return {"token2_amount": str(int(
                q["token1_for_token2_price"]["token1_amount"]) // 2000)}
        if "balance" in q:
            return {"balance": "0"}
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
                    "PUBLIC_URI": "https://host.example/", "DIR": d,
                    "ALARM_STATE": os.path.join(d, "budilnik.json"), **env})
    c = Chain()
    procs = h.Processes(cfg, popen=Proc, now=lambda: T[0])
    return h.Host(cfg, h.Store(os.path.join(d, "host.sqlite")), procs,
                  query=c, now=lambda: T[0], balance=lambda a: 0), c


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

# --- одна подпись: ключ выдан раньше, чем создан агент
host, c = make()
c.acc = {}
n = host.reserve(OWNER, 700)
check("ключ для нового агента без сейфа", n["setup_runtime"]["address"]
      == n["runtime"] and n["setup_runtime"]["expires_at"] > T[0])
check("повторная просьба даёт тот же ключ",
      host.reserve(OWNER, 700)["setup_runtime"] == n["setup_runtime"])
check("другому владельцу другой ключ",
      host.reserve("axm1" + "x" * 38)["runtime"] != n["runtime"])
check("контракту и мусору ключа нет", refused(lambda: host.reserve(V1))
      == refused(lambda: host.reserve(None)) == 400)
host.tick()
check("пока агента нет, процессов нет", not ALL)


def born(v, owner, address):
    c.acc[v] = {"registry": REG, "ownership_epoch": 0, "owner": owner,
                "runtime": {"address": address, "expires_at":
                            n["setup_runtime"]["expires_at"]}}
    c.maker[v] = owner


born(V2, "axm1" + "z" * 38, n["runtime"])       # чужой указал наш адрес
check("чужой агент ключ не получает",
      refused(lambda: host.status(V2)) == 404)
born(V1, OWNER, n["runtime"])
T[0] += 60
host.tick()                                      # нашёл сам, без «Кубика»
host.tick()
check("созданный агент найден и работает", len(alive()) == 2
      and host.status(V1)["state"] == h.RUNNING
      and host.status(V1)["runtime"] == n["runtime"])
check("подписанный предел перешёл к агенту",
      host.status(V1)["rent"]["max_uaxm"] == "700")
second = host.reserve(OWNER)
check("для следующего агента новый ключ", second["runtime"] != n["runtime"])
born(V3, OWNER, second["runtime"])
check("агент виден сразу после создания",
      host.status(V3)["runtime"] == second["runtime"])
seen = c.looked
for _ in range(100):
    T[0] += 60
    host.tick()
check("брошенный ключ ищут всё реже", 0 < c.looked - seen < 60,
      c.looked - seen)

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

c.acc[V3] = dict(c.acc[V1], owner="axm1" + "q" * 58)
check("агент на рынке не включается", refused(lambda: host.issue(V3)) == 409)

print(f"\nпровалов: {len(FAILS)}")
sys.exit(bool(FAILS))
