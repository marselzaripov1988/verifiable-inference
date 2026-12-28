#!/usr/bin/env python3
"""Сверка выкупов и пополнений моста BSC: для последних redeem_burn и
mint_from_bsc_proof в Axiome ищет соответствующий перевод USDT в BNB Chain
в узком окне по времени. Плюс кто стоит за owner() контракта в BNB Chain.
Только чтение.

    python3 bsc_bridge_trace.py 0x1B1C…016C [-o trace.md]
"""
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

RPCS = [u for u in os.environ.get("BNB_RPCS", "https://bsc-rpc.publicnode.com,https://bsc-dataseed.bnbchain.org,https://bsc.drpc.org,https://binance.llamarpc.com,https://1rpc.io/bnb").split(",") if u]
LCD = os.environ.get("CHECK_LCD", "https://axm-lcd.trickle.pro").rstrip("/")
USDT = "0x55d398326f99059fF775485246999027B3197955"
MINTER = "axm107ndzgcc3d36jdpeph8aplzqjurcpe4stmacljw5pce6sm49cggsl3ywjh"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def rpc(method, params, prefer=None):
    last = None
    for url in ([prefer] if prefer else []) + RPCS:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "bridge-check"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                d = json.load(r)
            if "error" in d:
                last = f"{url}: {d['error']}"
                continue
            return d["result"]
        except Exception as e:  # noqa: BLE001
            last = f"{url}: {str(e)[:100]}"
        time.sleep(0.5)
    raise RuntimeError(last)


def word(a):
    return "0x" + "0" * 24 + a.lower()[2:]


