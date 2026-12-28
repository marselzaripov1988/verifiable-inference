#!/usr/bin/env python3
"""Перевести расчёт реестра на BARTR (или обратно на AXM) ключом админа.

    python switch_settlement.py                          # только проверки, ключ не нужен
    python switch_settlement.py --key-file admin.key     # ещё и симуляция сделки
    python switch_settlement.py --key-file admin.key --send
    python switch_settlement.py --to axm --fee-bps 485 --key-file admin.key --send   # назад

Без --send ничего не отправляется. Ключ читается из файла (строка
privkey_hex=… или 64 hex) и нигде не печатается.

Почему нужны проверки. Цена задания записана числом без единицы, а
выплаты и возвраты идут в той единице, что стоит в настройках СЕЙЧАС.
Задание, оплаченное в AXM и не закрытое до переключения, вернётся или
выплатится токенами BARTR, которых за него никто не вносил, — то есть из
залогов узлов. Поэтому при незакрытых заданиях скрипт отказывается.
Контракт этого не проверяет: он следит только за единицей залога.
"""
import argparse
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "daemon"))
import chain   # noqa: E402
import wallet  # noqa: E402

REGISTRY = "axm1fe5dsxm3vcnwjkvlgjk9mkvqnl6ggpay3y3r94hls7g3hz4s68tqcp547r"
BARTR = "axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz"
UNITS = {"bartr": {"cw20": BARTR}, "axm": {"native": "uaxm"}}


def read_key(path):
    with open(path, encoding="utf-8") as f:
        m = re.search(r"^(?:privkey_hex=)?([0-9a-fA-F]{64})\s*$", f.read(),
                      re.M)
    if not m:
        raise SystemExit(f"в {path} нет ключа: ни privkey_hex=…, ни 64 hex")
    return bytes.fromhex(m[1])


def unsettled(rest, contract, chainmod=chain):
    """Задания, которые ещё не закрыты: [(номер, состояние, заказчик)]."""
    out, last = [], None
    while True:
        jobs, border = chainmod.jobs_page(rest, contract, last, 50)
        if not jobs:
            return out
        for e in jobs:
            j = e["job"]
            if str(j["state"]).lower() != "settled":
                out.append((e["job_id"], j["state"], j["client"]))
        last = jobs[-1]["job_id"]
        if last + 1 >= border:
            return out


def message(to, fee_bps):
    return {"update_config": {"settlement": UNITS[to],
                              "verifier_fee_bps": fee_bps}}


def blockers(rest, contract, chainmod=chain):
    """Незакрытые задания строками. Пусто — переключать можно."""
    return [f"задание {n}: {st}, заказчик {who}"
            for n, st, who in unsettled(rest, contract, chainmod)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--contract", default=REGISTRY)
    ap.add_argument("--to", choices=sorted(UNITS), default="bartr")
    ap.add_argument("--fee-bps", type=int, default=2500,
                    help="доля проверяющих сверх цены, 2500 = 25%%")
    ap.add_argument("--key-file")
    ap.add_argument("--rest", default="https://axm-lcd.trickle.pro")
    ap.add_argument("--chain-id", default="axiome-3")
    ap.add_argument("--gas-prices", default="1.5uaxm")
    ap.add_argument("--send", action="store_true")
    a = ap.parse_args()
    if not 0 <= a.fee_bps <= 10000:
        raise SystemExit("--fee-bps: от 0 до 10000")
    if a.send and not a.key_file:
        raise SystemExit("--send требует --key-file")

    cfg = chain.query_smart(a.rest, a.contract, {"config": {}})
    want = UNITS[a.to]
    print(f"реестр {a.contract}\n"
          f"  расчёт: {chain.settlement_label(cfg['settlement'])} → "
          f"{chain.settlement_label(want)}\n"
          f"  доля проверяющих: {cfg['verifier_fee_bps']} → {a.fee_bps} б.п.\n"
          f"  админ: {cfg['admin']}")
    if cfg["settlement"] == want and cfg["verifier_fee_bps"] == a.fee_bps:
        print("уже так — делать нечего")
        return 0
    if cfg["settlement"] != want:
        bad = blockers(a.rest, a.contract)
        if bad:
            print("\nОТКАЗ: есть незакрытые задания, их нужно сначала закрыть "
                  "(невзятые отменяет заказчик, cancel_job):")
            for b in bad:
                print("  " + b)
            return 1
        print("незакрытых заданий нет")
    msg = message(a.to, a.fee_bps)
    print(f"сообщение: {wallet.compact(msg).decode()}")
    if not a.key_file:
        return 0
    w = wallet.Wallet(a.contract, read_key(a.key_file), rest=a.rest,
                      chain_id=a.chain_id, gas_prices=a.gas_prices, wait=600)
    if w.address() != cfg["admin"]:
        raise SystemExit(f"ключ даёт адрес {w.address()}, а это не админ")
    print(f"симуляция прошла, газ {w.simulate(msg)}")
    if not a.send:
        print("без --send сделка НЕ отправлена")
        return 0
    res = w.send(msg)
    now = chain.query_smart(a.rest, a.contract, {"config": {}})
    print(f"сделка {res['txhash']}; расчёт теперь "
          f"{chain.settlement_label(now['settlement'])}, доля "
          f"{now['verifier_fee_bps']}")
    # Между проверкой и блоком задание мог поставить кто угодно.
    late = blockers(a.rest, a.contract)
    if late:
        print("ВНИМАНИЕ: пока сделка шла в блок, появились задания. "
              "Проверьте, чем они оплачены:")
        for b in late:
            print("  " + b)
    return 0


if __name__ == "__main__":
    sys.exit(main())
