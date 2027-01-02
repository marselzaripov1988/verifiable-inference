#!/usr/bin/env python3
"""Обновление кода рынка агентов в axiome-3: аукцион и имя агента в лоте.

    pip install cosmpy==0.12.2
    python upgrade_market.py --key-file C:/Users/x/Desktop/Zaripov/axiome-keys/admin-attestor.key --dry-run
    python upgrade_market.py --key-file C:/Users/x/Desktop/Zaripov/axiome-keys/admin-attestor.key

agent_market.wasm берётся из папки скрипта (или --wasm).

Шаги (результат каждого пишется в upgrade-state.json рядом со скриптом,
повторный запуск пропускает сделанное):
  1. загрузка нового кода agent_market (store);
  2. migrate рынка на новый код — адрес, лоты и настройки остаются;
  3. update_config: адрес доменной зоны .axm, чтобы в лотах были имена;
  4. проверка из цепочки: новый code_id, зона, условия аукциона по
     умолчанию, число лотов то же, что до обновления.

Ключ читается из файла (строка privkey_hex) и НИГДЕ не печатается. До
первой сделки сверяются: сеть, адрес ключа с админом контракта рынка,
sha256 wasm, баланс с оценкой расхода.
"""

import argparse
import base64
import gzip
import hashlib
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MARKET = "axm1mn4q4q7vtud0fyd7nmvw46mdqf2cpl6tq4wyeepffat5zkp58xzsvp8a86"
ZONE = "axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2"
ADMIN = "axm1e4r6zyrwj5xltetdm0eap5zxldh577lh564l67"
WASM_SHA256 = "460c3ac5387a23eb56a406ee00f588e55e97109b35ea9cc528828a3fad05ab2d"
DEFAULT_RULES = {"min_duration": 3600, "max_duration": 2592000, "step_bps": 500, "extend_seconds": 600}


def store_gas(raw, gz):
    """Газ загрузки: 3 за байт wasm (компиляция) + 10 за байт сделки (сжатый
    wasm) + основа. Сверено с кодом 426: 274 562 / 71 549 байт → 1,607 млн."""
    return 3 * raw + 10 * gz + 70_000


def get(lcd, path):
    with urllib.request.urlopen(lcd + path, timeout=60) as r:
        raw = r.read()
    if raw[:2] == b"\x1f\x8b":  # этот LCD отдаёт gzip, даже когда не просят
        raw = gzip.decompress(raw)
    return json.loads(raw)


def smart(lcd, addr, msg):
    q = base64.b64encode(json.dumps(msg).encode()).decode()
    return get(lcd, f"/cosmwasm/wasm/v1/contract/{addr}/smart/{q}")["data"]


def all_listings(lcd):
    out, after = [], None
    while True:
        page = smart(lcd, MARKET, {"listings": {"start_after": after, "limit": 30}})["listings"]
        out += [p["token_id"] for p in page]
        if len(page) < 30:
            return out
        after = page[-1]["token_id"]


