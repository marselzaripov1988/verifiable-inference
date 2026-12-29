#!/usr/bin/env python3
"""Проверка сервиса на двух своих агентах без подписей в телефоне.

Агентами владеет отдельный проверочный кошелёк, его ключ лежит на сервере
рядом со скриптом. Владелец проекта делает один перевод на этот кошелёк,
остальное подписывает скрипт. В конце всё возвращается на `BACK`.

    python3 proverka.py key      завести кошелёк, показать адрес
    python3 proverka.py vse      дождаться денег, setup, дождаться запуска
                                 карт, finish. Через сутки finish в любом
                                 случае
    python3 proverka.py setup    создать и включить агентов, пополнить
    python3 proverka.py para     дать обоим агентам обе пары
    python3 proverka.py status   что сейчас в сети
    python3 proverka.py finish   выключить, вернуть деньги

Каждый шаг сначала смотрит в сеть, поэтому повторный запуск продолжает с
места остановки. Перевод монет подписывается один раз и записывается до
отправки: после обрыва уходит та же самая сделка, а не вторая.
`finish` успешен, только если в сети у агентов ничего не осталось.
Запускать от root. Настройки сервиса берутся из /etc/vi-agent-host.env.
"""

import fcntl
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
DEPOSIT, BALANCE, MAX_RENT = 10 * AXM, 500 * AXM, 500 * AXM
#: Запас на комиссии и на кошелёк node2.
SPARE = 25 * AXM
#: Меньше этого в кошельке считаем пустым: возврат стоил бы дороже.
DUST = AXM // 2
BARTR = "axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz"
DAY = 86400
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


def api(method, path, body=None, soft=()):
    """Ответ сервиса. 404 и коды из `soft` — None."""
    r = urllib.request.Request(
        API + path, None if body is None else json.dumps(body).encode(),
        {"Authorization": f"Bearer {env()['API_TOKEN']}"}, method=method)
    try:
        with urllib.request.build_opener(
                urllib.request.ProxyHandler({})).open(r, timeout=60) as x:
            return json.load(x)
    except urllib.error.HTTPError as e:
        if e.code == 404 or e.code in soft:
            return None
        raise SystemExit(f"сервис: {e.code} {e.read().decode()}")


def smart(contract, q):
    return chain.query_smart(REST, contract, q)


def axm(address):
    return chain.balance(REST, address, "uaxm")


def cw20(token, address):
    return int(smart(token, {"balance": {"address": address}})["balance"])


def transfer(w, name, to, amount, most=False):
    """Один перевод на имя, сколько бы раз скрипт ни запускали."""
    refused = 0
    until = time.time() + 600
    while True:
        st = state()
        p = st.get(name)
        if p is None:
            raw, txhash, seq, n = w.prepare_transfer(to, amount, most=most)
            if raw is None:
                return
            st[name] = {"raw": raw.hex(), "txhash": txhash, "seq": seq,
                        "to": to, "amount": n, "at": time.time()}
            state(st)
            try:
                w._broadcast(raw)
            except tx.TxFailed as e:
                # `code=` на первую отправку: сеть сделку не приняла, и её
                # не будет. Обычно LCD ещё показывал прежний номер счёта.
                if str(e).startswith("code=") and "already" not in str(e):
                    refused += 1
                    if refused == 5:
                        raise
                    del st[name]
                    state(st)
                else:
                    print(f"{name}: {e}")
            time.sleep(6)
            continue
        if p.get("done"):
            return
        # Сначала номер счёта, потом поиск: наоборот сделка могла бы пройти
        # между чтениями и показаться пропавшей.
        _, seq = w.account()
        r = w.find_tx(p["txhash"])
        if r is not None and not int(r.get("code") or 0):
            p["done"] = True
            state(st)
            print(f"{name}: {p['amount'] / AXM:g} AXM → {to}, {p['txhash']}")
            return
        age = time.time() - p["at"]
        if r is not None or (seq > p["seq"] and age > 180):
            # Отвергнута в блоке или её номер занят другой: не пройдёт.
            print(f"{name}: {p['txhash']} не прошла, собираю заново")
            refused += 1
            if refused == 5:
                raise SystemExit(f"{name}: перевод не проходит")
            del st[name]
            state(st)
            continue
        if seq <= p["seq"] and age > 30:
            try:
                w._broadcast(bytes.fromhex(p["raw"]))
            except tx.TxFailed as e:
                print(f"{name}: {e}")
        if time.time() > until:
            raise SystemExit(f"{name}: исход {p['txhash']} неизвестен, "
                             "повторите команду позже")
        time.sleep(6)


