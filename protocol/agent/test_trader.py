#!/usr/bin/env python3
"""Проверка торгового цикла без сети: `python3 test_trader.py`."""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trader  # noqa: E402

FAILS = []


def check(name, ok, info=""):
    print(("ok   " if ok else "FAIL ") + name + (f" — {info}" if info and
                                                  not ok else ""))
    if not ok:
        FAILS.append(name)


ACCOUNT, POOL, ORDERS = "axm1account", "axm1pool", "axm1orders"
BARTR, BPOOL = "axm1bartr", "axm1bpool"


class FakeLcd:
    """Пул с ценой 1 token1 = 2 token2 и заявками в словаре."""

    def __init__(self, rate=2.0, bartr=10**9):
        self.rate = rate
        self.orders = {}
        self.bartr = bartr

    def smart(self, contract, q):
        if "token1_for_token2_price" in q:
            n = int(q["token1_for_token2_price"]["token1_amount"])
            r = 5.0 if contract == BPOOL else self.rate
            return {"token2_amount": str(int(n * r))}
        if "token2_for_token1_price" in q:
            n = int(q["token2_for_token1_price"]["token2_amount"])
            return {"token1_amount": str(int(n / self.rate))}
        if "order" in q:
            oid = q["order"]["id"]
            if oid not in self.orders:
                raise trader.TraderError("order not found")
            return self.orders[oid]
        if "balance" in q:
            return {"balance": str(self.bartr)}
        raise AssertionError(q)

    def native_balance(self, address, denom):
        return 14_000_000

    def balance(self, address, asset):
        if "cw20" in asset and asset["cw20"] == BARTR:
            return self.bartr
        return 5_000_000


class FakeModel:
    def __init__(self, decision):
        self.decision = decision
        self.prompts = []

    def decide(self, prompt):
        self.prompts.append(prompt)
        return dict(self.decision)


class FakeWallet:
    def __init__(self, new_id=7):
        self.sent = []
        self.new_id = new_id

    def address(self):
        return "axm1agent"

    def send(self, msg, funds=None, contract=None):
        self.sent.append((contract, msg))
        ev = [{"type": "wasm", "attributes": [
            {"key": "_contract_address", "value": ORDERS},
            {"key": "action", "value": "place_native"},
            {"key": "order_id", "value": str(self.new_id)}]}]
        return {"txhash": "AB", "tx": {"events": ev, "tx": {"auth_info": {
            "fee": {"amount": [{"denom": "uaxm", "amount": "9100"}]}}}}}


def cfg(tmp, **kw):
    c = dict(trader.DEFAULTS)
    c.update(account=ACCOUNT, pool=POOL, orders=ORDERS,
             token1={"native": "uaxm"}, token2={"cw20": "axm1tok"},
             symbols=["AXM", "TOK"],
             state=os.path.join(tmp, "s.json"),
             journal=os.path.join(tmp, "j.jsonl"), min_move_bps=0,
             options=False)
    c.update(kw)
    return c


def journal(c):
    with open(c["journal"]) as f:
        return [json.loads(x) for x in f]


