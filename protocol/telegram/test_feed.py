#!/usr/bin/env python3
"""Проверка ленты без сети: `python3 test_feed.py`."""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feed  # noqa: E402

FAILS = []


def check(name, ok, info=""):
    print(("ok   " if ok else "FAIL ") + name + (f" — {info}" if info and
                                                  not ok else ""))
    if not ok:
        FAILS.append(name)


class Box:
    def __init__(self):
        self.out = []

    def send(self, text):
        self.out.append(text)


def write(path, recs, partial=None):
    with open(path, "a") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        if partial:
            f.write(partial)


def main():
    os.environ["FEED_TX_URL"] = ""
    tmp = tempfile.mkdtemp()
    tj, aj = os.path.join(tmp, "t.jsonl"), os.path.join(tmp, "a.jsonl")
    write(tj, [{"t": 1, "kind": "market", "pair": "AXM/AUSD"}])
    write(aj, [])
    journals = {"trader": tj, "arb": aj}
    state, box = {}, Box()

    # первый проход без истории: только запомнить конец
    n = feed.run_once(journals, state, box, pause=0)
    check("первый проход: старое не публикуется", n == 0 and state["trader"]
          == os.path.getsize(tj), state)

    write(tj, [
        {"t": 2, "kind": "decision", "decision": {
            "action": "place", "pair": "AXM/AUSD", "size": "5000",
            "price_pct": "5", "reason": "объём",
            "verification": {"job_id": 47, "verdict": "ok"}}},
        {"t": 3, "kind": "placed", "pair": "AXM/AUSD", "id": 12,
         "input": "token1", "amount": "5000000000"},
        {"t": 4, "kind": "skip", "reason": "служебное"},
        {"t": 5, "kind": "sent", "pair": "AXM/AUSD", "why": "keeper",
         "msg": {"trade": {"execute_order": {"pool": "p", "id": 12}}},
         "txhash": "AB12"},
        {"t": 6, "kind": "buyback", "pair": "AXM/AUSD", "sold": 5000000000,
         "back_min": 5100000000, "profit_min": 100000000,
         "spent2": "4130000"},
        {"t": 6, "kind": "decision", "decision": {
            "action": "hold", "reason": "модель недоступна: timed out"}},
    ], partial='{"t": 7, "kind": "leg_')
    write(aj, [
        {"t": 2, "kind": "sent", "route": "AXM→BSC→AUSD→AXM", "hops": 3,
         "amount": 195000000, "gross": 3850000, "fee": 2630000,
         "txhash": "CD34"},
        {"t": 3, "kind": "dry_run", "route": "x"},
        {"t": 4, "kind": "decision", "options": [
            {"id": 1, "route": "AXM→BSC→LSTB→AXM", "amount": 5000000,
             "net": 270000}],
         "decision": {"action": "route", "id": 1, "reason": "глубина"},
         "verification": {"job_id": 46}},
    ])
    n = feed.run_once(journals, state, box, pause=0)
    text = "\n=====\n".join(box.out)
    check("опубликовано 6 сообщений", n == 6, text)
    check("решение модели с наценкой и заданием",
          "продать 5000 AXM в паре AXM/AUSD на 5% дороже" in text
          and "задание №47" in text, text)
    check("заявка без цены", "Заявка №12 поставлена: AXM/AUSD, 5 000 AXM"
          in text and "пока она открыта" in text, text)
    check("hold не публикуется", "ждать" not in text, text)
    check("исполнение со сделкой", "Заявка №12 исполнена" in text
          and "AB12" in text, text)
    check("выкуп с прибылью", "Прибыль от +100 AXM" in text
          and "за 4.13 AUSD" in text, text)
    check("круг с чистыми", "AXM→BSC→AUSD→AXM" in text
          and "чистыми +1.22 AXM" in text, text)
    check("выбор связки моделью", "Агент выбрал связку: AXM→BSC→LSTB→AXM"
          in text and "задание №46" in text, text)
    check("служебное не публикуется", "служебное" not in text
          and "dry_run" not in text, text)

    # недописанная строка ждёт
    box.out.clear()
    with open(tj, "a") as f:
        f.write('open", "pair": "AXM/AUSD", "sold": 5000000000, '
                '"got": 4130000}\n')
    n = feed.run_once(journals, state, box, pause=0)
    check("недописанная строка дождалась конца", n == 1
          and "Продано 5 000 AXM, получено 4.13 AUSD" in box.out[0],
          box.out)

    # повтор прохода — ничего нового
    n = feed.run_once(journals, state, box, pause=0)
    check("без новых записей — тишина", n == 0)

    # журнал начат заново (стал короче)
    open(aj, "w").close()
    write(aj, [{"t": 9, "kind": "failed", "error": "min_return"}])
    box.out.clear()
    n = feed.run_once(journals, state, box, pause=0)
    check("журнал начат заново — читается с начала", n == 1
          and "min_return" in box.out[0], box.out)

    # сбой Telegram посреди пакета: отправленное не повторяется
    class Flaky:
        def __init__(self, fail_at):
            self.out, self.n, self.fail_at = [], 0, fail_at

        def send(self, text):
            self.n += 1
            if self.n == self.fail_at:
                raise OSError("сеть")
            self.out.append(text)

    write(aj, [{"t": 10, "kind": "failed", "error": f"e{i}"}
               for i in range(3)])
    fl = Flaky(2)
    saved = []
    try:
        feed.run_once(journals, state, fl, pause=0,
                      save=lambda st: saved.append(dict(st)))
    except OSError:
        pass
    fl2 = Box()
    feed.run_once(journals, state, fl2, pause=0)
    check("сбой посреди пакета: без дублей", [x[-2:] for x in fl.out] ==
          ["e0"] and [x[-2:] for x in fl2.out] == ["e1", "e2"],
          (fl.out, fl2.out))
    check("позиция сохраняется после каждой записи", len(saved) >= 1)

    # 400 от Telegram: запись пропущена, журнал не встаёт
    import urllib.error

    class Reject:
        def __init__(self):
            self.out = []

        def send(self, text):
            if "плохо" in text:
                raise urllib.error.HTTPError("u", 400, "Bad Request", {}, None)
            self.out.append(text)

    write(aj, [{"t": 11, "kind": "failed", "error": "плохо"},
               {"t": 12, "kind": "failed", "error": "хорошо"}])
    rj = Reject()
    feed.run_once(journals, state, rj, pause=0)
    n = feed.run_once(journals, state, rj, pause=0)
    check("400: запись пропущена, следующая ушла, без повторов",
          len(rj.out) == 1 and "хорошо" in rj.out[0] and n == 0, rj.out)

    # длинный текст обрезается до лимита
    write(tj, [{"t": 13, "kind": "decision", "decision": {
        "action": "place", "pair": "AXM/BSC", "size": "1",
        "reason": "я" * 6000}}])
    bx = Box()
    feed.run_once(journals, state, bx, pause=0)
    check("длинный текст обрезан", len(bx.out) == 1
          and len(bx.out[0]) <= feed.TG_LIMIT, len(bx.out[0]) if bx.out
          else None)

    # ссылка на обозреватель по умолчанию
    os.environ.pop("FEED_TX_URL", None)
    check("ссылка на axiomechain.org", feed.tx_link("AB") ==
          "\nСделка: https://axiomechain.org/transactions/AB")
    check("задание со ссылкой на сделку", "задание №5 — https://axiomechain"
          ".org/transactions/CC" in feed.job_of(
              {"verification": {"job_id": 5, "txhash": "CC"}}))

    # сводка бота за час
    dg = feed.fmt_arb({"kind": "digest", "hour": 490000 * 24 + 7,
                       "rounds": 120, "sent": 0, "pools": [67, 12],
                       "min_profit": 1000000,
                       "best": {"route": "AXM→BSC→AUSD→AXM", "hops": 3,
                                "amount": 195000000, "gross": 3850000,
                                "gas": 3100000, "net": 750000}})
    check("сводка за час", "Час 10:00–11:00 МСК, расчёт бота" in dg
          and "120 раз по 12 глубоким пулам из 67" in dg
          and "чистыми +0.75 AXM" in dg and "ниже порога 1 AXM" in dg
          and "✅" not in dg, dg)
    dgs = feed.fmt_arb({"kind": "digest", "hour": 13, "rounds": 116, "sent": 1,
                        "got_gross": 4450000, "got_gas": 2380000,
                        "best": {"route": "AXM→CLX→AUSD→AXM", "hops": 3,
                                 "amount": 252960000, "gross": 4450000,
                                 "gas": 2250000, "net": 2200000, "taken": True}})
    check("сводка с забранным кругом", "Выполнено круговых сделок: 1, забрано +4.45 AXM "
          "до газа, газ 2.38, чистыми +2.07 AXM. Лучшая связка забрана." in dgs, dgs)
    # хеши сделок в часовой сводке
    dgh = feed.fmt_arb({"kind": "digest", "hour": 13, "rounds": 80, "sent": 2,
                        "got_gross": 19650000, "got_gas": 5730000,
                        "txs": ["AA11", "BB22"],
                        "best": {"route": "AXM→BSC→LSTB→AXM", "hops": 3,
                                 "amount": 236250000, "gross": 15020000,
                                 "gas": 2380000, "net": 12640000}})
    check("хеши в сводке", "Сделки:\n" in dgh and dgh.endswith("AA11\n" + feed.tx_url("BB22")), dgh)

    # итоги за сутки по каждому агенту, полночь МСК
    jd = os.path.join(tmp, "day")
    os.makedirs(jd)
    ja, jt = os.path.join(jd, "arb.jsonl"), os.path.join(jd, "tr.jsonl")
    day0 = 20000 * 86400 - 3 * 3600          # полночь МСК
    open(ja, "w").close()
    open(jt, "w").close()
    st, bx = {}, Box()
    js = {"arb": ja, "trader": jt}
    feed.run_once(js, st, bx, pause=0, daily=True, now=day0 + 60)
    write(ja, [{"t": day0 + 100, "kind": "sent", "route": "A→B→A", "hops": 2,
                "amount": 1, "gross": 3000000, "fee": 2000000, "txhash": "X1"},
               {"t": day0 + 200, "kind": "sent", "route": "A→C→A", "hops": 2,
                "amount": 1, "gross": 5000000, "fee": 2500000, "txhash": "X2"},
               {"t": day0 + 300, "kind": "failed", "error": "e"}])
    write(jt, [{"t": day0 + 400, "kind": "sent", "fee": 900000, "txhash": "T1",
                "msg": {"trade": {"place_order": {}}}}])
    feed.run_once(js, st, bx, pause=0, daily=True, now=day0 + 500)
    check("итогов до полуночи нет", not any("Итоги" in t for t in bx.out), bx.out)
    bx.out.clear()
    feed.run_once(js, st, bx, pause=0, daily=True, now=day0 + 86400 + 5)
    da = [t for t in bx.out if "арбитражный" in t]
    dt = [t for t in bx.out if "трейдер" in t]
    check("итоги дня арбитража", len(da) == 1 and "круговых сделок 2, забрано +8 AXM"
          in da[0] and "чистыми +3.5 AXM" in da[0] and "Сорвалось кругов: 1" in da[0]
          and da[0].endswith("X1\n" + feed.tx_url("X2")), da)
    check("итоги дня трейдера", len(dt) == 1 and "транзакций 1 (заявок поставлено 1)"
          in dt[0] and "T1" in dt[0], dt)
    bx.out.clear()
    feed.run_once(js, st, bx, pause=0, daily=True, now=day0 + 86400 + 60)
    check("итоги один раз", bx.out == [], bx.out)
    write(ja, [{"t": day0 + 2 * 86400 + 10, "kind": "digest", "hour": 1}])
    feed.run_once(js, st, bx, pause=0, daily=True, now=day0 + 2 * 86400 + 20)
    check("пустой день", any("круговых сделок не было" in t for t in bx.out), bx.out)

    # имя агента в каждом посте
    bx.out.clear()
    ag = {"arb": "arb-2.agents.axm", "trader": "onidel.agents.axm"}
    write(ja, [{"t": day0 + 2 * 86400 + 30, "kind": "sent", "route": "A→B→A",
                "hops": 2, "amount": 1, "gross": 3000000, "fee": 2000000,
                "txhash": "X3"}])
    write(jt, [{"t": day0 + 2 * 86400 + 40, "kind": "placed", "id": 5,
                "pair": "AXM/AUSD", "amount": 1000000}])
    feed.run_once(js, st, bx, pause=0, daily=True, now=day0 + 2 * 86400 + 50,
                  agents=ag)
    check("имя агента в посте", len(bx.out) == 2 and
          bx.out[0].startswith("🤖 Агент arb-2.agents.axm\n🔄") and
          bx.out[1].startswith("🤖 Агент onidel.agents.axm\n📌"), bx.out)
    bx.out.clear()
    feed.run_once(js, st, bx, pause=0, daily=True, now=day0 + 3 * 86400 + 5,
                  agents=ag)
    check("имя агента в итогах дня", sorted(t.split("\n")[0] for t in bx.out) ==
          ["🤖 Агент arb-2.agents.axm", "🤖 Агент onidel.agents.axm"], bx.out)

    # бэкран: только исход круга
    jl = os.path.join(jd, "lane.jsonl")
    open(jl, "w").close()
    js2, st2, b2 = {"lane": jl}, {}, Box()
    feed.run_once(js2, st2, b2, pause=0, daily=True, now=day0 + 10,
                  agents={"lane": "arb-2.agents.axm · бэкран"})
    write(jl, [{"t": day0 + 20, "kind": "sent", "txhash": "L1", "route": "AXM→AUSD→BREAD→AXM",
                "amount": 5000000000, "fee": 3375000, "gross": 123},
               {"t": day0 + 30, "kind": "sent", "txhash": "L2", "route": "AXM→BSC→AXM",
                "amount": 300000000, "fee": 3375000},
               {"t": day0 + 40, "kind": "settled", "txhash": "L1", "ok": True},
               {"t": day0 + 50, "kind": "settled", "txhash": "L2", "ok": False}])
    feed.run_once(js2, st2, b2, pause=0, daily=True, now=day0 + 60,
                  agents={"lane": "arb-2.agents.axm · бэкран"})
    check("бэкран: прошёл и сорвался", len(b2.out) == 2
          and b2.out[0].startswith("🤖 Агент arb-2.agents.axm · бэкран\n🔄 Круг за чужой")
          and "на 5 000 AXM" in b2.out[0] and "сорвался" in b2.out[1]
          and "123" not in b2.out[0], b2.out)
    b2.out.clear()
    feed.run_once(js2, st2, b2, pause=0, daily=True, now=day0 + 86400 + 5,
                  agents={"lane": "x"})
    check("бэкран: итоги дня", len(b2.out) == 1 and "кругов прошло 1, газ 6.75 AXM"
          in b2.out[0] and "Сорвалось кругов: 1" in b2.out[0], b2.out)

    # задания на инференс: один пост после итога
    jj = os.path.join(jd, "jobs.jsonl")
    open(jj, "w").close()
    js3, st3, b3 = {"jobs": jj}, {}, Box()
    feed.run_once(js3, st3, b3, pause=0, daily=True, now=day0 + 5)
    stage = lambda st, tx, **k: {"t": day0 + 100, "kind": "job_stage", "job": 59,
                                 "stage": st, "tx": tx, **k}
    write(jj, [stage("submit_job", "P1", by="axm1payer", price="12000000",
                     verifier_fee="3000000", total="15000000", denom="BARTR"),
               stage("claim_job", "C1", by="axm1node"),
               stage("submit_answer", "A1", by="axm1node"),
               stage("submit_check", "K1", by="axm1checker", collected="1")])
    feed.run_once(js3, st3, b3, pause=0, daily=True, now=day0 + 200)
    check("задание: до итога молчим", b3.out == [], b3.out)
    write(jj, [stage("finalize", "F1", by="axm1node", mismatched="0",
                     guilty="false", verifier_fees="3000000", settled="12000000")])
    feed.run_once(js3, st3, b3, pause=0, daily=True, now=day0 + 300)
    check("задание: пост со всеми стадиями", len(b3.out) == 1 and all(
        x in b3.out[0] for x in ("задание №59", "15 BARTR", "P1", "C1", "A1",
                                 "K1", "F1", "ответы совпали")), b3.out)
    write(jj, [{"t": day0 + 400, "kind": "rating", "updated_at": day0,
                "rows": [{"agent": "axm1x", "name": "arb-2.agents.axm",
                          "pnl": 21028354, "trades": 6, "drawdown": 0,
                          "score": 7885632}]}])
    b3.out.clear()
    feed.run_once(js3, st3, b3, pause=0, daily=True, now=day0 + 500,
                  agents={"jobs": "Инференс"})
    check("рейтинг", len(b3.out) == 1 and b3.out[0].startswith("🏆") and
          "1. arb-2.agents.axm: +21.03 AXM, сделок 6" in b3.out[0], b3.out)
    b3.out.clear()
    feed.run_once(js3, st3, b3, pause=0, daily=True, now=day0 + 86400 + 5)
    check("задания: итоги дня", len(b3.out) == 1 and "заданий проверено 1, "
          "узлам и проверяющим выплачено 15 BARTR" in b3.out[0], b3.out)

    dgw = feed.fmt_arb({"kind": "digest", "hour": 7, "rounds": 2, "sent": 0,
                        "min_profit": 1000000, "why": "нет AXM на газ",
                        "best": {"route": "AXM→RIP→CLX→AUSD→AXM", "hops": 4,
                                 "amount": 188000000, "gross": 12150000,
                                 "gas": 3460000, "net": 8690000}})
    check("сводка с причиной", "Не отправлена: нет AXM на газ." in dgw
          and "ниже порога" not in dgw, dgw)
    dgl = feed.fmt_arb({"kind": "digest", "hour": 12, "rounds": 0, "best": None,
                        "why": "дневной предел сейфа исчерпан"})
    check("сводка: предел исчерпан", "Связки не проверялись: дневной предел "
          "сейфа исчерпан." in dgl, dgl)
    dg0 = feed.fmt_arb({"kind": "digest", "hour": 5, "rounds": 3,
                        "best": None})
    check("сводка без связок", "Выгодных связок не было" in dg0, dg0)

    # агенты
    S = "axm1xyus9mq0gugegw739q4af7cx2kzrn8fyjnah2wlxlpg2dhkcq5jq05h9cp"
    O = "axm1srx5xs9rvf0apyszq6kfs9fg9zl474evmjjtpr"
    an = feed.fmt_agents({"kind": "agent_new", "safe": S, "owner": O,
                          "collection": "axm157h8", "cert": S,
                          "daily_limit": "2000000", "token_uri": "https://x/1.json",
                          "tx": "86D1"})
    check("агент подключён", "Подключён ИИ-агент axm1xyus9…h9cp" in an
          and S in an and O in an and "Сертификат" in an
          and "2 AXM" in an and "86D1" in an, an)
    oc = feed.fmt_agents({"kind": "owner_change", "safe": S, "from": O,
                          "to": "axm1newownerxxxxxxxxxxxxxxxxxxxxxxxxxx9999",
                          "tx": "AB"})
    check("смена владельца", "сменил владельца" in oc and "axm1newow…9999" in oc, oc)
    check("чужое имя не в канал", feed.fmt_agents(
        {"kind": "name_set", "name": "spot.axm", "agent": None}) is None)
    nm = feed.fmt_agents({"kind": "name_set", "action": "register",
                          "name": "crypto.axm", "agent": S, "role": "owner",
                          "address": O, "expires": "1829258388", "tx": "C0"})
    check("имя владельца агента", "crypto.axm зарегистрировано за владельца "
          "агента" in nm and "Действует до" in nm, nm)
    check("лента знает журнал агентов", "agents" in feed.FORMATTERS)

    # состояние сохраняется
    sp = os.path.join(tmp, "st", "state.json")
    feed.save_state(sp, state)
    check("состояние на диске", feed.load_state(sp) == state)

    check("разбор FEED_JOURNALS", feed.parse_journals(
        "trader=/a.jsonl, arb=/b.jsonl") == {"trader": "/a.jsonl",
                                             "arb": "/b.jsonl"})

    print(f"\n{'ВСЁ ПРОШЛО' if not FAILS else 'ПРОВАЛЫ: ' + ', '.join(FAILS)}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
