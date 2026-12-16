#!/usr/bin/env python3
"""Список официальных пулов SPOT для рейтинга агентов. Только чтение.

Официальный пул — контракт кода пулов SPOT (code_id 2) с ликвидностью не
меньше MIN_TVL_AXM. Ликвидность в AXM: у пары с AXM — удвоенный резерв
AXM; у пары двух токенов — удвоенный резерв первого токена по его цене в
самом глубоком пуле с AXM. Порог отсекает пулы, где владелец агента мог
бы сам «наторговать» прибыль на пустом пуле со своим токеном.

    python3 spot_pools.py [MIN_TVL_AXM] > pools.json
"""
import base64
import json
import sys
import urllib.parse
import urllib.request

LCD = "https://axm-lcd.trickle.pro"
POOL_CODE = 2
MIN_TVL_AXM = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000


def get(path):
    req = urllib.request.Request(LCD + path, headers={"User-Agent": "spot-pools"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def smart(contract, query):
    q = urllib.parse.quote(base64.b64encode(json.dumps(query).encode()).decode())
    return get(f"/cosmwasm/wasm/v1/contract/{contract}/smart/{q}")["data"]


def contracts():
    out, key = [], None
    while True:
        p = f"/cosmwasm/wasm/v1/code/{POOL_CODE}/contracts?pagination.limit=200"
        if key:
            p += "&pagination.key=" + urllib.parse.quote(key)
        d = get(p)
        out += d.get("contracts", [])
        key = (d.get("pagination") or {}).get("next_key")
        if not key:
            return out


def denom(d):
    return d.get("native") or d.get("cw20")


def main():
    symbols, pools = {"uaxm": "AXM"}, []
    for c in contracts():
        i = smart(c, {"info": {}})
        f = smart(c, {"fee": {}})
        p = {"pool": c,
             "token1": denom(i["token1_denom"]), "token1_reserve": int(i["token1_reserve"]),
             "token2": denom(i["token2_denom"]), "token2_reserve": int(i["token2_reserve"]),
             "fee_percent": round(float(f.get("lp_fee_percent", 0)) +
                                  float(f.get("protocol_fee_percent", 0)), 4)}
        for t in (p["token1"], p["token2"]):
            if t not in symbols:
                try:
                    symbols[t] = smart(t, {"token_info": {}}).get("symbol", t[-6:])
                except Exception:  # noqa: BLE001
                    symbols[t] = t[-6:]
        pools.append(p)
    price = {}  # токен -> (uaxm за единицу, резерв AXM самого глубокого пула)
    for p in pools:
        if p["token1"] == "uaxm" and p["token2_reserve"] > 0:
            a = p["token1_reserve"]
            if a > price.get(p["token2"], (0, 0))[1]:
                price[p["token2"]] = (a / p["token2_reserve"], a)
    official = []
    for p in pools:
        if p["token1"] == "uaxm":
            tvl = 2 * p["token1_reserve"] / 1e6
        else:
            tvl = 2 * p["token1_reserve"] * price.get(p["token1"], (0, 0))[0] / 1e6
        if tvl >= MIN_TVL_AXM:
            official.append({"pool": p["pool"],
                             "pair": f'{symbols[p["token1"]]}/{symbols[p["token2"]]}',
                             "token1": p["token1"], "token2": p["token2"],
                             "fee_percent": p["fee_percent"], "tvl_axm": round(tvl)})
    official.sort(key=lambda x: -x["tvl_axm"])
    json.dump({"min_tvl_axm": MIN_TVL_AXM, "pools_total": len(pools),
               "official": official}, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
