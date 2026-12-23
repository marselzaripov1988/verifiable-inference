#!/usr/bin/env python3
"""Сменить код аккаунта (сейфа) в фабрике агентов ключом её администратора.

    python set_account_code.py --key-file C:/Users/x/Desktop/Zaripov/axiome-keys/admin-attestor.key --code N --check
    python set_account_code.py --key-file ... --code N
    python set_account_code.py --key-file ... --code 423          # вернуть прежний код

Ключ читается из файла (строка privkey_hex=…) и нигде не печатается и не
копируется. До сделки сверяются сеть, адрес ключа с админом фабрики, что
код N существует и что баланса хватает на газ. С --check сделка собирается,
подписывается и проверяется симуляцией цепочки, но не отправляется.
Уже созданные аккаунты смена не затрагивает: меняется код только для новых.
"""
import argparse
import json
import sys
import urllib.request

from cosmpy.aerial.client import LedgerClient, NetworkConfig
from cosmpy.aerial.client.utils import prepare_basic_transaction
from cosmpy.aerial.contract import LedgerContract
from cosmpy.aerial.contract.cosmwasm import create_cosmwasm_execute_msg
from cosmpy.aerial.tx import Transaction
from cosmpy.aerial.wallet import LocalWallet
from cosmpy.crypto.address import Address
from cosmpy.crypto.keypairs import PrivateKey

FACTORY = "axm1z4n0utw0vg86v34gfadhfq5nt3gx789sc2jlhlwj0cjvd8vhp9wsr8ewyx"


def read_key(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("privkey_hex="):
                return bytes.fromhex(line.split("=", 1)[1].strip())
    raise SystemExit(f"в {path} нет строки privkey_hex")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--code", type=int, required=True)
    ap.add_argument("--lcd", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--chain-id", default="axiome-3")
    ap.add_argument("--gas-price", type=float, default=1.5)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()

    client = LedgerClient(NetworkConfig(
        chain_id=a.chain_id, fee_minimum_gas_price=a.gas_price,
        fee_denomination="uaxm", staking_denomination="uaxm",
        url="rest+" + a.lcd.rstrip("/")), query_timeout_secs=600)
    factory = LedgerContract(None, client, address=Address(FACTORY))
    cfg = factory.query({"config": {}})
    wallet = LocalWallet(PrivateKey(read_key(a.key_file)), prefix="axm")
    sender = str(wallet.address())
    if sender != cfg["admin"]:
        raise SystemExit(f"ключ даёт адрес {sender}, а админ фабрики {cfg['admin']}")
    try:
        with urllib.request.urlopen(f"{a.lcd.rstrip('/')}/cosmwasm/wasm/v1/code/{a.code}", timeout=60) as r:
            code = json.load(r)["code_info"]
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"код {a.code} не найден в цепочке: {e}")
    balance = client.query_bank_balance(Address(sender), "uaxm")
    print(f"админ {sender}: {balance / 1e6:,.2f} AXM")
    print(f"фабрика {FACTORY}: код аккаунта сейчас {cfg['account_code_id']}, станет {a.code}")
    print(f"код {a.code}: загрузил {code['creator']}, хэш {code['data_hash'][:16]}…")
    if cfg["account_code_id"] == a.code:
        print("уже стоит этот код — делать нечего")
        return
    if balance < 1_000_000:
        raise SystemExit("на ключе админа меньше 1 AXM: не хватит на газ")
    msg = {"update_config": {"account_code_id": a.code}}
    tx = Transaction()
    tx.add_message(create_cosmwasm_execute_msg(wallet.address(), Address(FACTORY), msg))
    tx = prepare_basic_transaction(client, tx, wallet)   # здесь симуляция цепочки
    print("симуляция цепочки прошла")
    if a.check:
        print("--check: сделка НЕ отправлена")
        return
    r = client.broadcast_tx(tx).wait_to_complete()
    print("сделка:", r.tx_hash)
    now = factory.query({"config": {}})["account_code_id"]
    print(f"готово: код аккаунта в фабрике {now}")
    if now != a.code:
        raise SystemExit("код не сменился — смотрите сделку")


if __name__ == "__main__":
    sys.exit(main())
