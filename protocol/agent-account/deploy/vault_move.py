#!/usr/bin/env python3
"""Переезд арбитража в новый сейф (дешёвый маршрут, PR 57). Шаги по одному.

Каждый шаг с --check только симулируется и ничего не отправляет. Без
--check — отправляет. Подписывает кошелёк агента (/opt/vi-agent/data/agent.key,
axm1j25h…82zk), кроме шага factory-code: его подписывает админ фабрики.

  python3 /root/vault-move/move.py store            [--check]
  (смену кода в фабрике делает админ на своём ПК:
   protocol/agent-factory/deploy/set_account_code.py)
  python3 /root/vault-move/move.py create           [--check] [--token-uri URL]
  python3 /root/vault-move/move.py create-direct    [--check]   # без фабрики и NFT
  python3 /root/vault-move/move.py configure        [--check]
  python3 /root/vault-move/move.py withdraw         [--check] [--amount 600] [--from old|new]
  python3 /root/vault-move/move.py deposit          [--check] [--amount 600] [--keep 30]
  python3 /root/vault-move/move.py status

Найденное (номер кода, адрес нового сейфа) пишется в /root/vault-move/state.json.
"""
import argparse
import base64
import gzip
import hashlib
import json
import math
import sys
import urllib.error
import urllib.request
from decimal import Decimal

sys.path.insert(0, "/root/trader-live/daemon")
import wallet  # noqa: E402
from wallet import _bytes, _str, _uint, _msg, coin, compact, execute_msg  # noqa: E402

REST = "http://127.0.0.1:1317"
CHAIN = "axiome-3"
OLD = "axm1umz4g0zaq4atx64ufp27c33fchn5dkja48sp4jymxusq3jmga0tspcy7tg"
AGENT = "axm1j25h7ee8xzh2xjfstlwe0v75eaqyg2znjj82zk"
FACTORY = "axm1z4n0utw0vg86v34gfadhfq5nt3gx789sc2jlhlwj0cjvd8vhp9wsr8ewyx"
FACTORY_ADMIN = "axm1e4r6zyrwj5xltetdm0eap5zxldh577lh564l67"
WASM = "/root/vault-move/vault-new.wasm"
WASM_SHA = "f6594aa9053f2bbd2cee4895f66977c4b7f79822d55228a8002eeb8e1c0a14f4"
STATE = "/root/vault-move/state.json"
GAS_ADJ = 1.3


def get(path):
    with urllib.request.urlopen(REST + path, timeout=30) as r:
        return json.load(r)


def smart(c, q):
    b = base64.b64encode(json.dumps(q).encode()).decode()
    return get(f"/cosmwasm/wasm/v1/contract/{c}/smart/{b}")["data"]


def bal(a):
    return int(get(f"/cosmos/bank/v1beta1/balances/{a}/by_denom?denom=uaxm")["balance"]["amount"])


def axm(u):
    return f"{u / 1e6:,.2f}".replace(",", " ")


def load_state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save_state(st):
    json.dump(st, open(STATE, "w"), indent=1)


def key_wallet(path, expect):
    key = bytes.fromhex(open(path).read().strip())
    w = wallet.Wallet(OLD, key, rest=REST, chain_id=CHAIN, gas_prices="1.5uaxm",
                      wait=600, gas_adjustment=GAS_ADJ)
    if w.address() != expect:
        sys.exit(f"ОТКАЗ: ключ даёт {w.address()}, а нужен {expect}")
    return w


# --- сообщения --------------------------------------------------------------
def m_execute(sender, contract, msg, funds=()):
    return ("/cosmwasm.wasm.v1.MsgExecuteContract", execute_msg(sender, contract, compact(msg), funds))


def m_store(sender, code):
    return ("/cosmwasm.wasm.v1.MsgStoreCode", _str(1, sender) + _bytes(2, code))


def m_instantiate(sender, code_id, label, msg):
    return ("/cosmwasm.wasm.v1.MsgInstantiateContract",
            _str(1, sender) + _uint(3, code_id) + _str(4, label) + _bytes(5, compact(msg)))


