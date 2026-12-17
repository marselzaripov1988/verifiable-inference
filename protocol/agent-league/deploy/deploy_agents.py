#!/usr/bin/env python3
"""Выкладка NFT-агентов в сеть Axiome: пять кодов и четыре контракта.

    pip install cosmpy==0.12.2
    python deploy_agents.py --key-file C:/Users/x/Desktop/axiome-keys/admin-attestor.key \
        --wasm-dir wasm --dry-run          # проверки без сделок
    python deploy_agents.py ... (без --dry-run)

Что делает, по шагам (каждый результат пишется в --state, повторный
запуск пропускает сделанное):
  1. загружает коды agent-account, agent-factory, agent-collection,
     agent-market, agent-league;
  2. фабрика (`account_code_id`, реестр по умолчанию);
  3. коллекция, выпускает только фабрика;
  4. фабрике сообщается коллекция;
  5. рынок: комиссия 2% в казну, оплата в AXM и BARTR;
  6. рейтинг: официальные пулы из pools-axiome3.json, казна.
У всех четырёх контрактов администратор — ключ подписи (через него
идут будущие миграции и смена настроек).

Ключ читается из файла keygen.py (строка privkey_hex) и НИГДЕ не
печатается. До первой сделки адрес ключа сверяется с --admin, сеть — с
--chain-id, баланс — с оценкой расхода.
"""

import argparse
import gzip
import hashlib
import json
import os
import sys
import urllib.request

from cosmpy.aerial.client import LedgerClient, NetworkConfig
from cosmpy.aerial.contract import LedgerContract
from cosmpy.aerial.wallet import LocalWallet
from cosmpy.crypto.address import Address
from cosmpy.crypto.keypairs import PrivateKey

HERE = os.path.dirname(os.path.abspath(__file__))
CODES = ["agent_account", "agent_factory", "agent_collection", "agent_market", "agent_league"]
GAS_PER_BYTE = 20.39  # по девяти store_code в axiome-1 (РАЗВЁРТЫВАНИЕ.md)


