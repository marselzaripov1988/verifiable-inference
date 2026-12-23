#!/usr/bin/env python3
"""Стенд: пулы SPOT (код 2), токены CW20 (код 26), сейф; замер газа круга.

Запуск в контейнере стенда: python3 /lab/lab.py <сейф.wasm> [<сейф2.wasm> ...]
"""
import json, subprocess, sys, time

H = "/chain"
BASE = ["--home", H, "--keyring-backend", "test", "--chain-id", "gaslab"]


def ax(*args, tx=False):
    cmd = ["axmd", *args, "--home", H, "-o", "json"]
    if tx:
        cmd = ["axmd", *args, *BASE, "--from", "val", "-y", "-o", "json",
               "--gas", "30000000", "--fees", "0uaxm", "-b", "sync"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-800:] + r.stdout[-400:])
    d = json.loads(r.stdout)
    if not tx:
        return d
    if d.get("code"):
        raise RuntimeError(d.get("raw_log"))
    h = d["txhash"]
    for _ in range(60):
        time.sleep(0.5)
        r = subprocess.run(["axmd", "q", "tx", h, "--home", H, "-o", "json"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            t = json.loads(r.stdout)
            if t.get("code"):
                raise RuntimeError(t.get("raw_log"))
            return t
    raise RuntimeError("tx not found " + h)


def attr(t, typ, key):
    for e in t["events"]:
        if e["type"] == typ:
            for a in e["attributes"]:
                if a["key"] == key:
                    return a["value"]


VAL = subprocess.run(["axmd", "keys", "show", "val", "-a", "--home", H, "--keyring-backend", "test"],
                     capture_output=True, text=True).stdout.strip()


def store(path):
    return int(attr(ax("tx", "wasm", "store", path, tx=True), "store_code", "code_id"))


def inst(code, msg, label, funds=None):
    args = ["tx", "wasm", "instantiate", str(code), json.dumps(msg), "--label", label, "--no-admin"]
    if funds:
        args += ["--amount", funds]
    return attr(ax(*args, tx=True), "instantiate", "_contract_address")


def ex(contract, msg, funds=None):
    args = ["tx", "wasm", "execute", contract, json.dumps(msg)]
    if funds:
        args += ["--amount", funds]
    return ax(*args, tx=True)


def q(contract, msg):
    return ax("q", "wasm", "contract-state", "smart", contract, json.dumps(msg))["data"]


M = 10**6
LP, POOL, CW20 = store("/lab/code1.wasm"), store("/lab/code2.wasm"), store("/lab/code26.wasm")
print("коды lp/pool/cw20", LP, POOL, CW20, flush=True)


def token(sym):
    return inst(CW20, {"name": sym, "symbol": sym, "decimals": 6,
                       "initial_balances": [{"address": VAL, "amount": str(10**15)}],
                       "mint": None}, sym)


def pool(t1, t2):
    d = lambda t: {"native": t} if t == "uaxm" else {"cw20": t}
    return inst(POOL, {"token1_denom": d(t1), "token2_denom": d(t2), "lp_token_code_id": LP,
                       "owner": VAL, "lp_fee_percent": "1", "protocol_fee_percent": "0.2",
                       "protocol_fee_recipient": VAL}, f"pool-{t1[-4:]}-{t2[-4:]}")


def liquidity(p, t1, a1, t2, a2):
    for t, a in ((t1, a1), (t2, a2)):
        if t != "uaxm":
            ex(t, {"increase_allowance": {"spender": p, "amount": str(a), "expires": None}})
    ex(p, {"add_liquidity": {"token1_amount": str(a1), "min_liquidity": "1",
                             "max_token2": str(a2), "expiration": None}},
       funds=f"{a1}uaxm" if t1 == "uaxm" else None)


A, B, C = token("TKA"), token("TKB"), token("TKC")
P1 = pool("uaxm", A); liquidity(P1, "uaxm", 100_000 * M, A, 100_000 * M)
P2 = pool(A, B);      liquidity(P2, A, 100_000 * M, B, 100_000 * M)
P3 = pool("uaxm", B); liquidity(P3, "uaxm", 130_000 * M, B, 100_000 * M)     # B дороже: круг выгоден
P4 = pool(B, C);      liquidity(P4, B, 100_000 * M, C, 100_000 * M)
P5 = pool("uaxm", C); liquidity(P5, "uaxm", 140_000 * M, C, 100_000 * M)
print("пулы", P1, P2, P3, P4, P5, flush=True)

ROUTES = {
    "2 шага (A: P1→P1?)": None,
    "3 шага AXM→A→B→AXM": [(P1, "token1"), (P2, "token1"), (P3, "token2")],
    "4 шага AXM→A→B→C→AXM": [(P1, "token1"), (P2, "token1"), (P4, "token1"), (P5, "token2")],
}
del ROUTES["2 шага (A: P1→P1?)"]

results = {}
for wasm in sys.argv[1:]:
    code = store(wasm)
    vault = inst(code, {"registry": VAL, "daily_limit": str(10**15), "owner": VAL, **({"collection": None} if "new" in wasm else {})},
                 "vault-" + wasm.split("/")[-1], funds=f"{1_000_000 * M}uaxm")
    ex(vault, {"trade": {"set_limit": {"asset": {"native": "uaxm"}, "per_trade": str(10**13), "daily": str(10**15)}}})
    ex(vault, {"trade": {"set_route_codes": {"codes": [POOL]}}})
    for name, hops in ROUTES.items():
        gas = []
        for i in range(3):          # первый раз — пулы ещё не в кэше сейфа
            amt = 50 * M
            t = ex(vault, {"trade": {"route": {"hops": [{"pool": p, "input": s} for p, s in hops],
                                               "amount": str(amt), "min_return": str(amt + 1)}}})
            gas.append(int(t["gas_used"]))
        results[(wasm, name)] = gas
        print(wasm.split("/")[-1], name, "газ:", gas, flush=True)
print(json.dumps({f"{k[0]}|{k[1]}": v for k, v in results.items()}, ensure_ascii=False))