def m_send(sender, to, amount):
    return ("/cosmos.bank.v1beta1.MsgSend", _str(1, sender) + _str(2, to) + _msg(3, coin("uaxm", amount)))


def run(w, msgs, check, what):
    """Симуляция; без check — подпись, отправка и ожидание блока."""
    number, seq = w.account()

    def build(gas, sim):
        body = wallet.tx_body(msgs)
        fee = math.ceil(Decimal(gas) * w.price) if gas else 0
        info = wallet.auth_info(w.pub, seq, gas, [("uaxm", fee)] if fee else [])
        if sim:
            return wallet.tx_raw(body, info, b"")
        d = hashlib.sha256(wallet.sign_doc(body, info, CHAIN, number)).digest()
        return wallet.tx_raw(body, info, wallet.sign.sign_digest(w.key, d))

    code, d = w.http("POST", "/cosmos/tx/v1beta1/simulate",
                     {"tx_bytes": base64.b64encode(build(0, True)).decode()})
    if code != 200:
        sys.exit(f"ОТКАЗ симуляции ({what}): {str(d.get('message') or d)[:500]}")
    used = int(d["gas_info"]["gas_used"])
    # Запас и сверху: перевод на адрес контракта в блоке съедает больше симуляции.
    gas = max(int(used * GAS_ADJ), used + 40000, 100000)
    print(f"{what}: газ {used} → предел {gas}, плата ≈ {axm(gas * 1.5)} AXM")
    if check:
        print("ПРОВЕРКА: принято симуляцией, НЕ отправлено")
        return None
    h = w._broadcast(build(gas, False))
    r = w.wait_tx(h)
    print(f"ОТПРАВЛЕНО: {h}, блок {r['height']}")
    return r["tx"]


def event(tx, typ, key):
    for e in tx.get("events", []):
        if e["type"] == typ:
            for a in e["attributes"]:
                if a["key"] == key:
                    yield a["value"]


# --- шаги -------------------------------------------------------------------
def step_store(a):
    raw = open(WASM, "rb").read()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != WASM_SHA:
        sys.exit(f"ОТКАЗ: у {WASM} sha256 {sha}, ожидался {WASM_SHA}")
    w = key_wallet("/opt/vi-agent/data/agent.key", AGENT)
    print(f"код сейфа: {len(raw)} байт, sha256 {sha[:16]}…; кошелёк агента {axm(bal(AGENT))} AXM")
    tx = run(w, [m_store(AGENT, gzip.compress(raw, 9))], a.check, "загрузка кода")
    if tx:
        cid = int(next(event(tx, "store_code", "code_id")))
        st = load_state(); st["code_id"] = cid; save_state(st)
        print(f"НОМЕР КОДА: {cid}")


def need(st, k, hint):
    if k not in st:
        sys.exit(f"ОТКАЗ: сначала шаг {hint} (в {STATE} нет {k})")
    return st[k]


