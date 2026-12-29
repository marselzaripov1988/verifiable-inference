#!/usr/bin/env python3
"""Проверка сервиса на двух своих агентах без подписей в телефоне.

Агентами владеет отдельный проверочный кошелёк, его ключ лежит на сервере
рядом со скриптом. Владелец проекта делает один перевод на этот кошелёк,
остальное подписывает скрипт. В конце всё возвращается на `BACK`.

    python3 proverka.py key      завести кошелёк, показать адрес
    python3 proverka.py setup    создать и включить агентов, пополнить
    python3 proverka.py status   что сейчас в сети
    python3 proverka.py finish   выключить, вернуть деньги

Каждый шаг сначала смотрит в сеть, поэтому повторный запуск продолжает с
места остановки. Переводы монет записываются до отправки: если исход
неизвестен, повтор ждёт ту же сделку, а не шлёт вторую.
Запускать от root. Настройки сервиса берутся из /etc/vi-agent-host.env.
"""

import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "daemon"))
import chain   # noqa: E402
import sign    # noqa: E402
import tx      # noqa: E402
import wallet  # noqa: E402

HOME = os.environ.get("PROVERKA_DIR", "/root/agent-host-proverka")
ENV = "/etc/vi-agent-host.env"
API = "http://127.0.0.1:8070"
REST = "https://axm-lcd.trickle.pro"
#: Телефон М: сюда возвращается всё, что останется.
BACK = "axm1a7j79u2393p0hc7pds95rwz2tj9argxf5z8ul2"
NODE2 = "axm12qql8th0yfucdkjchs90kvzhu4kejka8uw54eh"
#: Сейф нашего трейдера: оттуда берутся контракты пар.
PAIRS_FROM = "axm1umz4g0zaq4atx64ufp27c33fchn5dkja48sp4jymxusq3jmga0tspcy7tg"
POOLS = ["axm1gy4hevyszv5mggqzg44k2er8yed6dvm3k8kz8sd4u4npcl2segxstw5ge6",
         "axm1l6j9z82fvpn0mzkztmjz0zu78kj9nuh68vdd6czs8tq00ngltnxqenlqfg"]
AXM = 1_000_000
DEPOSIT, BALANCE, MAX_RENT = 10 * AXM, 480 * AXM, 500 * AXM
LIMIT = {"per_trade": str(5 * AXM), "daily": str(20 * AXM)}


def env():
    with open(ENV) as f:
        return dict(x.strip().split("=", 1) for x in f if "=" in x)


def state(new=None):
    path = os.path.join(HOME, "state.json")
    if new is not None:
        with open(path + ".tmp", "w") as f:
            json.dump(new, f, indent=1)
        os.replace(path + ".tmp", path)
        return new
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def key_file():
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    path = os.path.join(HOME, "owner.key")
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_bytes(32).hex() + "\n")
    return path


def api(method, path, body=None):
    r = urllib.request.Request(
        API + path, None if body is None else json.dumps(body).encode(),
        {"Authorization": f"Bearer {env()['API_TOKEN']}"}, method=method)
    try:
        with urllib.request.build_opener(
                urllib.request.ProxyHandler({})).open(r, timeout=60) as x:
            return json.load(x)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"сервис: {e.code} {e.read().decode()}")


def smart(contract, q):
    return chain.query_smart(REST, contract, q)


def axm(address):
    return chain.balance(REST, address, "uaxm")


def transfer(w, name, to, amount, most=False):
    """Один перевод на имя. Хеш записан до отправки."""
    st = state()
    p = st.get(name)
    if p is None:
        for attempt in range(5):
            raw, txhash, seq, n = w.prepare_transfer(
                to, amount, most=most)
            p = st[name] = {"txhash": txhash, "seq": seq, "to": to,
                            "amount": n}
            state(st)
            try:
                w._broadcast(raw)
                break
            except tx.TxFailed as e:
                # `code=` — сеть сделку не приняла, её точно не будет.
                # Обычная причина: LCD ещё показывает прежний номер счёта.
                if not str(e).startswith("code=") or "already" in str(e):
                    print(f"{name}: {e}")
                    break
                del st[name]
                state(st)
                if attempt == 4:
                    raise
                time.sleep(6)
    if p.get("done"):
        return
    for _ in range(100):
        r = w.find_tx(p["txhash"])
        if r is not None:
            if int(r.get("code") or 0):
                raise SystemExit(f"{name}: перевод отвергнут: {r['raw_log']}")
            p["done"] = True
            state(st)
            print(f"{name}: {p['amount'] / AXM:g} AXM → {to}, {p['txhash']}")
            return
        time.sleep(3)
    raise SystemExit(f"{name}: исход перевода {p['txhash']} неизвестен, "
                     "повторите команду позже")


