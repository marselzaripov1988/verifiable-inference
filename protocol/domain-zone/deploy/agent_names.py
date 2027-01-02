#!/usr/bin/env python3
"""Имена агентов в зоне .axm: привести поддомены к таблице, одной сделкой.

    python agent_names.py --dry-run    план и симуляция, ничего не отправляет
    python agent_names.py --send       отправить без вопросов

Таблица — agent_names.json рядом со скриптом (другая: --names файл):
    {"parent": "agent", "owner": "axm1…", "key_file": "…",
     "names": {"arb-1": "axm1…", "arb-2": "axm1…"}}

Нового имени нет в сети или адрес другой — set_subdomain, имени нет в таблице —
remove_subdomain. Подписывает владелец родительского имени (`owner`). Ключ —
файл keygen.py (строка privkey_hex), нигде не печатается; путь в `key_file`
или --key-file. Другая зона: --parent имя. Повторный запуск безопасен: сделанное пропускается.
"""
import argparse
import base64
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from cosmpy.aerial.contract.cosmwasm import create_cosmwasm_execute_msg
from cosmpy.aerial.tx import SigningCfg, Transaction, TxFee
from cosmpy.aerial.wallet import LocalWallet
from cosmpy.crypto.address import Address
from cosmpy.crypto.keypairs import PrivateKey, PublicKey

HERE = os.path.dirname(os.path.abspath(__file__))
CHAIN = "axiome-3"
ZONE = "axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2"
PAGE = 30