def read_key(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("privkey_hex="):
                return bytes.fromhex(line.split("=", 1)[1].strip())
    raise SystemExit(f"в {path} нет строки privkey_hex")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--wasm", default=os.path.join(HERE, "agent_market.wasm"))
    ap.add_argument("--lcd", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--chain-id", default="axiome-3")
    ap.add_argument("--gas-price", type=float, default=1.1)
    ap.add_argument("--state", default=os.path.join(HERE, "upgrade-state.json"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    lcd = a.lcd.rstrip("/")

    network = get(lcd, "/cosmos/base/tendermint/v1beta1/node_info")["default_node_info"]["network"]
    if network != a.chain_id:
        raise SystemExit(f"узел в сети {network}, а не {a.chain_id}")

    with open(a.wasm, "rb") as f:
        body = f.read()
    sha = hashlib.sha256(body).hexdigest()
    if sha != WASM_SHA256:
        raise SystemExit(f"agent_market.wasm не тот: sha256 {sha}")
    gz = len(gzip.compress(body, 9))
    print(f"agent_market.wasm: {len(body):,} байт, sha256 совпал")

    info = get(lcd, f"/cosmwasm/wasm/v1/contract/{MARKET}")["contract_info"]
    if info["admin"] != ADMIN:
        raise SystemExit(f"админ рынка {info['admin']}, а не {ADMIN}")
    listings = all_listings(lcd)
    print(f"рынок {MARKET}: код {info['code_id']}, лотов {len(listings)}")

    from cosmpy.aerial.client import LedgerClient, NetworkConfig
    from cosmpy.aerial.contract import LedgerContract
    from cosmpy.aerial.wallet import LocalWallet
    from cosmpy.crypto.address import Address
    from cosmpy.crypto.keypairs import PrivateKey

    wallet = LocalWallet(PrivateKey(read_key(a.key_file)), prefix="axm")
    sender = str(wallet.address())
    if sender != ADMIN:
        raise SystemExit(f"ключ даёт адрес {sender}, а админ рынка {ADMIN}")
    print(f"ключ подписи: {sender} (админ рынка)")

    state = {}
    if os.path.exists(a.state):
        with open(a.state, encoding="utf-8") as f:
            state = json.load(f)

    # cosmpy ставит лимит газа в 1,65 раза выше оценки, сеть берёт плату за
    # весь лимит; migrate и update_config — по ~0,45 млн газа с запасом.
    gas = (0 if "code_id" in state else store_gas(len(body), gz))
    gas += (0 if state.get("migrated") else 450_000) + (0 if state.get("zone_set") else 450_000)
    need = int(gas * a.gas_price * 1.65 * 1.15)
    balance = int(get(lcd, f"/cosmos/bank/v1beta1/balances/{sender}/by_denom?denom=uaxm")["balance"]["amount"])
    print(f"баланс {balance / 1e6:.2f} AXM, нужно с запасом ~{need / 1e6:.2f} AXM")
    if balance < need:
        raise SystemExit(f"не хватает {(need - balance) / 1e6:.2f} AXM: пополните {sender}")
    if a.dry_run:
        print("проверки прошли, --dry-run: сделок не было")
        return

    client = LedgerClient(NetworkConfig(
        chain_id=a.chain_id, fee_minimum_gas_price=a.gas_price,
        fee_denomination="uaxm", staking_denomination="uaxm", url="rest+" + lcd),
        # axm-lcd включает сделку в блок за минуты: ждать дольше умолчания.
        query_timeout_secs=1200)

    def save():
        with open(a.state, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)

    state.setdefault("listings_before", len(listings))
    if "code_id" not in state:
        print("1/3 загрузка кода (до 10 минут)…")
        state["code_id"] = LedgerContract(a.wasm, client).store(wallet)
        save()
    print(f"новый код: {state['code_id']}")

    market = LedgerContract(None, client, address=Address(MARKET))
    if not state.get("migrated"):
        print("2/3 migrate рынка…")
        market.migrate({}, wallet, state["code_id"]).wait_to_complete()
        state["migrated"] = True
        save()
    if not state.get("zone_set"):
        print("3/3 адрес зоны в настройки рынка…")
        market.execute({"update_config": {"zone": ZONE}}, wallet).wait_to_complete()
        state["zone_set"] = True
        save()

    info = get(lcd, f"/cosmwasm/wasm/v1/contract/{MARKET}")["contract_info"]
    assert int(info["code_id"]) == int(state["code_id"]), info
    cfg = smart(lcd, MARKET, {"config": {}})
    assert cfg["zone"] == ZONE and cfg["auction"] == DEFAULT_RULES, cfg
    after = all_listings(lcd)
    assert len(after) == state["listings_before"], (len(after), state["listings_before"])
    assert smart(lcd, MARKET, {"auctions": {}})["auctions"] == []
    state["checked"] = True
    save()
    print(f"готово: рынок на коде {state['code_id']}, зона {ZONE}, лотов {len(after)}, "
          f"аукцион: шаг 5%, продление 10 мин, срок 1 ч – 30 дней")


if __name__ == "__main__":
    sys.exit(main())