def vaults(w):
    got = smart(env()["FACTORY"], {"accounts_of": {"creator": w.address()}})
    return got["accounts"]


def setup(w):
    have = axm(w.address())
    print(f"на проверочном кошельке {have / AXM:g} AXM")
    st = state()
    if st.get("finishing"):
        raise SystemExit("проверка уже завершается: запустите finish")
    if not st.get("vaults") and not vaults(w) and have < NEED:
        raise SystemExit(f"нужно {NEED / AXM:g} AXM на {w.address()}")
    if not st.get("vaults"):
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
        st["vaults"] = vaults(w)[:2]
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
        if (api("GET", f"/v1/agents/{v}") or {}).get("runtime") != address:
            raise SystemExit(f"{v}: разрешение выдано не ключу сервиса")
        transfer(w, f"баланс агента {i}", address, BALANCE)
    if axm(NODE2) < 5 * AXM:
        transfer(w, "кошелёк видеокарты node2", NODE2, 10 * AXM)
    status(w)


def para(w):
    """Дать обоим агентам обе пары: в одном пуле цена может стоять, и
    тогда агент не просит карты, а второму одному аренду не оплатить."""
    pairs = dict(map(tuple, smart(PAIRS_FROM, {"trade_policy": {}})["pairs"]))
    for v in state()["vaults"]:
        have = {pool for pool, _ in smart(v, {"trade_policy": {}})["pairs"]}
        for pool in POOLS:
            if pool not in have:
                p = pairs[pool]
                w.send({"trade": {"set_pair": {
                    "pool": pool, "orders": p["orders"],
                    "token1": p["token1"], "token2": p["token2"]}}},
                    contract=v)
                print(f"{v}: добавлена пара {pool}")


def status(w):
    print(f"проверочный кошелёк {w.address()}: {axm(w.address()) / AXM:g} AXM")
    for v in vaults(w):
        print(json.dumps(api("GET", f"/v1/agents/{v}"), ensure_ascii=False))
        print(f"  в сейфе {axm(v) / AXM:g} AXM")


def orders_of(v, contract):
    """Открытые заявки сейфа, постранично."""
    out, after = [], None
    while True:
        q = {"limit": 30, **({} if after is None else {"start_after": after})}
        page = smart(contract, {"orders": q})
        out += [i for i, o in page if o["owner"] == v]
        if len(page) < 30:
            return out
        after = page[-1][0]


def empty_vault(w, v):
    """Снять заявки и забрать из сейфа всё. Возвращает список токенов."""
    tokens = set()
    for pool, p in smart(v, {"trade_policy": {}})["pairs"]:
        for oid in orders_of(v, p["orders"]):
            w.send({"trade": {"cancel_order": {"pool": pool, "id": oid}}},
                   contract=v)
        tokens |= {t["cw20"] for t in (p["token1"], p["token2"])
                   if "cw20" in t}
    for t in sorted(tokens):
        n = cw20(t, v)
        if n:
            w.send({"withdraw_cw20": {"token": t, "amount": str(n)}},
                   contract=v)
    n = axm(v)
    if n:
        w.send({"withdraw": {"amount": str(n)}}, contract=v)
    return tokens


