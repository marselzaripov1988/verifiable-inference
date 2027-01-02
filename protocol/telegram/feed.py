#!/usr/bin/env python3
"""Лента торговли агента в Telegram-канал.

Читает журналы трейдера (`trader-journal.jsonl`) и арбитражного бота
(`arb-journal.jsonl`) с места, где остановилась, и пишет в канал понятные
сообщения: решение модели и почему, круг по связке, исполнение заявки,
обратный выкуп и его прибыль.

Цену открытой заявки не публикуем: иначе другие боты встанут перед ней.
Заявка появляется в канале без цены, а исполнение — уже с итогом.

Настройки — переменные окружения (на сервере в `/etc/vi-tg.env`, не в
репозитории):

    TG_TOKEN=123456:ABC...          токен бота от @BotFather
    TG_CHANNEL=-1001234567890       id канала (бот — его администратор)
    FEED_JOURNALS=trader=/root/trader-live/trader-journal.jsonl,arb=/root/arb-live/arb-journal.jsonl
    FEED_STATE=/var/lib/vi-feed/state.json   где помнить место в журналах
    FEED_INTERVAL=30                 как часто смотреть журналы, с
    FEED_FROM_START=0                1 — опубликовать и старые записи
    FEED_VERBOSE=0                   1 — ещё отказы и ошибки (для внутреннего канала)
    FEED_DAILY=1                     итоги за сутки по каждому агенту в полночь МСК
    FEED_AGENTS=arb=arb-2.agents.axm,trader=onidel.agents.axm
                                     имя агента в каждом посте этого журнала
    FEED_TX_URL=https://axiomechain.org/transactions/{tx}   ссылка на сделку
                                     (по умолчанию — обозреватель Axiome)

Запуск:

    python3 feed.py            # без конца
    python3 feed.py --once     # один проход
    python3 feed.py --dry      # печатать вместо отправки

Только стандартная библиотека Python 3.10+.
"""

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("feed")

AXM = 1_000_000
TG_LIMIT = 4000          # Telegram режет на 4096 символах
TX_URL = "https://axiomechain.org/transactions/{tx}"


def axm(v, digits=2):
    try:
        x = int(v) / AXM
    except (TypeError, ValueError):
        return str(v)
    s = f"{x:,.{digits}f}".replace(",", " ")
    return s.rstrip("0").rstrip(".") if "." in s else s


