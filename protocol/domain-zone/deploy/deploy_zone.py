#!/usr/bin/env python3
"""Выкладка доменной зоны .axm в сеть Axiome: код, контракт, резерв брендов.

    pip install cosmpy==0.12.2
    python deploy_zone.py --key-file C:/Users/x/Desktop/axiome-keys/admin-attestor.key --dry-run
    python deploy_zone.py --key-file ...          (без --dry-run)

Шаги (результат каждого пишется в --state, повторный запуск пропускает
сделанное):
  1. сверяет sha256 domain_zone.wasm с domain_zone.wasm.sha256 и загружает код;
  2. создаёт зону: цены 1 000 / 10 000 / 100 000 AXM в год (5+ / 4 / 1–3
     символа), оплата в казну комиссий рынка агентов, льготный период 30
     дней, до 10 лет; администратор зоны и wasm-администратор — ключ подписи;
  3. резервирует бренды (--reserve);
  4. читает настройки и резерв из цепочки и сверяет.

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
GAS_PER_BYTE = 20.39  # по девяти store_code в axiome-1 (РАЗВЁРТЫВАНИЕ.md)
AXM = 1_000_000
RESERVE = ("axiome,axm,crossfi,xfi,spot,bartr,lstb,artery,cubik,kubik,collexium,"
           "cosmos,ibc,ton,evm,admin,treasury")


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
    ap.add_argument("--wasm", default=os.path.join(HERE, "domain_zone.wasm"))
    ap.add_argument("--lcd", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--chain-id", default="axiome-3")
    ap.add_argument("--gas-price", type=float, default=1.1)
    ap.add_argument("--admin", default="axm1e4r6zyrwj5xltetdm0eap5zxldh577lh564l67")
    ap.add_argument("--treasury", default="axm1xdseqjdrl7jcfqw0j4xynmvvfpx5m520u6vs6c")
    ap.add_argument("--zone", default="axm")
    ap.add_argument("--base", type=int, default=1_000, help="AXM в год, 5+ символов")
    ap.add_argument("--four", type=int, default=10_000, help="AXM в год, 4 символа")
    ap.add_argument("--short", type=int, default=100_000, help="AXM в год, 1–3 символа")
    ap.add_argument("--grace-days", type=int, default=30)
    ap.add_argument("--max-years", type=int, default=10)
    ap.add_argument("--reserve", default=RESERVE, help="метки через запятую")
    ap.add_argument("--state", default=os.path.join(HERE, "deployed-axiome3.json"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    with open(a.wasm, "rb") as f:
        body = f.read()
    digest = hashlib.sha256(body).hexdigest()
    with open(a.wasm + ".sha256", encoding="utf-8") as f:
        want = f.read().split()[0]
    if digest != want:
        raise SystemExit(f"sha256 {a.wasm} = {digest}, ожидался {want}")
    print(f"domain_zone.wasm sha256 {digest} (совпал)")
    reserve = sorted({r.strip() for r in a.reserve.split(",") if r.strip()})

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

    state = load_state(a.state)
    need = 0
    if "code_id" not in state:
        need += int(GAS_PER_BYTE * len(gzip.compress(body, 9)))
    steps = ("zone" not in state) + ("reserved" not in state)
    # cosmpy ставит лимит газа в 1,65 раза выше оценки, а сеть берёт плату за весь лимит.
    need = int((need + steps * 450_000) * a.gas_price * 1.65 * 1.15)
    balance = client.query_bank_balance(Address(sender), "uaxm")
    print(f"баланс {balance / 1e6:.2f} AXM, нужно с запасом ~{need / 1e6:.2f} AXM")
    if balance < need:
        raise SystemExit("не хватает AXM: пополните адрес подписи")

    init = {
        "admin": sender, "zone": a.zone, "denom": "uaxm", "treasury": a.treasury,
        "prices": {"short": str(a.short * AXM), "four": str(a.four * AXM), "base": str(a.base * AXM)},
        "grace_seconds": a.grace_days * 86400, "max_years": a.max_years,
    }
    print("зона:", json.dumps(init, ensure_ascii=False))
    print("резерв:", ", ".join(reserve))
    if a.dry_run:
        print("проверки прошли, --dry-run: сделок не было")
        return

    state.setdefault("chain_id", a.chain_id)
    state.setdefault("wasm_sha256", digest)
    if "code_id" not in state:
        state["code_id"] = LedgerContract(a.wasm, client).store(wallet)
        save_state(a.state, state)
    print(f"код: code_id {state['code_id']}")

    if "zone" not in state:
        c = LedgerContract(None, client, code_id=state["code_id"])
        state["zone"] = str(c.instantiate(init, wallet, label="domain-zone-axm",
                                          admin_address=Address(sender)))
        save_state(a.state, state)
    print(f"зона: {state['zone']}")
    zone = LedgerContract(None, client, address=Address(state["zone"]))

    if "reserved" not in state:
        zone.execute({"reserve": {"names": reserve}}, wallet).wait_to_complete()
        state["reserved"] = reserve
        save_state(a.state, state)
    print("резерв записан")

    # Признаки успеха: настройки и резерв читаются из цепочки и те самые.
    cfg = zone.query({"config": {}})
    assert cfg["admin"] == sender and cfg["treasury"] == a.treasury and cfg["zone"] == a.zone, cfg
    assert cfg["prices"] == init["prices"] and cfg["denom"] == "uaxm", cfg
    for name in state["reserved"]:
        assert zone.query({"domain": {"name": name}})["state"] == "reserved", name
    price = zone.query({"price": {"name": "agent", "years": 1}})
    assert price == {"denom": "uaxm", "amount": str(a.base * AXM)}, price
    state["checked"] = True
    save_state(a.state, state)
    print("проверки после выкладки прошли")
    print(json.dumps(state, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    sys.exit(main())
