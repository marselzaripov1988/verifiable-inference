#!/usr/bin/env python3
"""USDC (Circle, Injective) в Axiome: пулы, реальная комиссия, цена в AXM и
AUSD, переводы по channel-1. Только чтение, без транзакций.

    python3 usdc_check.py [-o report.md]
    CHECK_LCD=https://axm-lcd.trickle.pro

USDC приходит в Axiome по пути Injective → Terra (channel-255) → Axiome
(channel-1): ibc/46618D5A…CB64, 6 знаков. Скрипт:
  * обходит пулы кодов 2 (спот) и 304 и находит те, где есть USDC, AXM,
    AUSD и мем-токены из пар с USDC;
  * для пулов с USDC сверяет котировку пула с резервами — так видна
    настоящая комиссия обмена (lp_fee_percent и protocol_fee_percent в
    разных кодах считаются по-разному);
  * по графу пулов считает цену 1 USDC в AXM и в AUSD;
  * показывает последние переводы Axiome → Terra по channel-1 и их итог.
"""
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request

LCD = os.environ.get("CHECK_LCD", "https://axm-lcd.trickle.pro").rstrip("/")
USDC = "ibc/46618D5AB08B5B3C8FF032F3939B52D6700600B2BF43265AE72B8B379FC8CB64"
CODES = [int(c) for c in os.environ.get("POOL_CODES", "2,304").split(",")]