def step_factory_code(a):
    st = load_state()
    cid = st.get("code_id")
    if cid is None and not a.check:
        need(st, "code_id", "store")
    cfg = smart(FACTORY, {"config": {}})
    msg = m_execute(FACTORY_ADMIN, FACTORY, {"update_config": {"account_code_id": cid or 423}})
    print(f"фабрика: код аккаунта сейчас {cfg['account_code_id']}, станет {cid or '(после store)'}")
    if a.admin_key:
        run(key_wallet(a.admin_key, FACTORY_ADMIN), [msg], a.check, "смена кода в фабрике")
        return
    # Проверка без ключа: ключ админа цепочке известен, симуляция без подписи.
    acc = get(f"/cosmos/auth/v1beta1/accounts/{FACTORY_ADMIN}")["account"]
    seq = int(acc.get("sequence", 0))
    body = wallet.tx_body([msg])
    info = wallet.auth_info(b"", seq, 0, [], with_key=False)
    req = urllib.request.Request(REST + "/cosmos/tx/v1beta1/simulate", method="POST",
                                 headers={"Content-Type": "application/json"},
                                 data=json.dumps({"tx_bytes": base64.b64encode(
                                     wallet.tx_raw(body, info, b"")).decode()}).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            used = int(json.load(r)["gas_info"]["gas_used"])
    except urllib.error.HTTPError as e:
        sys.exit(f"ОТКАЗ симуляции: {e.read()[:400]}")
    print(f"смена кода в фабрике: газ {used}, плата ≈ {axm(used * GAS_ADJ * 1.5)} AXM")
    print("ПРОВЕРКА: принято симуляцией (без ключа), НЕ отправлено")


def step_create(a):
    st = load_state()
    cfg = smart(FACTORY, {"config": {}})
    if "code_id" in st and cfg["account_code_id"] != st["code_id"] and not a.check:
        sys.exit(f"ОТКАЗ: фабрика ещё на коде {cfg['account_code_id']}, а новый — {st['code_id']}: "
                 "сначала шаг factory-code")
    w = key_wallet("/opt/vi-agent/data/agent.key", AGENT)
    msg = {"create_account": {"daily_limit": "1000000", "registry": None,
                              "label": "vi-agent-arb-2", "token_uri": a.token_uri}}
    print(f"фабрика на коде {cfg['account_code_id']}; сейф получит NFT в коллекции {cfg['collection']}")
    tx = run(w, [m_execute(AGENT, FACTORY, msg)], a.check, "создание сейфа через фабрику")
    if tx:
        new = list(event(tx, "instantiate", "_contract_address"))
        if len(new) < 1:
            sys.exit("не нашёл адрес нового сейфа в событиях: смотрите транзакцию")
        acc = [x for x in new if x != cfg["collection"]][0]
        st["new_vault"] = acc; save_state(st)
        print(f"НОВЫЙ СЕЙФ: {acc}")


def step_create_direct(a):
    st = load_state()
    cid = need(st, "code_id", "store")
    w = key_wallet("/opt/vi-agent/data/agent.key", AGENT)
    registry = smart(OLD, {"account": {}})["registry"]
    msg = {"registry": registry, "daily_limit": "1000000", "owner": AGENT, "collection": None}
    tx = run(w, [m_instantiate(AGENT, cid, "vi-agent-arb-2", msg)], a.check, "создание сейфа напрямую")
    if tx:
        acc = next(event(tx, "instantiate", "_contract_address"))
        st["new_vault"] = acc; save_state(st)
        print(f"НОВЫЙ СЕЙФ: {acc}")


def policy_msgs(new):
    pol = smart(OLD, {"trade_policy": {}})
    out = []
    for pool, p in pol["pairs"]:
        t = lambda x: {"native": x["native"]} if "native" in x else {"cw20": x["cw20"]}
        out.append({"trade": {"set_pair": {"pool": pool, "orders": p["orders"],
                                           "token1": t(p["token1"]), "token2": t(p["token2"])}}})
    for key, lim in pol["limits"]:
        kind, ident = key.split(":", 1)
        out.append({"trade": {"set_limit": {"asset": {kind: ident}, "per_trade": lim["per_trade"],
                                            "daily": lim["daily"]}}})
    out.append({"trade": {"set_route_codes": {"codes": pol["route_codes"]}}})
    return pol, out


def step_configure(a):
    st = load_state()
    new = need(st, "new_vault", "create")
    owner = smart(new, {"owner_of": {"token_id": "1"}})["owner"]
    if owner != AGENT:
        sys.exit(f"ОТКАЗ: владелец нового сейфа {owner}, а не кошелёк агента")
    w = key_wallet("/opt/vi-agent/data/agent.key", AGENT)
    pol, msgs = policy_msgs(new)
    print(f"переношу в {new}: пар {len(pol['pairs'])}, пределов {len(pol['limits'])}, коды маршрута {pol['route_codes']}")
    run(w, [m_execute(AGENT, new, m) for m in msgs], a.check, "настройка нового сейфа")
    if not a.check:
        got = smart(new, {"trade_policy": {}})
        same = (len(got["pairs"]) == len(pol["pairs"]) and len(got["limits"]) == len(pol["limits"])
                and got["route_codes"] == pol["route_codes"])
        print("СВЕРКА:", "совпало" if same else f"НЕ СОВПАЛО: {got}")


def step_withdraw(a):
    w = key_wallet("/opt/vi-agent/data/agent.key", AGENT)
    src = OLD
    if a.source == "new":
        src = need(load_state(), "new_vault", "create")
    b = bal(src)
    amount = b if a.amount is None else int(Decimal(a.amount) * 1_000_000)
    if amount <= 0 or amount > b:
        sys.exit(f"ОТКАЗ: в сейфе {axm(b)} AXM, вывести {axm(amount)} нельзя")
    for key, _ in smart(src, {"trade_policy": {}})["limits"]:
        if key.startswith("cw20:"):
            t = key[5:]
            n = int(smart(t, {"balance": {"address": src}})["balance"])
            if n:
                print(f"ВНИМАНИЕ: в сейфе токен {t}: {n} ед. — выводится отдельно (withdraw_cw20)")
    name = "старый" if src == OLD else "новый"
    print(f"{name} сейф {src}: {axm(b)} AXM; вывести {axm(amount)} → кошелёк агента ({axm(bal(AGENT))} AXM)")
    run(w, [m_execute(AGENT, src, {"withdraw": {"amount": str(amount)}})], a.check, f"вывод {axm(amount)} AXM")
    if not a.check:
        print(f"теперь: {name} сейф {axm(bal(src))}, кошелёк агента {axm(bal(AGENT))} AXM")


def step_deposit(a):
    st = load_state()
    new = need(st, "new_vault", "create")
    w = key_wallet("/opt/vi-agent/data/agent.key", AGENT)
    keep = int(Decimal(a.keep) * 1_000_000)
    amount = bal(AGENT) - keep
    if a.amount is not None:
        amount = min(amount, int(Decimal(a.amount) * 1_000_000))
    if amount <= 0:
        sys.exit(f"ОТКАЗ: в кошельке {axm(bal(AGENT))} AXM, оставить {a.keep} — переводить нечего")
    print(f"кошелёк агента → новый сейф {new}: {axm(amount)} AXM (останется {a.keep} AXM на газ)")
    run(w, [m_send(AGENT, new, amount)], a.check, "перевод в новый сейф")
    if not a.check:
        print(f"теперь: новый сейф {axm(bal(new))}, кошелёк агента {axm(bal(AGENT))} AXM")


def step_status(a):
    st = load_state()
    print("состояние:", st)
    print(f"старый сейф {axm(bal(OLD))} AXM, кошелёк агента {axm(bal(AGENT))} AXM")
    if "new_vault" in st:
        print(f"новый сейф {st['new_vault']}: {axm(bal(st['new_vault']))} AXM")
    print("код аккаунта в фабрике:", smart(FACTORY, {"config": {}})["account_code_id"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=["store", "factory-code", "create", "create-direct",
                                     "configure", "withdraw", "deposit", "status"])
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--admin-key")
    ap.add_argument("--token-uri")
    ap.add_argument("--keep", default="30")
    ap.add_argument("--amount", help="сколько AXM (по умолчанию — всё)")
    ap.add_argument("--from", dest="source", choices=["old", "new"], default="old",
                    help="withdraw: из какого сейфа (по умолчанию старый)")
    a = ap.parse_args()
    if a.step == "factory-code" and not a.admin_key and not a.check:
        sys.exit("нужен --admin-key ФАЙЛ (приватный ключ админа фабрики, hex)")
    {"store": step_store, "factory-code": step_factory_code, "create": step_create,
     "create-direct": step_create_direct, "configure": step_configure,
     "withdraw": step_withdraw, "deposit": step_deposit, "status": step_status}[a.step](a)


if __name__ == "__main__":
    main()