def lcd(path):
    req = urllib.request.Request(LCD + path, headers={"User-Agent": "bridge-check", "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


_ts = {}


def ts(n):
    if n not in _ts:
        _ts[n] = int(rpc("eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)
    return _ts[n]


def block_at(t, head):
    lo, hi = head - 40_000_000, head
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if ts(mid) < t:
            lo = mid
        else:
            hi = mid
    return hi


def find_transfers(frm_addr, to_addr, t, head, window=1800):
    a, b = block_at(t - window, head), block_at(t + window, head)
    out, cur, span = [], a, 1000
    while cur <= b:
        to = min(cur + span - 1, b)
        try:
            out += rpc("eth_getLogs", [{"fromBlock": hex(cur), "toBlock": hex(to), "address": USDT,
                                        "topics": [TRANSFER, word(frm_addr) if frm_addr else None, word(to_addr) if to_addr else None]}])
            cur = to + 1
        except Exception as e:  # noqa: BLE001
            if span > 50:
                span //= 4
                continue
            return out, f"{a}-{b}: {str(e)[:150]}"
    return out, f"блоки {a}-{b}"


def bridge_txs():
    q = urllib.parse.quote(f"wasm._contract_address='{MINTER}'")
    res, page = [], 1
    while page <= 5:
        d = lcd(f"/cosmos/tx/v1beta1/txs?query={q}&order_by=ORDER_BY_DESC&page={page}&limit=100")
        rs = d.get("tx_responses") or []
        for resp in rs:
            for ev in resp.get("events") or []:
                if ev.get("type") != "wasm":
                    continue
                at = {x["key"]: x["value"] for x in ev.get("attributes", [])}
                if at.get("_contract_address") == MINTER and at.get("action"):
                    res.append((resp["timestamp"], resp["txhash"], at))
        if len(rs) < 100:
            break
        page += 1
    return res


def main(argv):
    bridge = argv[0]
    outp = argv[argv.index("-o") + 1] if "-o" in argv else None
    L = [f"# Сверка моста BSC {bridge}", ""]
    head = int(rpc("eth_blockNumber", []), 16)

    owner = "0x" + rpc("eth_call", [{"to": bridge, "data": "0x8da5cb5b"}, "latest"])[-40:]
    L.append(f"- owner {owner}, код {len(rpc('eth_getCode', [owner, 'latest'])) // 2 - 1} байт")
    for name, sel in (("getOwners()", "0xa0e67e2b"), ("getThreshold()", "0xe75235b8"), ("VERSION()", "0xffa1ad74"),
                      ("owner()", "0x8da5cb5b"), ("getMinDelay()", "0xf27a0c92")):
        try:
            v = rpc("eth_call", [{"to": owner, "data": sel}, "latest"])
            if name == "getOwners()":
                n = int(v[66:130], 16)
                v = [("0x" + v[130 + 64 * i + 24:130 + 64 * (i + 1)]) for i in range(n)]
            elif name in ("getThreshold()", "getMinDelay()"):
                v = int(v, 16)
            elif name == "VERSION()":
                v = bytes.fromhex(v[130:]).rstrip(b"\0").decode(errors="replace")
            elif name == "owner()":
                v = "0x" + v[-40:]
            L.append(f"  - {name}: {v}")
        except Exception as e:  # noqa: BLE001
            L.append(f"  - {name}: нет ({str(e)[:80]})")
    # EIP-1967 у владельца (Safe — прокси с singleton в слоте 0)
    L.append(f"  - слот 0 владельца (у Safe это адрес singleton): 0x{rpc('eth_getStorageAt', [owner, '0x0', 'latest'])[-40:]}")

    txs = bridge_txs()
    acts = {}
    for t, h, at in txs:
        acts.setdefault(at["action"], []).append((t, h, at))
    L += ["", "## Axiome: все действия моста", ""]
    for a, lst in acts.items():
        L.append(f"- {a}: {len(lst)}, с {lst[-1][0]} по {lst[0][0]}")
    mints = acts.get("mint_from_bsc_proof", [])
    burns = acts.get("redeem_burn", [])
    L.append(f"- Выпущено по доказательствам: {sum(int(x[2].get('mint_amount', 0)) for x in mints) / 1e6:,.2f} BSC")
    L.append(f"- Сожжено на выкуп (gross): {sum(int(x[2].get('gross_amount', 0)) for x in burns) / 1e6:,.2f} BSC, к выплате (net): {sum(int(x[2].get('net_amount', 0)) for x in burns) / 1e6:,.2f}")
    users = {}
    for x in burns:
        users[x[2].get("user")] = users.get(x[2].get("user"), 0) + 1
    L.append(f"- Кто сжигал: {json.dumps(users)}")
    rec = {}
    for x in mints:
        rec[x[2].get("recipient")] = rec.get(x[2].get("recipient"), 0) + 1
    L.append(f"- Кому выпускали: {json.dumps(rec)}")

    L += ["", "## Выкупы: Axiome сжёг → пришёл ли USDT в BNB Chain", ""]
    for t, h, at in burns[:6]:
        tt = int(datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").timestamp())
        net = int(at.get("net_amount", 0)) / 1e6
        found, rng = find_transfers(bridge, at.get("bsc_recipient"), tt, head, window=6 * 3600)
        hits = [(int(f["data"], 16) / 1e18, f["transactionHash"], ts(int(f["blockNumber"], 16)) - tt) for f in found]
        L.append(f"- {t} сжёг {int(at.get('gross_amount', 0)) / 1e6:g}, к выплате {net:g} → {at.get('bsc_recipient')}: "
                 + (", ".join(f"{v:g} USDT через {d // 60} мин, tx {hh}" for v, hh, d in hits) if hits else f"перевода не найдено ({rng})"))
    L += ["", "## Пополнения: USDT пришёл на мост → выпущен BSC", ""]
    for t, h, at in mints[:4]:
        tt = int(datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").timestamp())
        found, rng = find_transfers(at.get("payer"), bridge, tt, head, window=6 * 3600)
        hits = [(int(f["data"], 16) / 1e18, f["transactionHash"], ts(int(f["blockNumber"], 16)) - tt) for f in found]
        L.append(f"- {t} выпущено {int(at.get('mint_amount', 0)) / 1e6:g} BSC, депозит {int(at.get('gross_amount', 0)) / 1e18:g} от {at.get('payer')}, deposit_id {at.get('deposit_id', '')[:18]}…: "
                 + (", ".join(f"{v:g} USDT за {-d // 60} мин до выпуска, tx {hh}" for v, hh, d in hits) if hits else f"перевода не найдено ({rng})"))
    text = "\n".join(L) + "\n"
    if outp:
        open(outp, "w", encoding="utf-8").write(text)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