def get(path):
    req = urllib.request.Request(LCD + path, headers={"User-Agent": "usdc-check",
                                                      "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def smart(c, q):
    b = urllib.parse.quote(base64.b64encode(json.dumps(q).encode()).decode())
    return get(f"/cosmwasm/wasm/v1/contract/{c}/smart/{b}")["data"]


def contracts(code):
    out, key = [], None
    while True:
        p = f"/cosmwasm/wasm/v1/code/{code}/contracts?pagination.limit=200"
        if key:
            p += "&pagination.key=" + urllib.parse.quote(key)
        d = get(p)
        out += d.get("contracts", [])
        key = (d.get("pagination") or {}).get("next_key")
        if not key:
            return out


def denom(d):
    return d.get("native") or d.get("cw20")


def main(argv):
    outp = argv[argv.index("-o") + 1] if "-o" in argv else None
    pools, names = [], {"uaxm": "AXM", USDC: "USDC",
                        "ibc/265435C653FE85CD659E88CD51D4A735BDD4D3804871400378A488C71D68C72B": "LUNA"}
    for d in get("/ibc/apps/transfer/v1/denoms?pagination.limit=200").get("denoms", []):
        if d.get("base") == "uatom":
            import hashlib
            path = "/".join(f"{h['port_id']}/{h['channel_id']}" for h in d.get("trace") or [])
            names["ibc/" + hashlib.sha256(f"{path}/uatom".encode()).hexdigest().upper()] = "ATOM"
    for code in CODES:
        for a in contracts(code):
            try:
                i = smart(a, {"info": {}})
            except Exception:  # noqa: BLE001
                continue
            t1, t2 = denom(i["token1_denom"]), denom(i["token2_denom"])
            try:
                f = smart(a, {"fee": {}})
            except Exception:  # noqa: BLE001
                f = {}
            pools.append({"pool": a, "code": code, "t1": t1, "r1": int(i["token1_reserve"]),
                          "t2": t2, "r2": int(i["token2_reserve"]), "fee_raw": f})
    for p in pools:
        for t in (p["t1"], p["t2"]):
            if t not in names and t.startswith("axm1"):
                try:
                    names[t] = smart(t, {"token_info": {}}).get("symbol", t[-6:])
                except Exception:  # noqa: BLE001
                    names[t] = t[-6:]
    nm = lambda t: names.get(t, t[-8:])
    ausd = [t for t, n in names.items() if n and n.upper() == "AUSD"]

    # настоящая комиссия: котировка пула против резервов
    for p in pools:
        if USDC not in (p["t1"], p["t2"]):
            continue
        amt = 10_000  # 0,01 USDC или 0,01 токена — сдвиг цены ничтожен
        for q, key in (({"token1_for_token2_price": {"token1_amount": str(amt)}}, "token2_amount"),):
            try:
                got = int(smart(p["pool"], q)[key])
                ideal = p["r2"] * amt / (p["r1"] + amt)
                p["fee_effective"] = 1 - got / ideal if ideal else None
                p["quote_1to2"] = got
            except Exception as e:  # noqa: BLE001
                p["fee_effective"] = f"нет котировки: {str(e)[:80]}"

    # граф: цена в AXM от каждого токена по лучшему (глубокому) пулу, BFS
    rate = {"uaxm": 1.0}
    frontier = ["uaxm"]
    via = {}
    while frontier:
        nxt = []
        for t in frontier:
            for p in pools:
                if p["r1"] <= 0 or p["r2"] <= 0:
                    continue
                for a, ra, b, rb in ((p["t1"], p["r1"], p["t2"], p["r2"]), (p["t2"], p["r2"], p["t1"], p["r1"])):
                    if a == t and b not in rate:
                        rate[b] = rate[t] * ra / rb   # 1 единица b стоит ra/rb единиц a
                        via[b] = (p["pool"], nm(a))
                        nxt.append(b)
        frontier = nxt

    L = ["# USDC (Circle, Injective) в Axiome", "", f"LCD {LCD}, {time.strftime('%d.%m.%Y %H:%M UTC', time.gmtime())}.",
         f"Просмотрено пулов: {len(pools)} (коды {CODES}). AUSD: {ausd or 'не найден'}.", "",
         "## Пулы с USDC", ""]
    for p in pools:
        if USDC in (p["t1"], p["t2"]):
            L.append(f"- {p['pool']} (код {p['code']}): {nm(p['t1'])} {p['r1'] / 1e6:,.2f} / {nm(p['t2'])} {p['r2'] / 1e6:,.2f}; "
                     f"fee {json.dumps(p['fee_raw'], ensure_ascii=False)}; реальная комиссия по котировке: "
                     f"{p.get('fee_effective') if isinstance(p.get('fee_effective'), str) else f'{p.get('fee_effective', 0) * 100:.2f} %'}.")
    L += ["", "## Все пулы с IBC-номиналами (ATOM, LUNA, USDC и другие)", ""]
    for p in pools:
        if any(t.startswith("ibc/") for t in (p["t1"], p["t2"])):
            L.append(f"- {p['pool']} (код {p['code']}): {nm(p['t1'])} {p['r1'] / 1e6:,.2f} / {nm(p['t2'])} {p['r2'] / 1e6:,.2f}.")
    L += ["", "## Пулы мем-токенов из пар с USDC", ""]
    memes = {t for p in pools if USDC in (p["t1"], p["t2"]) for t in (p["t1"], p["t2"]) if t != USDC}
    for p in pools:
        if (p["t1"] in memes or p["t2"] in memes) and USDC not in (p["t1"], p["t2"]):
            L.append(f"- {p['pool']} (код {p['code']}): {nm(p['t1'])} {p['r1'] / 1e6:,.2f} / {nm(p['t2'])} {p['r2'] / 1e6:,.2f}; "
                     f"fee {json.dumps(p['fee_raw'], ensure_ascii=False)}.")
    L += ["", "## Пулы AXM/AUSD", ""]
    for p in pools:
        if {p["t1"], p["t2"]} & set(ausd) and "uaxm" in (p["t1"], p["t2"]):
            L.append(f"- {p['pool']} (код {p['code']}): {nm(p['t1'])} {p['r1'] / 1e6:,.2f} / {nm(p['t2'])} {p['r2'] / 1e6:,.2f}; "
                     f"fee {json.dumps(p['fee_raw'], ensure_ascii=False)}.")
    for sym in ("AUSD", "BSC"):
        toks = [t for t, n in names.items() if n and n.upper() == sym]
        L += ["", f"## {sym}: выпуск и пулы", ""]
        for t in toks:
            for q in ("token_info", "minter", "marketing_info"):
                try:
                    L.append(f"- {t} {q}: {json.dumps(smart(t, {q: {}}), ensure_ascii=False)[:500]}")
                except Exception as e:  # noqa: BLE001
                    L.append(f"- {t} {q}: нет ({str(e)[:60]})")
            try:
                mnt = smart(t, {"minter": {}}).get("minter")
                mci = get(f"/cosmwasm/wasm/v1/contract/{mnt}")["contract_info"]
                L.append(f"- выпускает контракт: код {mci.get('code_id')}, админ {mci.get('admin') or 'нет'}, метка «{mci.get('label')}»")
                for q in ("config", "state", "info", "params"):
                    try:
                        L.append(f"  - {q}: {json.dumps(smart(mnt, {q: {}}), ensure_ascii=False)[:700]}")
                    except Exception as e:  # noqa: BLE001
                        if "unknown variant" in str(e) or "Error parsing" in str(e):
                            continue
                        L.append(f"  - {q}: нет ({str(e)[:200]})")
                bal = get(f"/cosmos/bank/v1beta1/balances/{mnt}").get("balances")
                L.append(f"  - баланс: {json.dumps(bal)[:300]}")
            except Exception as e:  # noqa: BLE001
                L.append(f"- выпускает обычный кошелёк, не контракт ({str(e)[:60]})")
            try:
                ci = get(f"/cosmwasm/wasm/v1/contract/{t}")["contract_info"]
                L.append(f"- контракт: код {ci.get('code_id')}, создатель {ci.get('creator')}, админ {ci.get('admin') or 'нет'}, метка «{ci.get('label')}»")
            except Exception:  # noqa: BLE001
                pass
            for p in pools:
                if t in (p["t1"], p["t2"]):
                    L.append(f"  - пул {p['pool']} (код {p['code']}): {nm(p['t1'])} {p['r1'] / 1e6:,.2f} / {nm(p['t2'])} {p['r2'] / 1e6:,.2f}; "
                             f"комиссия {p['fee_raw'].get('lp_fee_percent')} + {p['fee_raw'].get('protocol_fee_percent')}")
    L += ["", "## Цена по графу пулов (без комиссий, по резервам)", ""]
    if USDC in rate:
        L.append(f"- 1 USDC = {rate[USDC]:,.4f} AXM (последний пул {via.get(USDC)}).")
        for a in ausd:
            if a in rate:
                L.append(f"- 1 AUSD = {rate[a]:,.4f} AXM, значит 1 USDC = {rate[USDC] / rate[a]:,.4f} AUSD.")
    else:
        L.append("- USDC не связан с AXM ни одним путём пулов.")

    # переводы Axiome → Terra
    q = urllib.parse.quote("send_packet.packet_src_channel='channel-1'")
    try:
        d = get(f"/cosmos/tx/v1beta1/txs?query={q}&order_by=ORDER_BY_DESC&pagination.limit=20")
        L += ["", "## Переводы Axiome → Terra по channel-1", ""]
        for tx, resp in zip(d.get("txs") or [], d.get("tx_responses") or []):
            for m in (tx.get("body") or {}).get("messages") or []:
                if m.get("@type", "").endswith("MsgTransfer"):
                    tok = m.get("token") or {}
                    L.append(f"- {resp.get('timestamp')}: {int(tok.get('amount', 0)) / 1e6:,.6f} {nm(tok.get('denom', ''))}"
                             f" ({tok.get('denom', '')[:20]}), код {resp.get('code')}, {m.get('receiver', '')[:14]}…")
    except Exception as e:  # noqa: BLE001
        L.append(f"- поиск переводов: {e}")
    text = "\n".join(L) + "\n"
    if outp:
        open(outp, "w", encoding="utf-8").write(text)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
