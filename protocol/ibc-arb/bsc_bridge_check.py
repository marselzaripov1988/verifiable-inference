#!/usr/bin/env python3
"""Мост BSC (Bazer stable coin) между BNB Chain и Axiome: резерв, владелец,
выкупы. Только чтение, без транзакций.

    python3 bsc_bridge_check.py 0x1B1C316BFFF8Bd0354CF4F3BDe8bc543B1c0016C [-o report.md]
    BNB_RPC=https://bsc-rpc.publicnode.com   CHECK_LCD=https://axm-lcd.trickle.pro

Что выясняется:
  * контракт ли это, прокси ли (EIP-1967), кто owner, на паузе ли;
  * сколько на нём USDT (BEP-20) и сравнение с выпуском BSC в Axiome;
  * переводы USDT на контракт и с него за последние дни, и есть ли в
    событиях контракта адреса axm1… — признак, что это мост в Axiome;
  * со стороны Axiome: контракт «BSC Bridge», его настройки и последние
    выпуски и сжигания.
"""
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request

RPC = os.environ.get("BNB_RPC", "https://bsc-rpc.publicnode.com")
LCD = os.environ.get("CHECK_LCD", "https://axm-lcd.trickle.pro").rstrip("/")
USDT = "0x55d398326f99059fF775485246999027B3197955"     # USDT BEP-20, 18 знаков
BSC_CW20 = "axm1x0yksygmey9f0x5up06xj8577vj9dl0dgtvlgvguumrn6698marqaz0vlh"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
IMPL_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
ADMIN_SLOT = "0xb53127684a568b3173ae13b9f8a6016e243e63b6e8ee1178d6a717850b5d6103"


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json",
                                                          "User-Agent": "bridge-check"})
    with urllib.request.urlopen(req, timeout=40) as r:
        d = json.load(r)
    if "error" in d:
        raise RuntimeError(d["error"])
    return d["result"]


def call(to, data):
    return rpc("eth_call", [{"to": to, "data": data}, "latest"])


def addr_word(a):
    return "0x" + "0" * 24 + a.lower()[2:]