def vaults(w):
    got = smart(env()["FACTORY"], {"accounts_of": {"creator": w.address()}})
    return got["accounts"]


def setup(w):
    have = axm(w.address())
    print(f"на проверочном кошельке {have / AXM:g} AXM")
    st = state()
    need = 2 * (DEPOSIT + BALANCE) + 20 * AXM
    if not vaults(w) and have < need:
        raise SystemExit(f"нужно {need / AXM:g} AXM на {w.address()}")
    if st.get("vaults") is None:
        while len(vaults(w)) < 2:
            n = len(vaults(w))
            w.send({"create_account": {"daily_limit": str(AXM)}},
                   funds=f"{DEPOSIT}uaxm", contract=env()["FACTORY"])
            for _ in range(20):                  # LCD мог отстать от блока
                if len(vaults(w)) > n:
                    break
                time.sleep(3)
            else:
                raise SystemExit("агент создан, но в сети его ещё не видно: "
                                 "повторите команду")
        st["vaults"] = vaults(w)
        state(st)
    pairs = dict(map(tuple, smart(PAIRS_FROM, {"trade_policy": {}})["pairs"]))
    for i, (v, pool) in enumerate(zip(st["vaults"], POOLS), 1):
        policy = smart(v, {"trade_policy": {}})
        if not policy["pairs"]:
            p = pairs[pool]
            w.send({"trade": {"set_pair": {
                "pool": pool, "orders": p["orders"], "token1": p["token1"],
                "token2": p["token2"]}}}, contract=v)
        if not policy["limits"]:
            w.send({"trade": {"set_limit": {
                "asset": {"native": "uaxm"}, **LIMIT}}}, contract=v)
        rt = smart(v, {"account": {}})["runtime"]
        if rt is None:
            a = api("POST", "/v1/agents", {"vault": v,
                                           "max_rent_uaxm": str(MAX_RENT)})
            w.send(a["start_msg"], contract=v)
            address = a["runtime"]
        else:
            address = rt["address"]
        if api("GET", f"/v1/agents/{v}")["runtime"] != address:
            raise SystemExit(f"{v}: разрешение выдано не ключу сервиса")
        transfer(w, f"баланс агента {i}", address, BALANCE)
    if axm(NODE2) < 5 * AXM:
        transfer(w, "кошелёк видеокарты node2", NODE2, 10 * AXM)
    status(w)


def status(w):
    print(f"проверочный кошелёк {w.address()}: {axm(w.address()) / AXM:g} AXM")
    for v in state().get("vaults") or []:
        a = api("GET", f"/v1/agents/{v}")
        print(json.dumps(a, ensure_ascii=False))
        print(f"  в сейфе {axm(v) / AXM:g} AXM")


def finish(w):
    st = state()
    for v in st["vaults"]:
        if smart(v, {"account": {}})["runtime"] is not None:
            w.send({"revoke_runtime": {}}, contract=v)
        a = api("GET", f"/v1/agents/{v}")
        if int(a["balance"]["uaxm"]) or int(a["balance"]["ubartr"]):
            api("POST", f"/v1/agents/{v}/withdraw")
        n = axm(v)
        if n:
            w.send({"withdraw": {"amount": str(n)}}, contract=v)
    for _ in range(60):
        left = [api("GET", f"/v1/agents/{v}") for v in st["vaults"]]
        if not any(x["state"] == "pending" for a in left
                   for x in a["refunds"] + a["launches"]):
            break
        time.sleep(10)
    else:
        raise SystemExit("возврат ещё идёт, повторите команду позже")
    token = smart(chain_bartr(), {"balance": {"address": w.address()}})
    if int(token["balance"]):
        w.send({"transfer": {"recipient": BACK, "amount": token["balance"]}},
               contract=chain_bartr())
    transfer(w, "возврат", BACK, 10 ** 15, most=True)
    status(w)


def chain_bartr():
    return "axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz"


def main():
    w = wallet.Wallet("", sign.load_key(key_file()), rest=REST,
                      chain_id="axiome-3", gas_prices="1.5uaxm", wait=300)
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "key":
        print(w.address())
    elif cmd in ("setup", "status", "finish"):
        {"setup": setup, "status": status, "finish": finish}[cmd](w)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
