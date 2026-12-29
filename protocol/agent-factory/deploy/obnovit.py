#!/usr/bin/env python3
"""Обновить контракты в основной сети: новый агент одной подписью.

    python obnovit.py --key-file .../admin-attestor.key --check
    python obnovit.py --key-file .../admin-attestor.key

Три сделки ключом администратора фабрики: загрузка нового кода сейфа,
загрузка нового кода фабрики, затем одной сделкой обновление фабрики на
прежнем адресе и смена кода для новых сейфов. Уже созданные агенты не
затрагиваются. Повторный запуск продолжает с места остановки: загруженный
код находится в сети по хешу. Ключ читается из файла и не печатается.

После обновления вернуть прежний код фабрики нельзя (в нём нет migrate),
но код новых сейфов возвращается: set_account_code.py --code 439.
Нужен только Python 3, пакеты не нужны.
"""

import argparse
import base64
import gzip
import hashlib
import json
import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "daemon"))
import chain   # noqa: E402
import tx      # noqa: E402
import wallet  # noqa: E402

REST = "https://axm-lcd.trickle.pro"
ADMIN = "axm1e4r6zyrwj5xltetdm0eap5zxldh577lh564l67"
FACTORY = "axm1z4n0utw0vg86v34gfadhfq5nt3gx789sc2jlhlwj0cjvd8vhp9wsr8ewyx"
OLD_FACTORY, OLD_ACCOUNT = 424, 439
SHA = {
    "agent_account": "ff29626019226651f0a17a3fe4c5475697e215930d08cc29"
                     "daaa0c2733c4a02c",
    "agent_factory": "4e656835482101612d93f45d3bb131b87b3523e89b8fb5a2"
                     "4128497a384ce9cf",
}


def read_key(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("privkey_hex="):
                return bytes.fromhex(line.split("=", 1)[1].strip())
    raise SystemExit(f"в {path} нет строки privkey_hex")


def execute(msg, funds=()):
    return (wallet.MSG_EXECUTE, wallet.execute_msg(
        ADMIN, FACTORY, wallet.compact(msg), funds))


def simulate(w, messages):
    raw = w._sign(messages, w.account()[1], 0, 0, simulate=True)
    return w._gas_used(raw)


def send(w, messages, what):
    number, seq = w.account()
    used = simulate(w, messages)
    gas = max(int(used * 1.2), used + 40000)
    fee = math.ceil(gas * w.price)
    if chain.balance(REST, ADMIN, "uaxm") < fee:
        raise SystemExit(f"на {ADMIN} не хватает AXM на комиссию "
                         f"{fee / 1e6:.2f}")
    raw = w._sign(messages, seq, gas, number)
    r = w.wait_tx(w._broadcast(raw))
    r = r.get("tx") or r
    print(f"{what}: комиссия {fee / 1e6:.2f} AXM, {r['txhash']}")


def find_code(w, sha):
    """Номер кода с этим хешем среди загруженных после прежних."""
    code = OLD_ACCOUNT
    while True:
        code += 1
        status, d = w.http("GET", f"/cosmwasm/wasm/v1/code/{code}")
        if status != 200:
            if "no such code" in str(d) or "not found" in str(d) \
                    or status == 404:
                return None
            raise SystemExit(f"код {code} не прочитан: {d}")
        if (d["code_info"]["data_hash"].lower() == sha
                and d["code_info"]["creator"] == ADMIN):
            return code


def upload(w, name, check):
    with open(os.path.join(HERE, name + ".wasm"), "rb") as f:
        raw = f.read()
    if hashlib.sha256(raw).hexdigest() != SHA[name]:
        raise SystemExit(f"{name}.wasm не тот, что проверялся")
    code = find_code(w, SHA[name])
    if code:
        print(f"{name}: уже загружен, код {code}")
        return code
    m = [("/cosmwasm.wasm.v1.MsgStoreCode",
          wallet._str(1, ADMIN) + wallet._bytes(2, gzip.compress(raw, 9)))]
    if check:
        print(f"{name}: симуляция загрузки прошла, газ {simulate(w, m)}")
        return None
    send(w, m, f"загрузка {name}")
    for _ in range(20):
        code = find_code(w, SHA[name])
        if code:
            print(f"{name}: код {code}")
            return code
        time.sleep(3)
    raise SystemExit("код загружен, но в сети его ещё не видно: повторите")


def factory_code(w):
    d = w.http("GET", f"/cosmwasm/wasm/v1/contract/{FACTORY}")[1]
    return int(d["contract_info"]["code_id"])


def trial(w):
    """Создание агента одной подписью: симуляция на настоящей сети."""
    pool = "axm1gy4hevyszv5mggqzg44k2er8yed6dvm3k8kz8sd4u4npcl2segxstw5ge6"
    source = "axm1umz4g0zaq4atx64ufp27c33fchn5dkja48sp4jymxusq3jmga0tspcy7tg"
    pairs = dict(map(tuple, chain.query_smart(
        REST, source, {"trade_policy": {}})["pairs"]))
    setup = {
        "pairs": [{"pool": pool, **pairs[pool]}],
        "limits": [{"asset": {"native": "uaxm"}, "per_trade": "5000000",
                    "daily": "20000000"}],
        "runtime": {"address": ADMIN, "expires_at": int(time.time()) + 3600},
        "runtime_funds": "2000"}
    for name, extra in (("одной подписью", {"setup": setup}),
                        ("по-старому", {})):
        gas = simulate(w, [execute({"create_account": {
            "daily_limit": "1000000", **extra}}, [("uaxm", 3000)])])
        print(f"создание агента {name}: симуляция прошла, газ {gas}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    w = wallet.Wallet(FACTORY, read_key(a.key_file), rest=REST,
                      chain_id="axiome-3", gas_prices="1.5uaxm", wait=300,
                      timeout=90)
    if w.address() != ADMIN:
        raise SystemExit("это не ключ администратора фабрики")
    w._check_chain()
    print(f"администратор {ADMIN}: "
          f"{chain.balance(REST, ADMIN, 'uaxm') / 1e6:.2f} AXM")
    account = upload(w, "agent_account", a.check)
    factory = upload(w, "agent_factory", a.check)
    if a.check:
        return print("ПРОВЕРКА: ничего не отправлено")
    before = chain.query_smart(REST, FACTORY, {"count": {}})
    messages = []
    if factory_code(w) != factory:
        if factory_code(w) != OLD_FACTORY:
            raise SystemExit("фабрика стоит на неизвестном коде")
        messages.append(("/cosmwasm.wasm.v1.MsgMigrateContract",
                         wallet._str(1, ADMIN) + wallet._str(2, FACTORY)
                         + wallet._uint(3, factory)
                         + wallet._bytes(4, b"{}")))
    config = chain.query_smart(REST, FACTORY, {"config": {}})
    if config["account_code_id"] != account:
        messages.append(execute({"update_config": {
            "account_code_id": account}}))
    if messages:
        send(w, messages, "обновление фабрики")
        time.sleep(6)
    now = chain.query_smart(REST, FACTORY, {"config": {}})
    if (factory_code(w) != factory
            or now != {**config, "account_code_id": account}
            or chain.query_smart(REST, FACTORY, {"count": {}}) < before):
        raise SystemExit(f"фабрика не в том виде, что ждали: {now}")
    trial(w)
    print("ГОТОВО: новые агенты создаются одной подписью")


if __name__ == "__main__":
    main()
