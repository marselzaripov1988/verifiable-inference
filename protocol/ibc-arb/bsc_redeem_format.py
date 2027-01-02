#!/usr/bin/env python3
"""Как выглядит заявка на выкуп BSC → USDT: тела последних транзакций redeem_burn
и mint_from_bsc_proof у моста в Axiome, плюс схема сообщений, если контракт её
отдаёт через ошибку. Только чтение."""
import base64
import json
import urllib.parse
import urllib.request

LCD = "https://axm-lcd.trickle.pro"
BRIDGE = "axm107ndzgcc3d36jdpeph8aplzqjurcpe4stmacljw5pce6sm49cggsl3ywjh"
CW20 = "axm1x0yksygmey9f0x5up06xj8577vj9dl0dgtvlgvguumrn6698marqaz0vlh"


def get(p):
    r = urllib.request.Request(LCD + p, headers={"Accept-Encoding": "identity", "User-Agent": "x"})
    try:
        with urllib.request.urlopen(r, timeout=30) as f:
            return json.load(f)
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read().decode()[:600]}


def dec(m):
    m = dict(m)
    if isinstance(m.get("msg"), dict) and "send" in m["msg"]:
        s = m["msg"]["send"]
        try:
            s["msg_decoded"] = json.loads(base64.b64decode(s.get("msg", "")))
        except Exception:  # noqa: BLE001
            pass
    return m


q = urllib.parse.quote(f"wasm._contract_address='{BRIDGE}'")
d = get(f"/cosmos/tx/v1beta1/txs?query={q}&order_by=ORDER_BY_DESC&limit=40")
seen = set()
for t, resp in zip(d.get("txs") or [], d.get("tx_responses") or []):
    acts = [a["value"] for ev in resp["events"] if ev["type"] == "wasm" for a in ev["attributes"] if a["key"] == "action"]
    key = tuple(sorted(set(acts)))
    if key in seen:
        continue
    seen.add(key)
    print("=== ", resp["timestamp"], resp["txhash"], "actions:", acts, "gas", resp.get("gas_used"))
    for m in t["body"]["messages"]:
        print(json.dumps(dec(m), ensure_ascii=False)[:1500])
    print("fee:", json.dumps(t["auth_info"]["fee"]))
    print("logs wasm:", json.dumps([{a["key"]: a["value"] for a in ev["attributes"]} for ev in resp["events"] if ev["type"] == "wasm"], ensure_ascii=False)[:1500])
for qq in ({"config": {}}, {"status": {}}, {"tiers": {}}, {"fee_tiers": {}}, {"_x": {}}):
    b = urllib.parse.quote(base64.b64encode(json.dumps(qq).encode()).decode())
    print("query", qq, json.dumps(get(f"/cosmwasm/wasm/v1/contract/{BRIDGE}/smart/{b}"), ensure_ascii=False)[:900])
