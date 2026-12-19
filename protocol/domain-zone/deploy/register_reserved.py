#!/usr/bin/env python3
"""Купить зарезервированное имя зоны .axm ключом администратора.

    python register_reserved.py --key-file C:/Users/x/Desktop/Zaripov/axiome-keys/admin-attestor.key \
        --name spot --owner axm1... [--endpoint https://домен/путь] [--years 1] --dry-run

Зарезервированные имена может купить только администратор зоны, по обычной
цене. Оплата уходит в казну зоны (свою же). Имя сразу записывается на
--owner (по умолчанию — сам администратор). Ключ читается из файла
keygen.py (строка privkey_hex) и нигде не печатается. До сделки сверяются
сеть, адрес ключа, состояние имени, цена и баланс.
"""

import argparse
import datetime
import json
import os
import sys
import urllib.parse

from cosmpy.aerial.client import LedgerClient, NetworkConfig
from cosmpy.aerial.contract import LedgerContract
from cosmpy.aerial.wallet import LocalWallet
from cosmpy.crypto.address import Address
from cosmpy.crypto.keypairs import PrivateKey

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from deploy_zone import read_key  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--owner")
    ap.add_argument("--endpoint")
    ap.add_argument("--years", type=int, default=1)
    ap.add_argument("--lcd", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--chain-id", default="axiome-3")
    ap.add_argument("--gas-price", type=float, default=1.1)
    ap.add_argument("--state", default=os.path.join(HERE, "deployed-axiome3.json"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    with open(a.state, encoding="utf-8") as f:
        zone_addr = json.load(f)["zone"]
    client = LedgerClient(NetworkConfig(
        chain_id=a.chain_id, fee_minimum_gas_price=a.gas_price,
        fee_denomination="uaxm", staking_denomination="uaxm", url="rest+" + a.lcd.rstrip("/")),
        query_timeout_secs=1200)
    zone = LedgerContract(None, client, address=Address(zone_addr))
    cfg = zone.query({"config": {}})

    wallet = LocalWallet(PrivateKey(read_key(a.key_file)), prefix="axm")
    sender = str(wallet.address())
    if sender != cfg["admin"]:
        raise SystemExit(f"ключ даёт адрес {sender}, а администратор зоны {cfg['admin']}")
    owner = a.owner or sender
    Address(owner)  # проверка контрольной суммы

    d = zone.query({"domain": {"name": a.name}})
    if d["state"] not in ("reserved", "available"):
        raise SystemExit(f"{d['name']}: {d['state']}, владелец {d.get('owner')}")
    price = zone.query({"price": {"name": a.name, "years": a.years}})
    msg = {"register": {"name": a.name, "years": a.years, "owner": owner}}
    if a.endpoint:
        u = urllib.parse.urlsplit(a.endpoint)
        if u.scheme != "https" or u.port or u.query or u.fragment or not u.hostname:
            raise SystemExit("--endpoint вида https://домен/путь")
        msg["register"]["records"] = {"endpoint": {"host": u.hostname, "path": u.path or "/"}}
    need = int(price["amount"]) + int(500_000 * a.gas_price * 1.65)
    balance = client.query_bank_balance(Address(sender), "uaxm")
    print(f"{d['name']}: {d['state']}, цена {int(price['amount']) / 1e6:,.0f} AXM за {a.years} г.")
    print(f"владелец: {owner}; оплата уйдёт в казну {cfg['treasury']}")
    print(f"баланс {balance / 1e6:,.2f} AXM, нужно ~{need / 1e6:,.2f} AXM")
    print("сообщение:", json.dumps(msg, ensure_ascii=False))
    if balance < need:
        raise SystemExit("не хватает AXM: пополните ключ администратора")
    if a.dry_run:
        print("проверки прошли, --dry-run: сделки не было")
        return

    tx = zone.execute(msg, wallet, funds=f"{price['amount']}uaxm").wait_to_complete()
    print("сделка:", tx.tx_hash)
    r = zone.query({"resolve": {"name": a.name}})
    assert r and r["owner"] == owner, r
    until = datetime.datetime.fromtimestamp(int(r["expires"]) // 10**9, datetime.timezone.utc)
    print(f"готово: {r['name']} → владелец {r['owner']}, до {until:%Y-%m-%d %H:%M} UTC")


if __name__ == "__main__":
    sys.exit(main())