def signed(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return str(v)
    return ("+" if n >= 0 else "−") + axm(abs(n))


def tx_url(h):
    url = os.environ.get("FEED_TX_URL")
    url = TX_URL if url is None else url
    return url.format(tx=h) if url else h


def tx_link(h):
    return f"\nСделка: {tx_url(h)}" if h else ""


def sym2(pair):
    p = str(pair or "")
    return p.split("/", 1)[1] if "/" in p else "токена"


def job_of(rec):
    v = rec.get("verification") or \
        (rec.get("decision") or {}).get("verification") or {}
    job = v.get("job_id") or v.get("job") if isinstance(v, dict) else None
    if job:
        h = v.get("txhash") if isinstance(v, dict) else None
        return (f"\n✅ Ответ модели проверен узлами: задание №{job}"
                + (f" — {tx_url(h)}" if h else ""))
    return ""


# --- трейдер ---------------------------------------------------------------

def fmt_trader(rec, verbose=False):
    k = rec.get("kind")
    if k == "decision":
        d = rec.get("decision") or {}
        act = d.get("action")
        why = (d.get("reason") or "").strip()
        if act == "hold":
            return None     # «ждать» и «модель недоступна» — не в канал
        if act == "place":
            size = d.get("size") or ""
            pct = d.get("price_pct")
            return (f"🧠 Агент решил: продать {size} AXM в паре "
                    f"{d.get('pair', '')}"
                    + (f" на {pct}% дороже рынка" if pct else
                       " дороже рынка") + "."
                    + (f"\nПочему: {why}" if why else "") + job_of(rec))
        if act == "cancel":
            return f"🧠 Агент решил снять заявку №{d.get('order_id')}."
        return None
    if k == "placed":
        return (f"📌 Заявка №{rec.get('id')} поставлена: {rec.get('pair')}, "
                f"{axm(rec.get('amount'))} AXM. Точную цену заявки не публикуем, "
                f"пока она открыта.")
    if k == "sent":
        msg = (rec.get("msg") or {}).get("trade") or {}
        if "execute_order" in msg:
            return (f"✅ Заявка №{msg['execute_order'].get('id')} исполнена "
                    f"({rec.get('pair')})." + tx_link(rec.get("txhash")))
        if "cancel_order" in msg:
            return (f"⌛ Заявка №{msg['cancel_order'].get('id')} снята по "
                    f"сроку ({rec.get('pair')}).")
        return None
    if k == "leg_open":
        return (f"↩️ Продано {axm(rec.get('sold'))} AXM, получено "
                f"{axm(rec.get('got'))} {sym2(rec.get('pair'))} "
                f"({rec.get('pair')}). Ждём, когда можно выкупить AXM "
                f"обратно дешевле.")
    if k == "buyback":
        return (f"💰 Круг закрыт: {rec.get('pair')}, продали "
                f"{axm(rec.get('sold'))} AXM, за "
                f"{axm(rec.get('spent2'))} {sym2(rec.get('pair'))} выкупили "
                f"от {axm(rec.get('back_min'))} AXM (сейф не пропустит "
                f"меньше). Прибыль от {signed(rec.get('profit_min'))} AXM.")
    if verbose and k in ("rejected", "error"):
        return f"⚠️ Трейдер: {rec.get('reason') or rec.get('text')}"
    return None


# --- арбитражный бот -------------------------------------------------------

def fmt_arb(rec, verbose=False):
    k = rec.get("kind")
    if k == "sent":
        gross, fee = rec.get("gross"), rec.get("fee")
        try:
            net = int(gross) - int(fee or 0)
        except (TypeError, ValueError):
            net = None
        return (f"🔄 Круг по связке {rec.get('route')} ({rec.get('hops')} "
                f"шага): вход {axm(rec.get('amount'))} AXM, ожидаемо "
                f"{signed(gross)} AXM, газ {axm(fee)} AXM"
                + (f", чистыми {signed(net)} AXM" if net is not None else "")
                + "." + tx_link(rec.get("txhash")))
    if k == "decision":
        d = rec.get("decision") or {}
        why = (d.get("reason") or "").strip()
        if d.get("action") == "route":
            pick = None
            for o in rec.get("options") or []:
                if str(o.get("id")) == str(d.get("id")):
                    pick = o
            what = (f"{pick['route']} на {axm(pick['amount'])} AXM, расчёт "
                    f"{signed(pick['net'])} AXM" if pick else
                    f"вариант {d.get('id')}")
            return (f"🧠 Агент выбрал связку: {what}."
                    + (f"\nПочему: {why}" if why else "") + job_of(rec))
        return None         # «ждать» — не в канал
    if k == "digest":
        return fmt_digest(rec)
    if k == "mandate":
        m = rec.get("mandate") or {}
        if not m:
            return None
        on = "торговать" if m.get("enabled", True) else "не торговать"
        parts = [f"🧭 Агент задал рамки боту: {on}"]
        if m.get("max_trade"):
            parts.append(f"лот до {axm(m['max_trade'])} AXM")
        if m.get("min_profit"):
            parts.append(f"прибыль от {axm(m['min_profit'])} AXM")
        return ", ".join(parts) + "." + job_of(rec)
    if k == "failed" or (verbose and k in ("error", "warn")):
        return f"⚠️ Бот: {rec.get('error') or rec.get('text')}"
    return None


def msk(hour):
    return f"{(int(hour) + 3) % 24:02d}:00"


def fmt_digest(rec):
    """Сводка арбитражного бота за час. Пишется ботом часом позже, так
    что открытые связки в канал не попадают. Это расчёт бота, не решение
    модели: значка проверки узлами здесь нет."""
    h = rec.get("hour")
    if h is None:
        return None
    pools = rec.get("pools") or []
    where = (f" по {pools[1]} глубоким пулам из {pools[0]}"
             if len(pools) == 2 else "")
    head = (f"🔎 Час {msk(h)}–{msk(int(h) + 1)} МСК, расчёт бота: "
            f"связки проверены {rec.get('rounds', 0)} раз{where}.")
    b = rec.get("best")
    if not b:
        if not rec.get("rounds") and rec.get("why"):
            return head + f"\nСвязки не проверялись: {rec['why']}."
        return head + "\nВыгодных связок не было."
    line = (f"\nЛучшая: {b.get('route')} на {axm(b.get('amount'))} AXM — "
            f"{signed(b.get('gross'))} AXM до газа, газ {axm(b.get('gas'))}, "
            f"чистыми {signed(b.get('net'))} AXM.")
    sent = int(rec.get("sent") or 0)
    if sent:
        tail = f"\nВыполнено круговых сделок: {sent}"
        if rec.get("got_gross") is not None:
            gas = int(rec.get("got_gas") or 0)
            tail += (f", забрано {signed(rec['got_gross'])} AXM до газа, газ "
                     f"{axm(gas)}, чистыми {signed(int(rec['got_gross']) - gas)} AXM")
        tail += "."
        if b.get("taken"):
            tail += " Лучшая связка забрана."
        txs = rec.get("txs") or []
        if txs:
            tail += "\nСделки:\n" + "\n".join(tx_url(h) for h in txs)
    elif rec.get("why"):
        tail = f"\nНе отправлена: {rec['why']}."
    elif int(b.get("net") or 0) <= 0:
        tail = "\nНе отправлена: газ съедает выигрыш."
    else:
        tail = (f"\nНе отправлена: ниже порога "
                f"{axm(rec.get('min_profit'))} AXM чистыми.")
    return head + line + tail


# --- агенты: подключение, сертификат, владелец, имя -----------------------

def short(a):
    a = str(a or "")
    return a if len(a) <= 16 else f"{a[:9]}…{a[-4:]}"


def day_of(sec):
    try:
        return time.strftime("%d.%m.%Y", time.gmtime(int(sec)))
    except (TypeError, ValueError):
        return None


def fmt_agents(rec, verbose=False):
    """События агентов из `agents_watch.py`. Короткие адреса в тексте,
    полные — внизу, чтобы их можно было проверить в обозревателе."""
    k = rec.get("kind")
    tx = tx_link(rec.get("tx"))
    if k == "agent_new":
        safe, owner = rec.get("safe"), rec.get("owner")
        lines = [f"🆕 Подключён ИИ-агент {short(safe)}",
                 f"Сейф агента: {short(safe)}",
                 f"Управляет агентом: {short(owner)}"]
        if rec.get("cert"):
            lines.append("Сертификат: NFT «Axiome SPOT agents», номер "
                         "сертификата — адрес сейфа. Кто держит сертификат, "
                         "тот и владеет агентом.")
        if rec.get("daily_limit"):
            lines.append(f"Предел трат в день: {axm(rec['daily_limit'])} AXM")
        if rec.get("token_uri"):
            lines.append(f"Карточка агента: {rec['token_uri']}")
        lines += ["", f"Сейф: {safe}", f"Владелец: {owner}"]
        if rec.get("collection"):
            lines.append(f"Коллекция: {rec['collection']}")
        return "\n".join(lines) + tx
    if k == "owner_change":
        safe = rec.get("safe")
        lines = [f"🔁 Агент {short(safe)} сменил владельца",
                 f"Был: {short(rec.get('from'))} → стал: {short(rec.get('to'))}",
                 "Сертификат передан; прежний владелец и его рабочий ключ "
                 "больше не управляют сейфом.",
                 "", f"Сейф: {safe}", f"Прежний: {rec.get('from')}",
                 f"Новый: {rec.get('to')}"]
        return "\n".join(lines) + tx
    if k == "name_set":
        agent = rec.get("agent")
        if not agent:
            return None                  # имена посторонних — не в канал
        name, act = rec.get("name"), rec.get("action")
        whose = ("агента" if rec.get("role") == "safe"
                 else "владельца агента")
        head = {"register": f"🏷 Имя {name} зарегистрировано за {whose} "
                            f"{short(agent)}",
                "set_records": f"🏷 Имя {name} настроено",
                "set_primary": f"🏷 {name} — основное имя {whose} "
                               f"{short(agent)}"}.get(act, f"🏷 Имя {name}")
        lines = [head]
        if rec.get("address"):
            lines.append(f"Указывает на: {short(rec['address'])}")
        if day_of(rec.get("expires")):
            lines.append(f"Действует до {day_of(rec.get('expires'))}")
        lines += ["", f"Сейф агента: {agent}"]
        if rec.get("address"):
            lines.append(f"Адрес имени: {rec['address']}")
        return "\n".join(lines) + tx
    return None


# --- бэкран (vi-lane, lane_arb.py) -----------------------------------------

#: отданные круги бэкрана до исхода: txhash → запись sent (в state["lane_open"]).
LANE = {}


def fmt_lane(rec, verbose=False):
    """Бэкран отдаёт круг узлу валидатора (`sent`), исход виден позже
    (`settled`). В канал — только исход: прошёл или сорвался. Расчётный
    выигрыш из журнала бэкрана не публикуем, итог — в сделке по ссылке."""
    k = rec.get("kind")
    if k == "sent" and rec.get("txhash"):
        LANE[rec["txhash"]] = {x: rec.get(x) for x in
                               ("route", "amount", "fee", "t")}
        return None
    if k == "settled":
        w = LANE.pop(rec.get("txhash"), None)
        if w is None or rec.get("ok") is None:
            return None
        what = (f"{w.get('route')} на {axm(w.get('amount'))} AXM"
                if w.get("route") else "круг")
        if rec.get("ok"):
            return (f"🔄 Круг за чужой сделкой прошёл: {what}, газ "
                    f"{axm(w.get('fee'))} AXM." + tx_link(rec.get("txhash")))
        return (f"⚠️ Круг за чужой сделкой сорвался: {what}. Сейф откатил "
                f"круг, потерян только газ {axm(w.get('fee'))} AXM."
                + tx_link(rec.get("txhash")))
    return None


# --- задания на инференс и рейтинг (jobs_watch.py) -------------------------

#: стадии незавершённых заданий: номер → {стадия: запись} (в state["jobs_open"]).
JOBS = {}


def who_short(a):
    return short(a) if a else "?"


def fmt_jobs(rec, verbose=False):
    """Задание на инференс — одним постом после итога, со ссылкой на
    каждую стадию: оплата, узел взял, ответ, проверка, итог."""
    k = rec.get("kind")
    if k == "rating":
        return fmt_rating(rec)
    if k != "job_stage":
        return None
    job, stage = str(rec.get("job")), rec.get("stage")
    if stage in ("cancel_job", "release_job"):
        JOBS.pop(job, None)
        return None
    st = JOBS.setdefault(job, {})
    if stage == "submit_check":
        st.setdefault("checks", []).append(rec)
    else:
        st[stage] = rec
    if stage not in ("finalize", "resolve_dispute"):
        return None
    JOBS.pop(job, None)
    pay = st.get("submit_job") or {}
    cur = pay.get("denom") or "BARTR"
    node = (st.get("claim_job") or {}).get("by")
    lines = [f"🧠 Инференс на узле сети, задание №{job}"]
    if pay:
        lines.append(f"Оплата: {axm(pay.get('total'))} {cur} (узлу "
                     f"{axm(pay.get('price'))}, проверяющим "
                     f"{axm(pay.get('verifier_fee'))}), заказчик "
                     f"{who_short(pay.get('by'))}: {tx_url(pay.get('tx'))}")
    if st.get("claim_job"):
        lines.append(f"Узел {who_short(node)} взял задание: "
                     f"{tx_url(st['claim_job'].get('tx'))}")
    if st.get("submit_answer"):
        lines.append(f"Ответ узла: {tx_url(st['submit_answer'].get('tx'))}")
    for c in st.get("checks") or []:
        lines.append(f"Проверяющий {who_short(c.get('by'))} пересчитал ответ: "
                     f"{tx_url(c.get('tx'))}")
    if stage == "finalize":
        bad = int(rec.get("mismatched") or 0)
        verdict = ("ответы совпали ✅" if not bad else
                   f"ответ разошёлся у {bad} проверяющих ⚠️")
        if str(rec.get("guilty")).lower() == "true":
            verdict += ", узел наказан"
        lines.append(f"Итог: {verdict}; узлу {axm(rec.get('settled'))} {cur}, "
                     f"проверяющим {axm(rec.get('verifier_fees'))} {cur}: "
                     f"{tx_url(rec.get('tx'))}")
    else:
        lines.append(f"Итог по спору: {tx_url(rec.get('tx'))}")
    return "\n".join(lines)


def fmt_rating(rec):
    rows = rec.get("rows") or []
    if not rows:
        return None
    when = time.strftime("%d.%m.%Y %H:%M", time.gmtime(int(rec.get("updated_at") or 0) + MSK))
    out = [f"🏆 Рейтинг агентов (лига в сети Axiome), оценки на {when} МСК:"]
    for i, r in enumerate(rows, 1):
        out.append(f"{i}. {r.get('name') or short(r.get('agent'))}: "
                   f"{signed(r.get('pnl'))} AXM, сделок {r.get('trades')}, "
                   f"просадка {axm(r.get('drawdown'))}, оценка {signed(r.get('score'))}")
    out.append("Оценка = прибыль × доверие по числу сделок − половина просадки; "
               "считаются только официальные пулы SPOT.")
    return "\n".join(out)


FORMATTERS = {"trader": fmt_trader, "arb": fmt_arb, "agents": fmt_agents,
              "lane": fmt_lane, "jobs": fmt_jobs}


# --- итоги за сутки по каждому агенту ---------------------------------------

MSK = 3 * 3600
AGENT_NAMES = {"jobs": "инференс на узлах сети",
               "lane": "бэкран (круги за чужими сделками)",
               "arb": "арбитражный агент (круги по связкам)",
               "trader": "агент-трейдер (заявки в стакане)"}
MAX_TXS = 30             # хешей в итогах дня, дальше — только число


def msk_day(t):
    return (int(t) + MSK) // 86400


def day_title(day):
    return time.strftime("%d.%m.%Y", time.gmtime(int(day) * 86400))


def tally(name, acc, rec):
    """Добавить запись журнала в итоги дня агента."""
    k = rec.get("kind")
    if name == "arb":
        if k == "sent":
            acc["n"] = acc.get("n", 0) + 1
            acc["gross"] = acc.get("gross", 0) + int(rec.get("gross") or 0)
            acc["gas"] = acc.get("gas", 0) + int(rec.get("fee") or 0)
            acc.setdefault("txs", []).append(rec.get("txhash"))
        elif k == "failed":
            acc["failed"] = acc.get("failed", 0) + 1
        elif k == "topup":
            acc["topup"] = acc.get("topup", 0) + int(rec.get("amount") or 0)
    elif name == "jobs":
        if k == "job_stage" and rec.get("stage") == "finalize":
            acc["n"] = acc.get("n", 0) + 1
            acc["paid"] = acc.get("paid", 0) + int(rec.get("settled") or 0) + \
                int(rec.get("verifier_fees") or 0)
            if int(rec.get("mismatched") or 0):
                acc["failed"] = acc.get("failed", 0) + 1
    elif name == "lane":
        if k == "settled" and rec.get("ok") is not None:
            w = LANE.get(rec.get("txhash")) or {}
            acc["gas"] = acc.get("gas", 0) + int(w.get("fee") or 0)
            if rec.get("ok"):
                acc["n"] = acc.get("n", 0) + 1
                acc.setdefault("txs", []).append(rec.get("txhash"))
            else:
                acc["failed"] = acc.get("failed", 0) + 1
    elif name == "trader":
        if k == "sent":
            msg = (rec.get("msg") or {}).get("trade") or {}
            what = next(iter(msg), "other")
            acc["n"] = acc.get("n", 0) + 1
            acc["gas"] = acc.get("gas", 0) + int(rec.get("fee") or 0)
            ops = acc.setdefault("ops", {})
            ops[what] = ops.get(what, 0) + 1
            acc.setdefault("txs", []).append(rec.get("txhash"))
        elif k == "buyback":
            acc["profit"] = acc.get("profit", 0) + int(rec.get("profit_min") or 0)
            acc["closed"] = acc.get("closed", 0) + 1


def fmt_txs(txs):
    txs = [h for h in txs or [] if h]
    if not txs:
        return ""
    out = "\nСделки:\n" + "\n".join(tx_url(h) for h in txs[:MAX_TXS])
    if len(txs) > MAX_TXS:
        out += f"\n…и ещё {len(txs) - MAX_TXS}"
    return out


def fmt_day(name, day, acc):
    """Итоги суток (МСК) одного агента."""
    head = f"📊 Итоги за {day_title(day)} (МСК), {AGENT_NAMES.get(name, name)}:"
    n = int(acc.get("n") or 0)
    gas = int(acc.get("gas") or 0)
    if name == "arb":
        if not n:
            body = "\nкруговых сделок не было."
        else:
            gross = int(acc.get("gross") or 0)
            body = (f"\nкруговых сделок {n}, забрано {signed(gross)} AXM до "
                    f"газа, газ {axm(gas)}, чистыми {signed(gross - gas)} AXM.")
        if acc.get("failed"):
            body += f"\nСорвалось кругов: {acc['failed']}."
        if acc.get("topup"):
            body += f"\nГаз пополнен из сейфа: {axm(acc['topup'])} AXM."
    elif name == "jobs":
        body = (f"\nзаданий проверено {n}, узлам и проверяющим выплачено "
                f"{axm(acc.get('paid') or 0)} BARTR." if n else "\nзаданий не было.")
        if acc.get("failed"):
            body += f"\nРасхождений в ответах: {acc['failed']}."
    elif name == "lane":
        body = (f"\nкругов прошло {n}, газ {axm(gas)} AXM." if n or gas
                else "\nкругов не было.")
        if acc.get("failed"):
            body += f"\nСорвалось кругов: {acc['failed']}."
    else:
        if not n:
            body = "\nсделок не было."
        else:
            ops = acc.get("ops") or {}
            names = {"place_order": "заявок поставлено",
                     "execute_order": "исполнено",
                     "cancel_order": "снято", "swap": "обменов"}
            parts = [f"{names.get(k, k)} {v}" for k, v in sorted(ops.items())]
            body = f"\nтранзакций {n} ({', '.join(parts)}), газ {axm(gas)} AXM."
        if acc.get("closed"):
            body += (f"\nЗакрыто кругов: {acc['closed']}, прибыль от "
                     f"{signed(acc.get('profit') or 0)} AXM.")
    return head + body + fmt_txs(acc.get("txs"))


def day_records(name, rec, days):
    """Учесть запись в итогах; вернуть тексты закрытых суток."""
    out = []
    t = rec.get("t")
    if t is None or name not in AGENT_NAMES:
        return out
    d = msk_day(t)
    cur = days.get(name)
    if cur and d > cur["day"]:
        out.append(fmt_day(name, cur["day"], cur["acc"]))
        cur = None
    if not cur:
        cur = days[name] = {"day": d, "acc": {}}
    if d == cur["day"]:
        tally(name, cur["acc"], rec)
    return out


def day_close(days, now):
    """Сутки кончились, а записей после полуночи нет — закрыть по часам.
    Возвращает [(журнал, текст)]."""
    out = []
    for name, cur in list(days.items()):
        if msk_day(now) > cur["day"]:
            out.append((name, fmt_day(name, cur["day"], cur["acc"])))
            days[name] = {"day": msk_day(now), "acc": {}}
    return out


# --- чтение журналов -------------------------------------------------------

def parse_journals(spec):
    out = {}
    for part in (spec or "").split(","):
        if "=" in part:
            name, path = part.split("=", 1)
            out[name.strip()] = path.strip()
    return out


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def new_records(path, pos, from_start=False):
    """Записи после позиции `pos` (байт). Нет позиции — с конца файла
    (или с начала при from_start). Файл стал короче — начат заново.
    Возвращает (записи, новая позиция). Недописанная последняя строка
    ждёт следующего прохода."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], pos
    if pos is None:
        if not from_start:
            return [], size
        pos = 0
    if size < pos:
        pos = 0
    recs = []
    with open(path, "rb") as f:
        f.seek(pos)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], pos
    at = pos
    for line in data[:end + 1].split(b"\n")[:-1]:
        at += len(line) + 1
        try:
            recs.append((json.loads(line), at))
        except ValueError:
            recs.append((None, at))
    return recs, pos + end + 1


class Telegram:
    def __init__(self, token, chat, timeout=20):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat = chat
        self.timeout = timeout

    def send(self, text):
        body = urllib.parse.urlencode({
            "chat_id": self.chat, "text": text,
            "disable_web_page_preview": "true"}).encode()
        for _ in range(5):
            try:
                with urllib.request.urlopen(self.url, body,
                                            timeout=self.timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    try:
                        wait = json.load(e)["parameters"]["retry_after"]
                    except Exception:  # noqa: BLE001
                        wait = 5
                    time.sleep(int(wait) + 1)
                    continue
                raise
        raise RuntimeError("Telegram: слишком много запросов")


class Printer:
    def send(self, text):
        print(text + "\n---")


def who(name, agents):
    """Первая строка поста: какой агент это сделал."""
    a = (agents or {}).get(name)
    return f"🤖 Агент {a}\n" if a else ""


def run_once(journals, state, sender, from_start=False, verbose=False,
             pause=1.0, save=None, daily=False, now=None, agents=None):
    """Один проход по журналам. Позиция двигается и сохраняется (`save`)
    после каждой записи: сбой Telegram посреди пакета не даст дублей,
    а следующий проход начнёт с неотправленной записи. Запись, которую
    Telegram отвергает насовсем (400), пропускается с пометкой в логе,
    чтобы журнал не встал."""
    sent = 0
    global LANE, JOBS
    LANE = state.setdefault("lane_open", {})
    JOBS = state.setdefault("jobs_open", {})
    for name, path in journals.items():
        fmt = FORMATTERS.get(name)
        if not fmt:
            continue
        recs, pos = new_records(path, state.get(name), from_start)
        if not recs:
            state[name] = pos
            continue
        for rec, at in recs:
            texts = []
            was = json.loads(json.dumps(state.get("days") or {}))
            if rec is not None and daily:
                texts += day_records(name, rec, state.setdefault("days", {}))
            text = fmt(rec, verbose) if rec is not None else None
            if text:
                texts.append(text)
            rating = rec is not None and rec.get("kind") == "rating"
            for text in texts:
                # рейтинг — обо всех агентах, подпись журнала ему не нужна
                if not (rating and text.startswith("🏆")):
                    text = who(name, agents) + text
                if len(text) > TG_LIMIT:
                    text = text[:TG_LIMIT - 1] + "…"
                try:
                    sender.send(text)
                except urllib.error.HTTPError as e:
                    if e.code != 400:
                        state["days"] = was   # повтор не посчитает дважды
                        raise           # сеть, 5xx: повторим с этой записи
                    log.warning("Telegram отверг запись %s@%d: %s",
                                name, at, e)
                except Exception:
                    state["days"] = was
                    raise
                else:
                    sent += 1
                    if pause:
                        time.sleep(pause)
            state[name] = at
            if save:
                save(state)
        state[name] = pos
    if daily and state.get("days"):
        was = json.loads(json.dumps(state["days"]))
        for name, text in day_close(state["days"],
                                    time.time() if now is None else now):
            try:
                sender.send(who(name, agents) + text)
                sent += 1
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    state["days"] = was
                    raise
                log.warning("Telegram отверг итоги дня: %s", e)
            except Exception:
                state["days"] = was
                raise
    if save:
        save(state)
    return sent


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry", action="store_true", help="печатать, не слать")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    env = os.environ
    journals = parse_journals(env.get("FEED_JOURNALS") or
                              "trader=/root/trader-live/trader-journal.jsonl,"
                              "arb=/root/arb-live/arb-journal.jsonl")
    state_path = env.get("FEED_STATE") or "/var/lib/vi-feed/state.json"
    if a.dry:
        sender = Printer()
    else:
        chat = env.get("TG_CHANNEL") or env.get("TG_CHAT")
        if not env.get("TG_TOKEN") or not chat:
            sys.exit("нет TG_TOKEN или TG_CHANNEL (файл /etc/vi-tg.env)")
        sender = Telegram(env["TG_TOKEN"], chat)
    from_start = env.get("FEED_FROM_START") == "1"
    verbose = env.get("FEED_VERBOSE") == "1"
    interval = int(env.get("FEED_INTERVAL") or 30)
    daily = env.get("FEED_DAILY", "1") != "0"
    agents = parse_journals(env.get("FEED_AGENTS") or "")
    state = load_state(state_path)
    while True:
        try:
            n = run_once(journals, state, sender, from_start, verbose,
                         pause=0 if a.dry else 1.0,
                         save=None if a.dry else
                         (lambda st: save_state(state_path, st)),
                         daily=daily, agents=agents)
            if n:
                log.info("опубликовано %d", n)
        except Exception as e:  # noqa: BLE001 — сеть: следующий проход
            log.warning("лента: %s", e)
        if not a.dry:
            save_state(state_path, state)
        from_start = False
        if a.once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()