def read_key(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("privkey_hex="):
                return bytes.fromhex(line.split("=", 1)[1].strip())
    raise SystemExit(f"в {path} нет строки privkey_hex")


def load_state(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(path, state):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--wasm-dir", required=True)
    ap.add_argument("--lcd", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--chain-id", default="axiome-3")
    ap.add_argument("--gas-price", type=float, default=1.1)
    ap.add_argument("--admin", default="axm1e4r6zyrwj5xltetdm0eap5zxldh577lh564l67")
    ap.add_argument("--treasury", default="axm1xdseqjdrl7jcfqw0j4xynmvvfpx5m520u6vs6c")
    ap.add_argument("--bartr", default="axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz")
    ap.add_argument("--registry", default="axm1fe5dsxm3vcnwjkvlgjk9mkvqnl6ggpay3y3r94hls7g3hz4s68tqcp547r",
                    help="реестр GPU по умолчанию для новых агентов (sm_89)")
    ap.add_argument("--pools-file", default=os.path.join(HERE, "pools-axiome3.json"))
    ap.add_argument("--pools", help="адреса через запятую вместо --pools-file")
    ap.add_argument("--fee-bps", type=int, default=200)
    ap.add_argument("--confidence-trades", type=int, default=10)
    ap.add_argument("--state", default=os.path.join(HERE, "deployed-axiome3.json"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    client = LedgerClient(NetworkConfig(
        chain_id=a.chain_id, fee_minimum_gas_price=a.gas_price,
        fee_denomination="uaxm", staking_denomination="uaxm", url="rest+" + a.lcd.rstrip("/")),
        # axm-lcd включает сделку в блок за минуты: ждать дольше умолчания.
        query_timeout_secs=1200)
    with urllib.request.urlopen(a.lcd.rstrip("/") + "/cosmos/base/tendermint/v1beta1/node_info",
                                timeout=30) as r:
        raw = r.read()
    if raw[:2] == b"\x1f\x8b":  # этот LCD отдаёт gzip, даже когда не просят
        raw = gzip.decompress(raw)
    network = json.loads(raw)["default_node_info"]["network"]
    if network != a.chain_id:
        raise SystemExit(f"узел в сети {network}, а не {a.chain_id}")

    wallet = LocalWallet(PrivateKey(read_key(a.key_file)), prefix="axm")
    sender = str(wallet.address())
    if sender != a.admin:
        raise SystemExit(f"ключ даёт адрес {sender}, ожидался {a.admin}")
    print(f"ключ подписи: {sender} (совпал с --admin)")

    if a.pools:
        pools = [p.strip() for p in a.pools.split(",") if p.strip()]
    else:
        with open(a.pools_file, encoding="utf-8") as f:
            pools = [p["pool"] for p in json.load(f)["official"]]
    print(f"официальных пулов: {len(pools)}")

    state = load_state(a.state)
    stored = state.get("codes", {})
    wasm, need = {}, 0
    for name in CODES:
        path = os.path.join(a.wasm_dir, name + ".wasm")
        with open(path, "rb") as f:
            body = f.read()
        size = len(gzip.compress(body, 9))
        gas = int(GAS_PER_BYTE * size)
        if name not in stored:  # уже загруженный код не тратит газ
            need += gas
        wasm[name] = path
        print(f"  {name}.wasm sha256 {hashlib.sha256(body).hexdigest()[:16]}…  ~{gas:,} газа")
    # cosmpy ставит лимит газа в 1,65 раза выше оценки, а сеть берёт плату
    # за весь лимит: загрузка agent_account в axiome-3 стоила 5,04 AXM.
    steps = sum(k not in state for k in ("factory", "collection", "market", "league")) + 1
    need = int((need + steps * 450_000) * a.gas_price * 1.65 * 1.15)
    balance = client.query_bank_balance(Address(sender), "uaxm")
    print(f"баланс {balance / 1e6:.2f} AXM, нужно с запасом ~{need / 1e6:.2f} AXM")
    if balance < need:
        raise SystemExit("не хватает AXM: пополните адрес подписи")
    if a.dry_run:
        print("проверки прошли, --dry-run: сделок не было")
        return

    state.setdefault("chain_id", a.chain_id)
    state.setdefault("codes", {})

    for name in CODES:
        if name in state["codes"]:
            print(f"код {name}: уже {state['codes'][name]}")
            continue
        code_id = LedgerContract(wasm[name], client).store(wallet)
        state["codes"][name] = code_id
        save_state(a.state, state)
        print(f"код {name}: code_id {code_id}")

    admin = Address(sender)

    def instantiate(key, code, msg, label):
        if key in state:
            print(f"{key}: уже {state[key]}")
            return state[key]
        c = LedgerContract(None, client, code_id=state["codes"][code])
        addr = str(c.instantiate(msg, wallet, label=label, admin_address=admin))
        state[key] = addr
        save_state(a.state, state)
        print(f"{key}: {addr}")
        return addr

    factory = instantiate("factory", "agent_factory", {
        "account_code_id": state["codes"]["agent_account"], "registry": a.registry}, "agent-factory-v2")
    collection = instantiate("collection", "agent_collection", {
        "name": "Axiome SPOT agents", "symbol": "AGENT", "minter": factory}, "agent-collection")
    if not state.get("factory_knows_collection"):
        LedgerContract(None, client, address=Address(factory)).execute(
            {"update_config": {"collection": collection}}, wallet).wait_to_complete()
        state["factory_knows_collection"] = True
        save_state(a.state, state)
        print("фабрике передана коллекция")
    market = instantiate("market", "agent_market", {
        "collection": collection, "fee_bps": a.fee_bps, "fee_collector": a.treasury,
        "cw20_tokens": [a.bartr]}, "agent-market")
    league = instantiate("league", "agent_league", {
        "collection": collection, "pools": pools, "confidence_trades": a.confidence_trades,
        "treasury": a.treasury}, "agent-league")

    # Признаки успеха: настройки читаются из цепочки и те самые.
    q = lambda addr, msg: LedgerContract(None, client, address=Address(addr)).query(msg)
    fc = q(factory, {"config": {}})
    assert fc["collection"] == collection and fc["account_code_id"] == state["codes"]["agent_account"], fc
    assert q(collection, {"minter": {}})["minter"] == factory
    mc = q(market, {"config": {}})
    assert mc["fee_collector"] == a.treasury and mc["fee_bps"] == a.fee_bps and mc["cw20_tokens"] == [a.bartr], mc
    lc = q(league, {"config": {}})
    assert lc["treasury"] == a.treasury and len(lc["pools"]) == len(set(pools)), lc
    state["checked"] = True
    save_state(a.state, state)
    print("проверки после выкладки прошли")
    print(json.dumps({k: state[k] for k in ("codes", "factory", "collection", "market", "league")},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    sys.exit(main())