def http(lcd, path, body=None):
    req = urllib.request.Request(lcd + path, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except ValueError:
            return e.code, {}


def get(lcd, path):
    code, d = http(lcd, path)
    if code != 200:
        raise SystemExit(f"СТОП: сеть ответила {code}: {d.get('message', '')}")
    return d


def query(lcd, msg):
    q = urllib.parse.quote(base64.b64encode(json.dumps(msg).encode()).decode(), safe="")
    return get(lcd, f"/cosmwasm/wasm/v1/contract/{ZONE}/smart/{q}")["data"]


def load_table(path):
    with open(path, encoding="utf-8-sig") as f:
        t = json.load(f)
    if not t.get("names"):
        raise SystemExit(f"СТОП: в {path} нет ни одного имени")
    Address(t["owner"])
    for label, addr in t["names"].items():
        if (not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", label)
                or label[2:4] == "--"):
            raise SystemExit(f"СТОП: имя {label!r} не годится: латиница, цифры и дефис внутри")
        try:
            ok = str(addr).startswith("axm1") and Address(addr)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            raise SystemExit(f"СТОП: {label}: неверный адрес {addr}")
    return t


def current(lcd, parent):
    out, after = {}, None
    while True:
        page = query(lcd, {"subdomains": {"parent": parent, "start_after": after, "limit": PAGE}})
        for s in page:
            out[s["name"].split(".", 1)[0]] = s["owner"]
        last = page[-1]["name"].split(".", 1)[0] if page else None
        if not page or last == after:
            return out
        after = last


def plan(parent, want, have):
    """Сообщения контракту и строки для человека."""
    msgs, lines = [], []
    for label, addr in want.items():
        if have.get(label) == addr:
            continue
        msgs.append({"set_subdomain": {"parent": parent, "label": label, "owner": addr}})
        was = f" (сейчас {have[label]})" if label in have else ""
        lines.append(f"  + {label}.{parent}.axm -> {addr}{was}")
    for label in have:
        if label not in want:
            msgs.append({"remove_subdomain": {"parent": parent, "label": label}})
            lines.append(f"  - {label}.{parent}.axm удалить (было {have[label]})")
    return msgs, lines


def account(lcd, addr):
    a = get(lcd, f"/cosmos/auth/v1beta1/accounts/{addr}")["account"]
    a = a.get("base_account", a)
    return int(a["account_number"]), int(a["sequence"]), a.get("pub_key")


def build(msgs, sender, pub, seq, gas, fee):
    tx = Transaction()
    for m in msgs:
        tx.add_message(create_cosmwasm_execute_msg(Address(sender), Address(ZONE), m))
    return tx.seal(SigningCfg.direct(pub, seq), TxFee(amount=f"{fee}uaxm", gas_limit=gas))


def simulate(lcd, msgs, sender, pub, seq):
    probe = build(msgs, sender, pub, seq, 0, 0)
    probe._tx.signatures.extend([b""])
    code, d = http(lcd, "/cosmos/tx/v1beta1/simulate", {
        "tx_bytes": base64.b64encode(probe._tx.SerializeToString()).decode()})
    if code != 200:
        raise SystemExit(f"СТОП: симуляция не прошла: {d.get('message', code)}")
    return int(d["gas_info"]["gas_used"])


def read_key(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("privkey_hex="):
                return PrivateKey(bytes.fromhex(line.split("=", 1)[1].strip()))
    raise SystemExit(f"СТОП: в {path} нет строки privkey_hex")


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--send", action="store_true")
    ap.add_argument("--names", default=os.path.join(HERE, "agent_names.json"))
    ap.add_argument("--parent", help="имя зоны, с .axm или без; иначе из таблицы")
    ap.add_argument("--key-file")
    ap.add_argument("--lcd", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--gas-price", type=float, default=1.1)
    a = ap.parse_args()
    lcd = a.lcd.rstrip("/")
    t = load_table(a.names)
    parent = (a.parent or t.get("parent") or "agents").strip().lower().removesuffix(".axm")
    owner = t["owner"]

    net = get(lcd, "/cosmos/base/tendermint/v1beta1/node_info")["default_node_info"]["network"]
    if net != CHAIN:
        raise SystemExit(f"СТОП: сеть {net}, а нужна {CHAIN}")
    d = query(lcd, {"domain": {"name": parent}})
    free = d["state"] == "available"
    msgs, lines = plan(parent, t["names"], {} if free else current(lcd, parent))
    if not msgs:
        print("все имена уже как в таблице, отправлять нечего")
        return
    print(f"план для {parent}.axm:")
    print("\n".join(lines))
    if free:
        raise SystemExit(f"СТОП: {parent}.axm ещё не куплен. Ничего не отправлено")
    if d["state"] != "active" or d["owner"] != owner:
        raise SystemExit(f"СТОП: {parent}.axm сейчас у {d['owner']} ({d['state']}), а нужен {owner}.\n"
                         "Сначала передайте имя этому кошельку. Ничего не отправлено")

    number, seq, chain_pub = account(lcd, owner)
    wallet, key_file = None, a.key_file or t.get("key_file")
    if a.send:
        if not key_file:
            raise SystemExit("СТОП: укажите --key-file")
        wallet = LocalWallet(read_key(key_file), prefix="axm")
        if str(wallet.address()) != owner:
            raise SystemExit(f"СТОП: ключ даёт адрес {wallet.address()}, а владелец имени {owner}")
        pub = wallet.public_key()
    elif chain_pub:
        pub = PublicKey(base64.b64decode(chain_pub["key"]))   # симуляции ключ не нужен
    else:
        raise SystemExit("СТОП: кошелёк владельца ещё не отправлял сделок, симулировать нечем")

    used = simulate(lcd, msgs, owner, pub, seq)
    gas = math.ceil(used * 1.4)
    fee = math.ceil(gas * a.gas_price)
    coins = get(lcd, f"/cosmos/bank/v1beta1/balances/{owner}")["balances"]
    have = sum(int(c["amount"]) for c in coins if c["denom"] == "uaxm")
    print(f"симуляция прошла: газ {used}, комиссия {fee / 1e6:.2f} AXM, "
          f"баланс {have / 1e6:.2f} -> {(have - fee) / 1e6:.2f} AXM")
    if have < fee:
        raise SystemExit("СТОП: не хватает AXM на комиссию")
    if a.dry_run:
        print("ПРОВЕРКА ПРОЙДЕНА, ничего не отправлено")
        return

    tx = build(msgs, owner, pub, seq, gas, fee).sign(wallet.signer(), CHAIN, number)
    raw = tx._tx.SerializeToString()
    h = hashlib.sha256(raw).hexdigest().upper()
    print("сделка:", h, flush=True)
    try:
        code, d = http(lcd, "/cosmos/tx/v1beta1/txs", {
            "tx_bytes": base64.b64encode(raw).decode(), "mode": "BROADCAST_MODE_SYNC"})
        r = d.get("tx_response") or {}
        if r.get("code"):
            raise SystemExit(f"СТОП: сеть не приняла сделку: {r.get('raw_log')}")
        if code != 200:
            print(f"узел ответил {code}, проверяю, дошла ли сделка", flush=True)
    except OSError:
        print("узел не ответил, проверяю, дошла ли сделка", flush=True)
    end = time.time() + 240
    while time.time() < end:
        time.sleep(3)
        try:
            code, d = http(lcd, f"/cosmos/tx/v1beta1/txs/{h}")
        except (OSError, ValueError):
            continue
        r = d.get("tx_response") if code == 200 else None
        if r:
            if int(r["code"]):
                raise SystemExit(f"СТОП: сделка отклонена в блоке: {r['raw_log']}")
            print(f"ГОТОВО: блок {r['height']}, изменено имён: {len(msgs)}")
            return
    raise SystemExit("за 4 минуты блока нет. Не запускайте --send повторно, "
                     "сначала найдите сделку по номеру")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as e:
        sys.exit(f"СТОП: {e}")
