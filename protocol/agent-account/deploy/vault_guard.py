#!/usr/bin/env python3
"""Увести права владельца арбитражного сейфа с сервера.

Было: кошелёк агента (ключ на сервере) — владелец сейфа и может вывести всё.
Станет: владелец — кошелёк вне сервера, а кошелёк агента — рабочий ключ
(`set_runtime`). Белый список пар у сейфа снимается: без него рабочему ключу
остаются только круги (`route`), а круг с убытком контракт откатывает. С
парами вор мог бы обменивать AXM по любому курсу (`min_output: 1`) и
забирать разницу в пуле.

Трейдеру пары нужны, поэтому он переезжает в отдельный сейф с ограниченной
суммой; оттуда же бот берёт газ (`gas_topup_from`).

  python3 vault_guard.py status
  python3 vault_guard.py check  [--trader 5300]   # симуляция, ничего не шлёт
  python3 vault_guard.py move   [--trader 5300]   # спросит «да», одна сделка
  (новый владелец подписывает set_runtime в телефоне)
  python3 vault_guard.py finish                   # проверить права, пустить ботов

Всё, что делает move в сети, идёт одной сделкой: либо проходит целиком,
либо ничего не меняется.
"""
import argparse
import base64
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal

for d in ("/root/trader-live/daemon",
          os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "daemon")):
    if os.path.isfile(os.path.join(d, "wallet.py")):
        sys.path.insert(0, d)
        break
import wallet  # noqa: E402

REST = os.environ.get("REST", "http://127.0.0.1:1317")
CHAIN = "axiome-3"
KEY = "/opt/vi-agent/data/agent.key"
AGENT = "axm1j25h7ee8xzh2xjfstlwe0v75eaqyg2znjj82zk"
VAULT = "axm1642d97cffhw5ch2f28cu06hgr7pyzcpp567mwtmyzu300r9fpwastg9qwp"
TRADER = "axm1umz4g0zaq4atx64ufp27c33fchn5dkja48sp4jymxusq3jmga0tspcy7tg"
COLLECTION = "axm157h8hyl5hn9r3rpg0yunkekp5pcdwpucdr84k640upeupa24kjrqkmu074"
OWNER = "axm1a7j79u2393p0hc7pds95rwz2tj9argxf5z8ul2"
PRICE = Decimal("1.5")
ARB_CFG = "/root/arb-live/arb.json"
ARB_BOT = "/root/arb-live/agent/arb_bot.py"
TRADER_CFGS = ["/root/trader-live/trader-own.json", "/root/trader-live/trader-trickle.json"]
ROUTE_BOTS = ["vi-arb", "vi-lane"]