def main():
    tmp = tempfile.mkdtemp()
    lcd = FakeLcd()
    m = trader.Market(lcd, POOL)
    now = 1_000_000

    # --- разбор ответа модели
    d = trader.parse_decision('<think>{"action":"swap"}</think>```json\n'
                              '{"action":"place","amount":"5"}\n```')
    check("think отбрасывается", d == {"action": "place", "amount": "5"}, d)
    check("мусор → hold", trader.parse_decision("купи всё")["action"] == "hold")

    # --- проверка решения
    c = cfg(tmp)
    ok = trader.validate({"action": "place", "input": "token1",
                          "amount": "1000000", "min_output": "2100000"},
                         c, m, set(), now)
    check("заявка в коридоре", ok == {"place_order": {
        "pool": POOL, "input": "token1", "amount": "1000000",
        "min_output": "2100000", "expires": 0}}, ok)

    def rejected(dec, orders=()):
        try:
            trader.validate(dec, c, m, set(orders), now)
        except trader.TraderError:
            return True
        return False

    check("цена вне коридора отвергнута", rejected(
        {"action": "place", "input": "token1", "amount": "1000000",
         "min_output": "100"}))
    check("крупная сумма урезана, но цена вне коридора — отказ", rejected(
        {"action": "place", "input": "token1", "amount": "5000000",
         "min_output": "10000000"}))
    check("заявка с CW20 на входе отвергнута", rejected(
        {"action": "place", "input": "token2", "amount": "1000",
         "min_output": "500"}))
    check("чужая заявка не снимается", rejected(
        {"action": "cancel", "order_id": 3}))
    check("лишняя заявка сверх предела", rejected(
        {"action": "place", "input": "token1", "amount": "100",
         "min_output": "200"}, orders=[1, 2, 3, 4]))
    # Новый формат: размер в целых токенах, цена — наценка в процентах.
    d = {"action": "place", "input": "token1", "size": "0.5",
         "price_pct": "3"}
    ok2 = trader.validate(d, c, m, set(), now)
    check("size и price_pct считаются кодом", ok2["place_order"]["amount"]
          == "500000" and ok2["place_order"]["min_output"] == "1030000", ok2)
    d = {"action": "place", "input": "token1", "size": "5",
         "price_pct": "50"}
    ok3 = trader.validate(d, c, m, set(), now)
    check("крупный размер урезан до предела, наценка — до коридора",
          ok3["place_order"]["amount"] == "1000000" and
          ok3["place_order"]["min_output"] == "2200000" and
          "adjusted" in d, (ok3, d))
    d = {"action": "swap", "input": "token2", "size": "100"}
    ok4 = trader.validate(d, c, m, set(), now)
    check("обмен токена2 урезан до эквивалента предела",
          ok4["swap"]["amount"] == "2000000", ok4)
    sw = trader.validate({"action": "swap", "input": "token2",
                          "amount": "1000000"}, c, m, set(), now)
    check("обмен с защитой 1 %", sw["swap"]["min_output"] == "495000", sw)

    # --- dry_run: ничего не отправляется
    w = FakeWallet()
    c = cfg(tmp, dry_run=True)
    model = FakeModel({"action": "place", "input": "token1",
                       "amount": "1000000", "min_output": "2000000"})
    trader.Trader(c, lcd=lcd, model=model, wallet=w, clock=lambda: now).step()
    kinds = [r["kind"] for r in journal(c)]
    check("dry_run без отправки", not w.sent and "dry_run" in kinds, kinds)
    check("в запросе модели цена пула", "2 TOK (2000000 мин. ед.)" in
          model.prompts[0], model.prompts[0][:400])
    check("целые единицы", trader.human(651) == "0.000651" and
          trader.human(5000000) == "5" and trader.human(1500000) == "1.5")

    # --- со сделками: заявка, номер из событий, исполнение keeper'ом
    tmp2 = tempfile.mkdtemp()
    c = cfg(tmp2, dry_run=False)
    t = trader.Trader(c, lcd=lcd, model=model, wallet=w, clock=lambda: now)
    t.step()
    check("заявка ушла в сейф", w.sent and w.sent[-1][0] == ACCOUNT
          and "place_order" in w.sent[-1][1]["trade"], w.sent)
    check("номер заявки сохранён", t.orders == {POOL: {7}}, t.orders)
    check("в запросе: в паре уже предел заявок",
          "№7 — это предел" in t.prompt(), t.prompt()[-900:])
    try:
        trader.validate({"action": "place", "input": "token1", "size": "1",
                         "price_pct": "2"}, c, m, {7}, now)
        check("вторая заявка в паре отвергнута", False)
    except trader.TraderError:
        check("вторая заявка в паре отвергнута", True)
    j = journal(c)
    check("в журнале сумма заявки", any(
        r["kind"] == "placed" and r["id"] == 7 and r["amount"] == "1000000"
        for r in j), j)
    check("в журнале комиссия сделки", any(
        r["kind"] == "sent" and r.get("fee") == 9100 for r in j), j)
    check("в журнале баланс кошелька агента", any(
        r["kind"] == "wallet" and r["bal"] == 14_000_000 for r in j), j)

    lcd.orders[7] = {"amount": "1000000", "input": "token1", "kind": "limit",
                     "min_output": "2100000", "expires": now + 100,
                     "owner": ACCOUNT}
    t.model = FakeModel({"action": "hold"})
    w.sent.clear()
    t.step()
    check("рано: не исполняется", not w.sent, w.sent)
    lcd.rate = 2.2
    t.step()
    check("цена дошла: execute_order", w.sent and w.sent[0][1] == {
        "trade": {"execute_order": {"pool": POOL, "id": 7}}}, w.sent)
    del lcd.orders[7]
    lcd.rate = 2.0
    t.orders[POOL].add(7)
    w.sent.clear()
    t.step()
    check("исчезнувшая заявка забыта", 7 not in t.orders[POOL] and not w.sent)

    lcd.orders[8] = dict(lcd.orders.get(8) or {
        "amount": "1", "input": "token1", "kind": "limit",
        "min_output": "999999", "expires": now - 1, "owner": ACCOUNT})
    t.orders[POOL].add(8)
    t.step()
    check("просроченная снимается", {"trade": {"cancel_order": {
        "pool": POOL, "id": 8}}} in [x[1] for x in w.sent], w.sent)

    # --- несколько пар: одно решение модели, своя пара в ответе
    POOL2, ORDERS2 = "axm1pool2", "axm1orders2"
    tmp3 = tempfile.mkdtemp()
    c = cfg(tmp3, dry_run=False, pairs=[
        {"name": "AXM/TOK", "pool": POOL, "orders": ORDERS,
         "token1": {"native": "uaxm"}, "token2": {"cw20": "axm1tok"},
         "symbols": ["AXM", "TOK"]},
        {"name": "AXM/BSC", "pool": POOL2, "orders": ORDERS2,
         "token1": {"native": "uaxm"}, "token2": {"cw20": "axm1bsc"},
         "symbols": ["AXM", "BSC"]}])
    for k in ("pool", "orders", "token1", "token2", "symbols"):
        c.pop(k)
    w2 = FakeWallet(new_id=3)
    model2 = FakeModel({"action": "swap", "pair": "AXM/BSC",
                        "input": "token1", "amount": "1000000"})
    t2 = trader.Trader(c, lcd=lcd, model=model2, wallet=w2,
                       clock=lambda: now)
    t2.step()
    pr = model2.prompts[0]
    check("в запросе обе пары", "Пара AXM/TOK" in pr and "Пара AXM/BSC" in pr,
          pr[:300])
    check("решение ушло в свою пару", w2.sent and
          w2.sent[-1][1]["trade"]["swap"]["pool"] == POOL2, w2.sent)
    model2.decision = {"action": "swap", "pair": "AXM/ETH",
                       "input": "token1", "amount": "1000"}
    w2.sent.clear()
    t2.step()
    check("чужая пара отвергнута", not w2.sent and any(
        r["kind"] == "rejected" for r in journal(c)))
    model2.decision = {"action": "swap", "input": "token1", "amount": "1000"}
    w2.sent.clear()
    t2.step()
    check("без имени пары при двух парах — отказ", not w2.sent)
    with open(c["state"], "w") as f:
        json.dump({"orders": [5]}, f)
    c1 = cfg(tmp3)
    c1["state"] = c["state"]
    t3 = trader.Trader(c1, lcd=lcd, model=model2, wallet=w2,
                       clock=lambda: now)
    check("старое состояние одной пары читается", t3.orders == {POOL: {5}},
          t3.orders)

    # --- очередь пар: по одной за круг, все по кругу
    c["pairs_per_round"] = 1
    t4 = trader.Trader(c, lcd=lcd, model=FakeModel({"action": "hold"}),
                       wallet=w2, clock=lambda: now)
    t4.orders = {POOL: set(), POOL2: set()}
    seen = []
    for _ in range(2):
        t4.step()
        seen.append([n for n in ("Пара AXM/TOK", "Пара AXM/BSC")
                     if n in t4.model.prompts[-1]])
    check("пары по очереди", seen == [["Пара AXM/TOK"], ["Пара AXM/BSC"]],
          seen)
    t4.orders[POOL2].add(9)
    lcd.orders[9] = {"amount": "1", "input": "token1", "kind": "limit",
                     "min_output": "999999", "expires": now + 999,
                     "owner": ACCOUNT}
    t4.cursor = 0
    t4.step()
    check("пара с заявкой видна всегда", "Пара AXM/BSC" in
          t4.model.prompts[-1] and "Пара AXM/TOK" in t4.model.prompts[-1])
    t4.model = FakeModel({"action": "swap", "pair": "AXM/TOK",
                          "input": "token1", "amount": "1000"})
    t4.cursor = 1
    t4.orders[POOL2].clear()
    w2.sent.clear()
    t4.step()
    check("решение по непоказанной паре отвергнуто", not w2.sent, w2.sent)

    # --- длинный запрос урезается до предела, а не уходит в модель
    c["pairs_per_round"] = 0
    c["max_prompt_chars"] = 1700
    t5 = trader.Trader(c, lcd=lcd, model=FakeModel({"action": "hold"}),
                       wallet=w2, clock=lambda: now)
    t5.orders = {POOL: set(), POOL2: set()}
    t5.step()
    pr = t5.model.prompts[-1]
    check("запрос урезан до предела", len(pr) <= 1700 and
          pr.count("Пара AXM/") == 1, (len(pr), pr.count("Пара AXM/")))
    c["max_prompt_chars"] = 100
    t5.model.prompts.clear()
    t5.step()
    check("слишком длинный запрос не задаётся", not t5.model.prompts)
    c["max_prompt_chars"] = 3500

    # --- срок заявки ведёт цикл: старше order_expiry — снятие
    lcd.orders[21] = {"amount": "1", "input": "token1", "kind": "limit",
                      "min_output": "999999", "expires": 0, "owner": ACCOUNT}
    mk = trader.Market(lcd, POOL)
    cc = cfg(tmp, order_expiry=3600)
    msgs, _ = trader.keeper_actions(lcd, mk, cc, {21}, now, {21: now - 100})
    check("свежая заявка без срока не снимается", msgs == [], msgs)
    msgs, _ = trader.keeper_actions(lcd, mk, cc, {21}, now, {21: now - 4000})
    check("заявка старше order_expiry снимается", msgs == [{"cancel_order": {
        "pool": POOL, "id": 21}}], msgs)

    # --- BARTR на инференс
    lcd.bartr = 10
    c = cfg(tmp2, bartr={"token": BARTR, "pool": BPOOL, "min": "1000000",
                         "buy_axm": "200000"})
    msg = trader.topup_bartr(lcd, c)
    check("докупка BARTR", msg == {"swap": {
        "pool": BPOOL, "input": "token1", "amount": "200000",
        "min_output": "990000"}}, msg)
    lcd.bartr = 10**9
    check("BARTR хватает — не докупаем", trader.topup_bartr(lcd, c) is None)

    # --- номер заявки из событий: чужой контракт не считается
    res = {"tx": {"events": [{"type": "wasm", "attributes": [
        {"key": "_contract_address", "value": "axm1other"},
        {"key": "order_id", "value": "5"}]}]}}
    check("чужое событие не номер", trader.order_ids_from_tx(res, ORDERS) == [])

    # --- окно модели и круглосуточное исполнение
    check("окно модели", trader.in_hours("15:55-16:55", 16 * 3600)
          and not trader.in_hours("15:55-16:55", 17 * 3600)
          and trader.in_hours("23:00-01:00", 30 * 60)
          and trader.in_hours(None, 0))
    tmp3 = tempfile.mkdtemp()
    c3 = cfg(tmp3, dry_run=False, model_hours="10:00-11:00",
             price_every=600)
    m3 = FakeModel({"action": "hold"})
    w3 = FakeWallet()
    clock = [86400 * 3 + 12 * 3600]          # 12:00 UTC — вне окна
    t3 = trader.Trader(c3, lcd=lcd, model=m3, wallet=w3,
                       clock=lambda: clock[0])
    t3.orders[POOL].add(9)
    t3.placed[9] = clock[0]
    lcd.orders[9] = {"amount": "1000000", "input": "token1", "kind": "limit",
                     "min_output": "1900000", "expires": 0, "owner": ACCOUNT}
    t3.step()
    check("вне окна: модель не спрошена", not m3.prompts, m3.prompts)
    check("вне окна: своя заявка исполнена", w3.sent and w3.sent[0][1] == {
        "trade": {"execute_order": {"pool": POOL, "id": 9}}}, w3.sent)
    check("вне окна: цена записана", len(t3.prices.get("AXM/TOK", [])) == 1,
          t3.prices)
    del lcd.orders[9]
    # сутки истории: цена не менялась → модель видит, что пул мёртв
    for i in range(20):                      # до 08:00 следующего дня
        clock[0] += 3600
        t3.step()
    clock[0] = 86400 * 4 + 10 * 3600 + 60   # окно
    t3.step()
    check("в окне: модель спрошена", len(m3.prompts) == 1)
    check("в запросе: цена не менялась сутки",
          "цена не менялась ни разу" in m3.prompts[-1], m3.prompts[-1][:600])
    # то же без сдвига цены: второй вопрос не задаётся
    t3.cfg["min_move_bps"] = 10
    clock[0] += 60
    t3.step()
    check("цена не сдвинулась: вопрос не задан", len(m3.prompts) == 1
          and journal(c3)[-1]["kind"] == "skip", journal(c3)[-1])
    lcd.rate = 2.1
    clock[0] += 60
    t3.step()
    check("цена сдвинулась: вопрос задан", len(m3.prompts) == 2)
    check("в запросе: сдвиг цены", "+5.00 %" in m3.prompts[-1],
          m3.prompts[-1][:600])
    lcd.rate = 2.0
    check("сдвиг цены: нет истории — нет строки",
          trader.price_change([], 0, 1) is None)

    # --- видеокарты по сигналу: сигнал будильнику и файл «узлы готовы»
    tmp5 = tempfile.mkdtemp()
    sig_path = os.path.join(tmp5, "signal.json")
    gate = os.path.join(tmp5, "nodes-ready")
    c5 = cfg(tmp5, options=True, min_move_bps=10, signal_file=sig_path,
             model_gate=gate, model_gate_max_age=3600)
    m5 = FakeModel({"action": "hold"})
    clk5 = [86400 * 20]
    t5 = trader.Trader(c5, lcd=lcd, model=m5, clock=lambda: clk5[0])

    def signal():
        with open(sig_path) as f:
            return json.load(f)
    t5.step()
    check("сигнал: узлов нет — модель не спрошена", not m5.prompts)
    s5 = signal()
    check("сигнал: пара без вопроса в сигнале",
          s5["pairs"] == ["AXM/TOK"] and s5["t"] == clk5[0], s5)
    with open(gate, "w") as f:
        f.write("1")
    clk5[0] = int(os.path.getmtime(gate)) + 60
    t5.step()
    check("сигнал: узлы готовы — модель спрошена", len(m5.prompts) == 1)
    clk5[0] += 60
    t5.step()
    check("сигнал: после вопроса сигнала нет", signal()["pairs"] == [],
          signal())
    check("сигнал: без сигнала вопрос не задан", len(m5.prompts) == 1
          and journal(c5)[-1]["kind"] == "skip", journal(c5)[-1])
    lcd.rate = 2.1
    clk5[0] += 60
    t5.step()
    check("сигнал: цена ушла — снова сигнал и вопрос",
          len(m5.prompts) == 2, m5.prompts)
    lcd.rate = 2.2
    clk5[0] += 4000                          # файл «узлы готовы» устарел
    t5.step()
    check("сигнал: устаревшие узлы — вопрос не задан",
          len(m5.prompts) == 2 and signal()["pairs"] == ["AXM/TOK"],
          signal())
    os.remove(gate)
    check("нет файла — окно закрыто",
          not trader.gate_open(gate, clk5[0], 3600)
          and trader.gate_open(None, 0, 1))
    lcd.rate = 2.0

    # --- крупный лот: наценка не ниже min_markup_bps, и не больше, чем в сейфе
    c7 = cfg(tempfile.mkdtemp(), options=True, max_trade="5000000000",
             min_markup_bps=500)
    t7 = trader.Trader(c7, lcd=FakeLcd(), model=FakeModel({"action": "hold"}),
                       clock=lambda: 86400 * 40)
    p7 = t7.pairs[0]
    o7 = trader.trade_options([p7], {p7["name"]: {"out2": 2_000_000}}, {},
                              86400 * 40, c7, t7.orders)
    check("наценка не ниже 5 %",
          o7 and all(float(o["price_pct"]) >= 5 for o in o7), o7)
    check("варианты 5 000 и 2 500 AXM",
          [o["size"] for o in o7] == ["5000", "2500"], o7)
    check("в сейфе 5 AXM — лоты 5 000/2 500 не предлагаются",
          t7.feasible(o7, 86400 * 40) == [], t7.feasible(o7, 86400 * 40))

    # --- дневной предел сейфа исчерпан: ни сигнала, ни вопроса
    tmp6 = tempfile.mkdtemp()
    sig6 = os.path.join(tmp6, "signal.json")
    gate6 = os.path.join(tmp6, "nodes-ready")
    c6 = cfg(tmp6, options=True, min_move_bps=10, signal_file=sig6,
             model_gate=gate6)
    m6 = FakeModel({"action": "hold"})
    clk6 = [86400 * 30 + 3600]
    spent = [3_000_000]

    class LimitLcd(FakeLcd):
        def smart(self, contract, q):
            if "trade_policy" in q:
                return {"limits": [["native:uaxm", {
                    "per_trade": "1000000", "daily": "3000000",
                    "day": clk6[0] // 86400, "spent": str(spent[0])}]]}
            return FakeLcd.smart(self, contract, q)
    t6 = trader.Trader(c6, lcd=LimitLcd(), model=m6, clock=lambda: clk6[0])
    with open(gate6, "w") as f:
        f.write("1")
    clk6[0] = int(os.path.getmtime(gate6)) + 60
    t6.step()
    with open(sig6) as f:
        s6 = json.load(f)
    check("предел исчерпан: сигнала нет", s6["pairs"] == [], s6)
    check("предел исчерпан: модель не спрошена", not m6.prompts)
    check("предел исчерпан: причина в журнале", any(
        "предел сейфа" in str(r.get("reason")) for r in journal(c6)))
    spent[0] = 2_500_000                     # осталось 0,5: малый вариант
    t6.asked.clear()
    clk6[0] += 60
    t6.step()
    check("остаток 0,5: предложен только вариант по силам",
          len(m6.prompts) == 1 and "продать 0.5 AXM" in m6.prompts[-1]
          and "продать 1 AXM" not in m6.prompts[-1], m6.prompts[-1][-600:])
    os.remove(gate6)

    # --- пары списком `pairs`, token1 только внутри пары (15.12: KeyError)
    tmp7 = tempfile.mkdtemp()
    c7 = cfg(tmp7, options=True, min_move_bps=10,
             signal_file=os.path.join(tmp7, "signal.json"))
    c7["pairs"] = [{k: c7.pop(k) for k in
                    ("pool", "orders", "token1", "token2", "symbols")}]
    m7 = FakeModel({"action": "hold"})
    spent[0] = 3_000_000
    t7 = trader.Trader(c7, lcd=LimitLcd(), model=m7, clock=lambda: clk6[0])
    try:
        t7.step()
        err7 = None
    except Exception as e:  # noqa: BLE001
        err7 = repr(e)
    check("пары списком: предел читается без ошибки", err7 is None and not
          any(r["kind"] == "error" for r in journal(c7)), err7)
    check("пары списком: предел исчерпан — модель не спрошена",
          not m7.prompts)

    # --- выбор модели из готовых вариантов
    tmp4 = tempfile.mkdtemp()
    c4 = cfg(tmp4, dry_run=False, options=True, order_expiry=7200)
    m4 = FakeModel({"action": "option", "id": 2, "reason": "x"})
    w4 = FakeWallet(new_id=11)
    clk = [86400 * 10]
    t4 = trader.Trader(c4, lcd=lcd, model=m4, wallet=w4,
                       clock=lambda: clk[0])
    t4.step()
    pr = m4.prompts[-1]
    check("варианты без истории: +0.5 и +1 %", "1) AXM/TOK: заявка — продать "
          "1 AXM на 0.5 %" in pr and "2) AXM/TOK: заявка — продать 0.5 AXM "
          "на 1 %" in pr and "через 2 ч" in pr, pr)
    po = w4.sent[-1][1]["trade"]["place_order"] if w4.sent else {}
    check("вариант 2 → заявка 0.5 AXM на +1 %", po.get("amount") == "500000"
          and po.get("min_output") == "1010000", po)
    check("вариант в журнале как заявка", any(
        r["kind"] == "decision" and r["decision"]["action"] == "place"
        and r["decision"]["price_pct"] == "1" for r in journal(c4)))
    # заявка на пределе → вариантов нет → модель не спрошена
    lcd.orders[11] = {"amount": "500000", "input": "token1",
                      "kind": "limit", "min_output": "9000000",
                      "expires": 0, "owner": ACCOUNT}
    n = len(m4.prompts)
    clk[0] += 60
    t4.step()
    del lcd.orders[11]
    check("заявка на пределе: вопрос не задан", len(m4.prompts) == n
          and journal(c4)[-1]["kind"] == "skip", journal(c4)[-1])
    # размах за сутки: цена доходила до 2.2 → наценки 5 % и 9 %
    t4.orders[POOL].clear()
    t4.prices["AXM/TOK"] = [[clk[0] - 20 * 3600, 2000000],
                            [clk[0] - 10 * 3600, 2200000],
                            [clk[0] - 5 * 3600, 2000000]]
    m4.decision = {"action": "option", "id": 7}
    clk[0] += 60
    t4.step()
    pr = m4.prompts[-1]
    check("варианты по размаху: +5 % и +9 %", "на 5 % дороже" in pr
          and "на 9 % дороже" in pr and "доходила до +10.00 %" in pr, pr)
    check("нет такого варианта → hold", journal(c4)[-1]["kind"] in (
        "decision", "skip") and not any(
        r["kind"] == "sent" and r.get("t") == clk[0] for r in journal(c4)))
    # пул стоит сутки → вариантов нет
    t4.prices["AXM/TOK"] = [[clk[0] - 20 * 3600, 2000000],
                            [clk[0] - 2 * 3600, 2000000]]
    n = len(m4.prompts)
    clk[0] += 60
    t4.step()
    check("пул стоит: вопрос не задан", len(m4.prompts) == n)

    # --- аренда узлов в отчёте
    import trader_report as rep0
    rr = [{"kind": "market", "pair": "AXM/AUSD", "probe": 1000000,
           "out": 800}, {"kind": "decision", "t": 0},
          {"kind": "decision", "t": 3600}, {"kind": "decision", "t": 86400},
          {"kind": "decision", "t": 86400 + 1800}]
    rt = rep0.rent(rr, 1.4)
    check("аренда: два вечера 1.25 + 0.75 ч, цена из AXM/AUSD",
          abs(rt["hours"] - 2.0) < 1e-9 and rt["axm"] == 3_500_000_000, rt)
    check("аренда не задана — нет", rep0.rent(rr, 0) is None)

    # --- итог торговли в отчёте
    import trader_report as rep
    recs = [
        {"kind": "market", "pair": "AXM/TOK", "probe": 1000000,
         "out": 2000000, "bal1": 5000000, "bal2": 0, "orders": []},
        {"kind": "wallet", "bal": 14000000},
        {"kind": "decision", "decision": {"verification": {"paid": 10485}}},
        {"kind": "placed", "id": 3, "input": "token1", "amount": "1000000"},
        {"kind": "market", "pair": "AXM/TOK", "probe": 1000000,
         "out": 2000000, "bal1": 4000000, "bal2": 0, "orders": [3]},
        # заявка исполнилась: 1 AXM → 2.1 TOK; цена в конце 1 AXM = 2 TOK
        {"kind": "market", "pair": "AXM/TOK", "probe": 1000000,
         "out": 2000000, "bal1": 4000000, "bal2": 2100000, "orders": []},
        {"kind": "wallet", "bal": 13960000},
    ]
    r = rep.pnl(recs)
    check("итог: заявка в сейфе не убыток, исполнение +0.05",
          r["start"] == 5000000 and r["end"] == 5050000
          and r["trade"] == 50000, r)
    check("итог: расходы по кошельку", r["cost"] == 40000
          and r["net"] == 10000, r)
    r2 = rep.pnl([x for x in recs if x["kind"] != "wallet"])
    check("итог без кошелька: оплата модели", r2["cost"] == 10485, r2)
    check("итог без рынка — нет", rep.pnl([]) is None)
    paid = [{"decision": {"verification": {"job_id": 1, "paid": 10485}},
             "events": []},
            {"decision": {"verification": {"job_id": 2, "paid": 15000000,
                                           "denom": "ubartr"}},
             "events": []}]
    s = rep.summary(paid)
    check("оплата в AXM и BARTR не складывается",
          s["paid"] == 10485 and s["paid_bartr"] == 15000000, s)
    old = [
        {"kind": "market", "pair": "AXM/TOK", "probe": 1000000,
         "out": 2000000, "bal1": 5000000, "bal2": 0, "orders": []},
        {"kind": "sent", "pair": "AXM/TOK", "msg": {"trade": {"place_order": {
            "input": "token1", "amount": "1000000"}}}},
        {"kind": "market", "pair": "AXM/TOK", "probe": 1000000,
         "out": 2000000, "bal1": 4000000, "bal2": 0, "orders": [2]},
    ]
    r3 = rep.pnl(old)
    check("журнал без placed: заявка остаётся в сейфе",
          r3["end"] == 5000000 and r3["trade"] == 0, r3)

    # --- аренда по факту из лога сторожа
    slog = os.path.join(tmp, "storozh.log")
    with open(slog, "w", encoding="utf-8") as f:
        f.write("2026-12-14 09:00:06 [сторож] ▶️ Поднялась node1 (1), $0.3/ч\n"
                "2026-12-14 09:40:04 [сторож] ⏹ Уничтожена node2 (2), "
                "работала 0.7 ч, ≈$0.33\n"
                "2026-12-14 09:40:05 [сторож] ⏹ Уничтожена node1 (3), "
                "работала 0.5 ч, ≈$0.20\n"
                "2026-12-13 17:00:00 [сторож] ⏹ Уничтожена node1 (4), "
                "работала 1.0 ч, ≈$0.40\n")
    h, usd = rep.storozh_rent(slog, "2026-12-14")
    check("аренда по логу сторожа", abs(h - 1.2) < 1e-9
          and abs(usd - 0.53) < 1e-9, (h, usd))
    rr = rep.rent([], 0, h, 0.5, usd)
    check("аренда: сумма по факту, а не часы × цену",
          abs(rr["usd"] - 0.53) < 1e-9 and rr["axm"] == 1060000, rr)

    # --- обратный выкуп: продажа исполнена → токен2 обратно в AXM с прибылью
    tmp8 = tempfile.mkdtemp()
    c8 = cfg(tmp8, dry_run=False, buyback=True, buyback_profit_bps=100,
             model_gate=os.path.join(tmp8, "нет-узлов"))
    lcd8 = FakeLcd(rate=2.2)
    w8 = FakeWallet()
    m8 = FakeModel({"action": "hold"})
    clk8 = [86400 * 40]
    t8 = trader.Trader(c8, lcd=lcd8, model=m8, wallet=w8,
                       clock=lambda: clk8[0])
    lcd8.orders[21] = {"amount": "1000000", "input": "token1",
                       "kind": "limit", "min_output": "2100000",
                       "expires": 0, "owner": ACCOUNT}
    t8.orders[POOL].add(21)
    t8.placed[21] = clk8[0] - 3600
    t8.step()
    sent8 = [m for _, m in w8.sent]
    check("выкуп: заявка исполнена циклом",
          {"trade": {"execute_order": {"pool": POOL, "id": 21}}} in sent8,
          sent8)
    check("выкуп: нога открыта по котировке исполнения",
          t8.legs == [{"pair": "AXM/TOK", "sold": 1000000, "got": 2200000,
                       "t": clk8[0], "id": 21}], t8.legs)
    check("выкуп: пока пул даёт меньше цели — обмена нет",
          not any("swap" in m["trade"] for m in sent8), sent8)
    check("выкуп: модель не спрошена", not m8.prompts)
    del lcd8.orders[21]
    t9 = trader.Trader(c8, lcd=lcd8, model=m8, wallet=w8,
                       clock=lambda: clk8[0])
    check("выкуп: нога пережила перезапуск", t9.legs == t8.legs, t9.legs)
    lcd8.rate = 2.1                         # AXM подешевел: 2.2 → 1.047 AXM
    clk8[0] += 300
    t9.step()
    sw = [m["trade"]["swap"] for _, m in w8.sent if "swap" in m["trade"]]
    check("выкуп: токен2 → AXM с min_output = проданное + 1 %",
          sw == [{"pool": POOL, "input": "token2", "amount": "2200000",
                  "min_output": "1010000"}], sw)
    check("выкуп: нога закрыта и записана",
          t9.legs == [] and any(r["kind"] == "buyback"
                                and r["profit_min"] == 10000
                                for r in journal(c8)), t9.legs)
    n8 = len(w8.sent)
    clk8[0] += 300
    t9.step()
    check("выкуп: повторного обмена нет", len(w8.sent) == n8,
          w8.sent[n8:])
    # выключен — ноги не открываются
    tmp10 = tempfile.mkdtemp()
    c10 = cfg(tmp10, dry_run=False, model_gate=os.path.join(tmp10, "x"))
    lcd10 = FakeLcd(rate=2.2)
    t10 = trader.Trader(c10, lcd=lcd10, model=m8, wallet=FakeWallet(),
                        clock=lambda: clk8[0])
    lcd10.orders[22] = dict(lcd8.orders.get(21) or {
        "amount": "1000000", "input": "token1", "kind": "limit",
        "min_output": "2100000", "expires": 0, "owner": ACCOUNT})
    t10.orders[POOL].add(22)
    t10.step()
    check("выкуп выключен: ноги нет", t10.legs == [], t10.legs)

    # --- настройки
    p = os.path.join(tmp, "cfg.json")
    with open(p, "w") as f:
        json.dump({"account": ACCOUNT, "pool": POOL, "orders": ORDERS,
                   "token1": {"native": "uaxm"},
                   "token2": {"cw20": "x"}, "dry_run": False}, f)
    try:
        trader.load_config(p)
        check("сделки без ключа запрещены", False)
    except trader.TraderError:
        check("сделки без ключа запрещены", True)

    print(f"\n{'ВСЁ ПРОШЛО' if not FAILS else 'ПРОВАЛЫ: ' + ', '.join(FAILS)}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