def refund(v):
    """Вернуть баланс агента. True — в сети на нём уже ничего нет."""
    a = api("GET", f"/v1/agents/{v}")
    if a is None:                                # ключ ещё не выдавался
        return True
    if any(x["state"] == "pending" for x in a["refunds"] + a["launches"]):
        return False
    # Сервис обновляет остаток раз в полминуты, поэтому смотрим в сеть.
    if axm(a["runtime"]) < DUST:
        return True
    # 409 — ещё горят карты, 503 — сеть не ответила: повторим позже.
    api("POST", f"/v1/agents/{v}/withdraw", soft=(409, 503))
    return False


def finish(w):
    st = state()
    st["finishing"] = True
    state(st)
    mine = vaults(w)                             # из сети, а не из записи
    for v in mine:
        if smart(v, {"account": {}})["runtime"] is not None:
            w.send({"revoke_runtime": {}}, contract=v)
    until = time.time() + 3 * 3600
    while not all([refund(v) for v in mine]):
        if time.time() > until:
            raise SystemExit("возврат ещё идёт, повторите команду позже")
        time.sleep(20)
    tokens = {BARTR}
    for v in mine:
        tokens |= empty_vault(w, v)
    for t in sorted(tokens):
        n = cw20(t, w.address())
        if n:
            w.send({"transfer": {"recipient": BACK, "amount": str(n)}},
                   contract=t)
    # Незаконченный возврат доводится до конца, новый — под новым номером.
    for _ in range(5):
        n = state().get("returns", 0)
        if n:
            transfer(w, f"возврат {n}", BACK, 10 ** 15, most=True)
        time.sleep(10)                           # LCD мог отстать от блока
        if axm(w.address()) < DUST:
            break
        state({**state(), "returns": n + 1})
    left = {}
    for v in mine:
        a = api("GET", f"/v1/agents/{v}")
        left[v] = axm(v)
        if a:
            left[a["runtime"]] = axm(a["runtime"])
    left[w.address()] = axm(w.address())
    left = {k: n for k, n in left.items() if n >= DUST}
    if left:
        raise SystemExit(f"вернулось не всё, повторите finish: {left}")
    print("ГОТОВО: всё, что осталось, возвращено на " + BACK)


def launched(v):
    """Карты для агента включались, выключились, и доля посчитана."""
    return any(x["ok"] and x["ended_at"] and x["state"] != "pending"
               for x in api("GET", f"/v1/agents/{v}")["launches"])


def vse(w):
    """Всё от перевода до возврата. После обрыва продолжает с места."""
    st = state()
    if not st.get("finishing"):
        while not vaults(w) and axm(w.address()) < NEED:
            print(f"жду {NEED / AXM:g} AXM на {w.address()}", flush=True)
            time.sleep(60)
        if not st.get("began"):
            state({**state(), "began": time.time()})
        setup(w)
        print("агенты включены, жду запуска карт", flush=True)
        while time.time() < state()["began"] + DAY:
            try:
                if all(launched(v) for v in state()["vaults"]):
                    print("запуск прошёл и посчитан")
                    break
            except OSError as e:                 # сервис перезапускают
                print(f"сервис не ответил: {e}")
            time.sleep(60)
        else:
            print("за сутки запуска не было, возвращаю деньги")
    finish(w)


NEED = 2 * (DEPOSIT + BALANCE) + SPARE


def main():
    sys.stdout.reconfigure(line_buffering=True)
    w = wallet.Wallet("", sign.load_key(key_file()), rest=REST,
                      chain_id="axiome-3", gas_prices="1.5uaxm", wait=300)
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "key":
        print(w.address())
    elif cmd == "status":
        status(w)
    elif cmd == "para":                          # пока vse только ждёт
        para(w)
    elif cmd in ("setup", "finish", "vse"):
        lock = open(os.path.join(HOME, "lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("проверка уже идёт в другом окне")
        {"setup": setup, "finish": finish, "vse": vse}[cmd](w)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