def http(path, body=None):
    req = urllib.request.Request(
        REST + path, data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def smart(c, q):
    b = base64.urlsafe_b64encode(json.dumps(q).encode()).decode()
    d = http(f"/cosmwasm/wasm/v1/contract/{c}/smart/{b}")
    if "data" not in d:
        raise SystemExit(f"ОТКАЗ: {c[:12]}… не ответил на {q}: {d.get('message')}")
    return d["data"]


def bal(a):
    return int(http(f"/cosmos/bank/v1beta1/balances/{a}/by_denom?denom=uaxm")["balance"]["amount"])


def axm(u):
    return f"{u / 1e6:,.2f}".replace(",", " ")


def call(contract, msg, sender=AGENT):
    return ("/cosmwasm.wasm.v1.MsgExecuteContract",
            wallet.execute_msg(sender, contract, wallet.compact(msg), ()))


def send(to, amount):
    return ("/cosmos.bank.v1beta1.MsgSend", wallet._str(1, AGENT) + wallet._str(2, to)
            + wallet._msg(3, wallet.coin("uaxm", amount)))


def my_orders(orders):
    """Открытые заявки сейфа в контракте заявок, постранично."""
    out, after = [], None
    while True:
        q = {"limit": 30}
        if after is not None:
            q["start_after"] = after
        page = smart(orders, {"orders": q})
        out += [(i, o) for i, o in page if o["owner"] == VAULT]
        if len(page) < 30:
            return out
        after = page[-1][0]


def plan(trader_uaxm):
    """Сообщения одной сделки и что они делают, по состоянию сети сейчас."""
    acc = smart(VAULT, {"account": {}})
    if acc["owner"] != AGENT:
        raise SystemExit(f"ОТКАЗ: владелец сейфа уже {acc['owner']}")
    if smart(TRADER, {"account": {}})["owner"] != AGENT:
        raise SystemExit("ОТКАЗ: сейф трейдера не принадлежит кошельку агента")
    msgs, lines, back = [], [], 0
    pairs = smart(VAULT, {"trade_policy": {}})["pairs"]
    have = {p for p, _ in smart(TRADER, {"trade_policy": {}})["pairs"]}
    if {p for p, _ in pairs} - have:
        raise SystemExit("ОТКАЗ: в сейфе трейдера нет части пар основного сейфа")
    for pool, p in pairs:
        for oid, o in my_orders(p["orders"]):
            if o["input"] != "token1":
                raise SystemExit(f"ОТКАЗ: заявка {oid} не на AXM, снимите её вручную")
            msgs.append(call(VAULT, {"trade": {"cancel_order": {"pool": pool, "id": oid}}}))
            back += int(o["amount"])
            lines.append(f"снять заявку {oid} на {axm(int(o['amount']))} AXM (вернётся в сейф)")
    for _, p in pairs:
        for t in (p["token1"], p["token2"]):
            if "cw20" in t:
                n = int(smart(t["cw20"], {"balance": {"address": VAULT}})["balance"])
                if n:
                    msgs.append(call(VAULT, {"withdraw_cw20": {"token": t["cw20"], "amount": str(n)}}))
                    msgs.append(call(t["cw20"], {"transfer": {"recipient": TRADER, "amount": str(n)}}))
                    lines.append(f"{n} ед. токена {t['cw20'][:12]}… → сейф трейдера")
    free = bal(VAULT) + back
    if not 0 < trader_uaxm < free:
        raise SystemExit(f"ОТКАЗ: в сейфе {axm(free)} AXM, трейдеру просят {axm(trader_uaxm)}")
    msgs += [call(VAULT, {"withdraw": {"amount": str(trader_uaxm)}}), send(TRADER, trader_uaxm)]
    lines.append(f"{axm(trader_uaxm)} AXM → сейф трейдера {TRADER}")
    for pool, _ in pairs:
        msgs.append(call(VAULT, {"trade": {"remove_pair": {"pool": pool}}}))
    lines.append(f"снять с основного сейфа все пары ({len(pairs)}): останутся только круги")
    msgs.append(call(COLLECTION, {"transfer_nft": {"recipient": OWNER, "token_id": VAULT}}))
    lines.append(f"права на основной сейф ({axm(free - trader_uaxm)} AXM) → {OWNER}")
    return msgs, lines


def signer():
    with open(KEY) as f:
        w = wallet.Wallet(VAULT, bytes.fromhex(f.read().strip()), rest=REST,
                          chain_id=CHAIN, gas_prices=f"{PRICE}uaxm", wait=600)
    if w.address() != AGENT:
        raise SystemExit(f"ОТКАЗ: ключ даёт {w.address()}, а нужен {AGENT}")
    return w


def simulate(msgs):
    """(газ, "") или (None, текст отказа). Ключ не нужен."""
    acc = http(f"/cosmos/auth/v1beta1/accounts/{AGENT}")["account"]
    info = wallet.auth_info(b"", int(acc["sequence"]), 0, [], with_key=False)
    raw = wallet.tx_raw(wallet.tx_body(msgs), info, b"")
    d = http("/cosmos/tx/v1beta1/simulate", {"tx_bytes": base64.b64encode(raw).decode()})
    if "gas_info" not in d:
        return None, str(d.get("message"))[:400]
    return int(d["gas_info"]["gas_used"]), ""


def gas_or_exit(msgs):
    used, why = simulate(msgs)
    if used is None:
        raise SystemExit(f"ОТКАЗ симуляции: {why}")
    return int(used * 1.3)


def systemctl(*a):
    subprocess.run(["systemctl", *a], check=True)


def switch_configs():
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    for f in TRADER_CFGS:
        if os.path.exists(f):
            shutil.copy2(f, f"{f}.bak-{ts}")
            with open(f) as h:
                s = h.read()
            with open(f, "w") as h:
                h.write(s.replace(VAULT, TRADER))
    shutil.copy2(ARB_CFG, f"{ARB_CFG}.bak-{ts}")
    with open(ARB_CFG) as h:
        cfg = json.load(h)
    cfg["gas_topup_from"] = TRADER
    with open(ARB_CFG, "w") as h:
        json.dump(cfg, h, ensure_ascii=False, indent=2)
    print(f"настройки изменены, прежние рядом: *.bak-{ts}")


def step_status(a):
    acc = smart(VAULT, {"account": {}})
    print(f"основной сейф: {axm(bal(VAULT))} AXM, владелец {acc['owner']}")
    print(f"  рабочий ключ: {acc['runtime']}")
    print(f"  пар в белом списке: {len(smart(VAULT, {'trade_policy': {}})['pairs'])}")
    print(f"сейф трейдера: {axm(bal(TRADER))} AXM")
    print(f"кошелёк агента: {axm(bal(AGENT))} AXM")


def step_check(a):
    msgs, lines = plan(int(Decimal(a.trader) * 1_000_000))
    print("\n".join(f"  {i}. {x}" for i, x in enumerate(lines, 1)))
    gas = gas_or_exit(msgs)
    print(f"симуляция прошла: одна сделка, комиссия около {axm(float(gas * PRICE))} AXM. "
          "НЕ отправлено")


def step_move(a):
    if "gas_topup_from" not in open(ARB_BOT).read():
        raise SystemExit("ОТКАЗ: сначала поставьте новый arb_bot.py (gas_topup_from)")
    step_check(a)
    if input("Передать права? Вернуть их сможет только новый владелец. [да/нет] ").strip().lower() != "да":
        print("ничего не изменено")
        return
    w = signer()
    systemctl("stop", *ROUTE_BOTS, "vi-trader")
    try:
        time.sleep(15)                  # последняя сделка ботов — в блок
        # Номер сделки — до чтения заявок: если lcd-failover поднимет
        # трейдера и тот что-то отправит, наша сделка не пройдёт целиком.
        number, seq = w.account()
        msgs, _ = plan(int(Decimal(a.trader) * 1_000_000))
        gas = gas_or_exit(msgs)
        body = wallet.tx_body(msgs)
        info = wallet.auth_info(w.pub, seq, gas, [("uaxm", math.ceil(gas * PRICE))])
        digest = hashlib.sha256(wallet.sign_doc(body, info, CHAIN, number)).digest()
        h = w._broadcast(wallet.tx_raw(body, info, wallet.sign.sign_digest(w.key, digest)))
        print("отправлено:", h)
        w.wait_tx(h)
    except BaseException as e:
        if smart(VAULT, {"account": {}})["owner"] == AGENT:
            print(f"Права пока у кошелька агента: {e}\nБоты остановлены. Проверьте сделку, если она "
                  "отправлена; не прошла — systemctl start vi-arb vi-lane vi-trader")
            raise
        print("ответ сети потерян, но права уже переданы")
    switch_configs()
    systemctl("restart", "vi-trader")
    print("Готово: трейдер работает в своём сейфе. Круги ждут подписи set_runtime "
          "в телефоне, потом: python3 vault_guard.py finish")


def step_finish(a):
    acc = smart(VAULT, {"account": {}})
    rt = acc["runtime"] or {}
    if acc["owner"] != OWNER:
        raise SystemExit(f"ОТКАЗ: владелец сейфа {acc['owner']}, а не {OWNER}")
    if rt.get("address") != AGENT or rt.get("expires_at", 0) <= time.time():
        raise SystemExit("ОТКАЗ: рабочий ключ ещё не назначен — подпишите set_runtime в телефоне")
    used, why = simulate([call(VAULT, {"withdraw": {"amount": "1"}})])
    if used is not None or "owner required" not in why:
        raise SystemExit(f"ОТКАЗ: ждал запрета на вывод, а получил: {why or 'вывод разрешён'}")
    print("вывод из сейфа ключом сервера запрещён: проверено симуляцией")
    if not a.no_start:
        systemctl("restart", *ROUTE_BOTS)
        print("боты кругов запущены")
    print("рабочий ключ действует до", time.strftime("%d.%m.%Y", time.gmtime(rt["expires_at"])))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=["status", "check", "move", "finish"])
    ap.add_argument("--trader", default="5300", help="сколько AXM отдать сейфу трейдера")
    ap.add_argument("--no-start", action="store_true", help="finish: не запускать ботов")
    a = ap.parse_args()
    {"status": step_status, "check": step_check, "move": step_move, "finish": step_finish}[a.step](a)


if __name__ == "__main__":
    main()
