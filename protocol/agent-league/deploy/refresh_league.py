#!/usr/bin/env python3
"""Суточное обновление рейтинга агентов в сети (agent-league `refresh`).

Обновляет только тех агентов коллекции, у кого со времени прошлой записи в
рейтинге выросло число сделок (`track_record.total.trades`), пачками по 50.
Агенты без сделок и без изменений газа не тратят. Вызвать `refresh` может
любой адрес: ключ нужен только на газ, прав у него нет.

    pip install cosmpy==0.12.2
    python refresh_league.py --key-file /run/secrets/league.key --dry-run
    python refresh_league.py --key-file /run/secrets/league.key

Ключ — файл keygen.py (строка privkey_hex) или голый hex; не печатается.
Запуск раз в сутки: systemd-таймер `league-refresh.timer` рядом.
"""

import argparse
import json
import os
import sys

from cosmpy.aerial.client import LedgerClient, NetworkConfig
from cosmpy.aerial.contract import LedgerContract
from cosmpy.aerial.wallet import LocalWallet
from cosmpy.crypto.address import Address
from cosmpy.crypto.keypairs import PrivateKey

HERE = os.path.dirname(os.path.abspath(__file__))
BATCH = 50


def read_key(path):
    text = open(path, encoding="utf-8").read()
    hexes = [l.split("=", 1)[1] for l in text.splitlines() if l.startswith("privkey_hex=")]
    return bytes.fromhex((hexes[0] if hexes else text).strip())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--state", default=os.path.join(HERE, "deployed-axiome3.json"))
    ap.add_argument("--lcd", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--chain-id", default="axiome-3")
    ap.add_argument("--gas-price", type=float, default=1.5)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    deployed = json.load(open(a.state, encoding="utf-8"))
    client = LedgerClient(NetworkConfig(
        chain_id=a.chain_id, fee_minimum_gas_price=a.gas_price,
        fee_denomination="uaxm", staking_denomination="uaxm",
        url="rest+" + a.lcd.rstrip("/")), query_timeout_secs=1200)
    collection = LedgerContract(None, client, address=Address(deployed["collection"]))
    league = LedgerContract(None, client, address=Address(deployed["league"]))

    agents, start = [], None
    while True:
        q = {"all_tokens": {"limit": 100}}
        if start:
            q["all_tokens"]["start_after"] = start
        page = collection.query(q)["tokens"]
        agents += page
        if len(page) < 100:
            break
        start = page[-1]

    stale = []
    for agent in agents:
        trades = LedgerContract(None, client, address=Address(agent)).query(
            {"track_record": {}})["total"]["trades"]
        rating = league.query({"rating": {"agent": agent}})
        if trades and (rating is None or rating["stats"]["trades"] != trades):
            stale.append(agent)
    print(f"агентов {len(agents)}, обновить {len(stale)}")
    if a.dry_run or not stale:
        return

    wallet = LocalWallet(PrivateKey(read_key(a.key_file)), prefix="axm")
    print(f"ключ газа {wallet.address()}, баланс "
          f"{client.query_bank_balance(wallet.address(), 'uaxm') / 1e6:.2f} AXM")
    for i in range(0, len(stale), BATCH):
        batch = stale[i:i + BATCH]
        tx = league.execute({"refresh": {"agents": batch}}, wallet).wait_to_complete()
        print(f"refresh {len(batch)} агентов: сделка {tx.tx_hash}, газ {getattr(tx.response, 'gas_used', '?')}")


if __name__ == "__main__":
    sys.exit(main())