def lcd(path):
    req = urllib.request.Request(LCD + path, headers={"User-Agent": "bridge-check", "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def smart(c, q):
    b = urllib.parse.quote(base64.b64encode(json.dumps(q).encode()).decode())
    return lcd(f"/cosmwasm/wasm/v1/contract/{c}/smart/{b}")["data"]


def try_(f, *a):
    try:
        return f(*a)
    except Exception as e:  # noqa: BLE001
        return f"нет ({str(e)[:120]})"


def logs(address=None, topics=None, span=50_000, total=1_500_000):
    """Логи за последние total блоков кусками по span (публичный RPC режет диапазон)."""
    head = int(rpc("eth_blockNumber", []), 16)
    out, frm, err = [], head - total, None
    while frm < head:
        to = min(frm + span - 1, head)
        f = {"fromBlock": hex(frm), "toBlock": hex(to)}
        if address:
            f["address"] = address
        if topics:
            f["topics"] = topics
        try:
            out += rpc("eth_getLogs", [f])
            frm = to + 1
        except Exception as e:  # noqa: BLE001
            if span > 2000:
                span //= 2
                continue
            err = str(e)[:200]
            frm = to + 1
    return out, head, err


def ascii_in(hexdata):
    try:
        b = bytes.fromhex(hexdata[2:])
    except ValueError:
        return []
    s = b.decode("latin-1")
    import re
    return re.findall(r"(axm1[0-9a-z]{38,60}|terra1[0-9a-z]{38})", s)


def main(argv):
    bridge = argv[0]
    outp = argv[argv.index("-o") + 1] if "-o" in argv else None
    L = [f"# Мост BSC: {bridge}", "", f"BNB RPC {RPC}, LCD {LCD}, {time.strftime('%d.%m.%Y %H:%M UTC', time.gmtime())}.", ""]

    code = rpc("eth_getCode", [bridge, "latest"])
    L.append(f"- Код контракта: {len(code) // 2 - 1} байт" + (" (это контракт)" if len(code) > 2 else " — это не контракт, обычный кошелёк"))
    impl = rpc("eth_getStorageAt", [bridge, IMPL_SLOT, "latest"])
    adm = rpc("eth_getStorageAt", [bridge, ADMIN_SLOT, "latest"])
    if int(impl, 16):
        L.append(f"- Прокси EIP-1967: реализация 0x{impl[-40:]}, админ прокси 0x{adm[-40:]}. Логику можно заменить.")
    else:
        L.append("- Не прокси EIP-1967 (слот реализации пуст).")
    for name, sel in (("owner()", "0x8da5cb5b"), ("paused()", "0x5c975abb"), ("token()", "0xfc0c546a"),
                      ("usdt()", "0x2f48ab7d"), ("oracle()", "0x7dc0d1d0"), ("admin()", "0xf851a440")):
        v = try_(call, bridge, sel)
        if isinstance(v, str) and v.startswith("0x") and len(v) == 66:
            L.append(f"- {name}: 0x{v[-40:]}" if name not in ("paused()",) else f"- {name}: {bool(int(v, 16))}")
    owner = try_(call, bridge, "0x8da5cb5b")
    if isinstance(owner, str) and owner.startswith("0x") and len(owner) == 66:
        oc = rpc("eth_getCode", ["0x" + owner[-40:], "latest"])
        L.append(f"  - владелец {'контракт (возможно мультиподпись)' if len(oc) > 2 else 'обычный кошелёк, один ключ'}")
    # строки в байткоде: имена функций не видны, но селекторы видны — ищем типичные «вывести всё»
    for name, sel in (("withdraw(address,uint256)", "f3fef3a3"), ("emergencyWithdraw", "db2e21bc"),
                      ("withdrawToken(address,address,uint256)", "01e33667"), ("rescueTokens", "57376198"),
                      ("transferOwnership(address)", "f2fde38b"), ("upgradeTo(address)", "3659cfe6"),
                      ("pause()", "8456cb59")):
        if sel in code:
            L.append(f"- В байткоде есть селектор {name}")

    bal = int(call(USDT, "0x70a08231" + addr_word(bridge)[2:]), 16) / 1e18
    sup = int(smart(BSC_CW20, {"token_info": {}})["total_supply"]) / 1e6
    L += ["", f"## Резерв", "", f"- USDT (BEP-20) на контракте: {bal:,.4f}",
          f"- Выпущено BSC в Axiome: {sup:,.4f}",
          f"- Покрытие: {bal / sup * 100:,.1f} %" if sup else "- Покрытие: выпуска нет"]

    days = os.environ.get("DAYS", "10")
    inc, head, e1 = logs(USDT, [TRANSFER, None, addr_word(bridge)], total=int(float(days) * 86400 / 0.75))
    outg, _, e2 = logs(USDT, [TRANSFER, addr_word(bridge)], total=int(float(days) * 86400 / 0.75))
    sm = lambda ls: sum(int(x["data"], 16) for x in ls) / 1e18
    L += ["", f"## Переводы USDT за ~{days} дн. (до блока {head})", "",
          f"- На мост: {len(inc)} переводов, {sm(inc):,.2f} USDT",
          f"- С моста: {len(outg)} переводов, {sm(outg):,.2f} USDT"]
    for e in (e1, e2):
        if e:
            L.append(f"- часть диапазона не прочиталась: {e}")
    for x in sorted(outg, key=lambda x: int(x["blockNumber"], 16))[-10:]:
        L.append(f"  - выкуп? блок {int(x['blockNumber'], 16)}: {int(x['data'], 16) / 1e18:,.4f} USDT → 0x{x['topics'][2][-40:]}, tx {x['transactionHash']}")
    own, _, e3 = logs(bridge, None, total=int(float(days) * 86400 / 0.75))
    seen = {}
    for x in own:
        for a in ascii_in(x["data"]):
            seen[a] = seen.get(a, 0) + 1
    L += ["", "## События самого контракта", "", f"- Событий: {len(own)}" + (f" (ошибка части диапазона: {e3})" if e3 else ""),
          f"- Адреса Axiome/Terra в данных событий: {json.dumps(dict(list(seen.items())[:10]), ensure_ascii=False) or 'нет'}"]
    topics = {}
    for x in own:
        topics[x["topics"][0]] = topics.get(x["topics"][0], 0) + 1
    for t, n in topics.items():
        L.append(f"  - тип события {t[:18]}…: {n}")

    # сторона Axiome
    minter = smart(BSC_CW20, {"minter": {}})["minter"]
    L += ["", "## Сторона Axiome", "", f"- BSC выпускает {minter}: {json.dumps(try_(smart, minter, {'config': {}}), ensure_ascii=False)[:600]}"]
    q = urllib.parse.quote(f"wasm._contract_address='{minter}'")
    try:
        d = lcd(f"/cosmos/tx/v1beta1/txs?query={q}&order_by=ORDER_BY_DESC&pagination.limit=40")
        acts = {}
        for resp in d.get("tx_responses") or []:
            for ev in resp.get("events") or []:
                if ev.get("type") != "wasm":
                    continue
                at = {a["key"]: a["value"] for a in ev.get("attributes", [])}
                if at.get("_contract_address") != minter:
                    continue
                act = at.get("action") or at.get("method") or "?"
                acts.setdefault(act, []).append((resp.get("timestamp"), {k: v for k, v in at.items() if k not in ("_contract_address", "msg_index")}))
        L.append(f"- Всего транзакций с мостом (по поиску): {(d.get('pagination') or {}).get('total') or d.get('total')}")
        for a, lst in acts.items():
            L.append(f"  - {a}: {len(lst)} из последних 40; последние: {json.dumps(lst[:3], ensure_ascii=False)[:700]}")
    except Exception as e:  # noqa: BLE001
        L.append(f"- поиск транзакций моста: {e}")
    text = "\n".join(L) + "\n"
    if outp:
        open(outp, "w", encoding="utf-8").write(text)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
