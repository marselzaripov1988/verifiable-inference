#!/usr/bin/env python3
"""Отчёт о торгах агента из журнала `trader.py`.

    python3 trader_report.py trader-journal.jsonl -o report.html
    python3 trader_report.py trader-journal.jsonl --md          # Markdown

Отчёт для показа: сколько кругов, что решала модель и почему, какие
решения отвергнуты пределами, какие сделки ушли в цепочку (хэши), чем
подтверждён каждый ответ модели (номер задания, вердикт проверяющих,
сколько заплачено). Один самодостаточный HTML без внешних файлов.

Только стандартная библиотека.
"""

import argparse
import datetime as dt
import html
import json
import re
import sys

STABLES = {"AUSD", "BSC", "TUSD", "TONUS", "TonUS", "EUSD"}
MSK = dt.timezone(dt.timedelta(hours=3), "МСК")


def load(path):
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def human(n, decimals=6):
    try:
        q, r = divmod(int(n), 10 ** decimals)
    except (TypeError, ValueError):
        return str(n)
    return f"{q}.{r:0{decimals}d}".rstrip("0").rstrip(".")


def when(t):
    return dt.datetime.fromtimestamp(int(t), MSK).strftime("%d.%m %H:%M:%S")


def rounds(records):
    """Сгруппировать записи журнала в круги: круг начинается с `market`
    (или с `decision`, если `market` в старом журнале нет)."""
    out, cur = [], None
    for r in records:
        k = r.get("kind")
        # Новый круг: первый срез рынка после решения (у круга по срезу
        # на каждую пару) или решение без среза в старом журнале.
        if cur is None or ("decision" in cur and k in ("market",
                                                       "decision")):
            cur = {"t": r["t"], "events": []}
            out.append(cur)
        if k == "market":
            cur.setdefault("markets", []).append(r)
        elif k == "decision":
            cur["decision"] = r.get("decision") or {}
        elif k == "rejected":
            cur["rejected"] = r.get("reason")
        else:
            cur["events"].append(r)
    return out


def market_cells(r, sep):
    """Цена и баланс по каждой паре круга."""
    price, safe = [], []
    for m in r.get("markets") or []:
        name = m.get("pair") or "AXM/AUSD"
        sym2 = name.split("/")[-1]
        price.append(f"{name}: {human(m.get('out'))} {sym2}")
        safe.append(f"{name}: {human(m.get('bal1'))} / {human(m.get('bal2'))}")
    return sep.join(price), sep.join(safe)


def describe(msg):
    """Сообщение сейфу человеческими словами."""
    t = (msg or {}).get("trade") or msg or {}
    if "place_order" in t:
        p = t["place_order"]
        return (f"заявка: {human(p['amount'])} {p['input']} → не меньше "
                f"{human(p['min_output'])}")
    if "swap" in t:
        p = t["swap"]
        return (f"обмен: {human(p['amount'])} {p['input']} → не меньше "
                f"{human(p['min_output'])}")
    if "execute_order" in t:
        return f"исполнение заявки №{t['execute_order']['id']}"
    if "cancel_order" in t:
        return f"снятие заявки №{t['cancel_order']['id']}"
    return json.dumps(t, ensure_ascii=False)


def paid_in(v, unit="uaxm"):
    """Сколько заплачено за ответ в единице `unit`. BARTR и AXM не
    складываются: журналы без `denom` писались при оплате в AXM."""
    return int(v.get("paid") or 0) if (v.get("denom") or "uaxm") == unit else 0


def paid_text(axm, bartr):
    parts = ([f"{human(axm)} AXM"] if axm or not bartr else []) + (
        [f"{human(bartr)} BARTR"] if bartr else [])
    return " и ".join(parts)


def summary(rs):
    s = {"rounds": len(rs), "hold": 0, "place": 0, "swap": 0, "cancel": 0,
         "rejected": 0, "sent": 0, "dry": 0, "errors": 0, "paid": 0,
         "paid_bartr": 0,
         "verified": 0, "jobs": 0, "skipped": 0}
    for r in rs:
        d = r.get("decision") or {}
        a = d.get("action")
        if a in s:
            s[a] += 1
        if r.get("rejected"):
            s["rejected"] += 1
        v = d.get("verification") or {}
        if v.get("job_id") is not None:
            s["jobs"] += 1
            s["paid"] += paid_in(v)
            s["paid_bartr"] += paid_in(v, "ubartr")
            if v.get("verified") or v.get("verdict") == "confirmed":
                s["verified"] += 1
        for e in r["events"]:
            s["sent"] += e.get("kind") == "sent"
            s["dry"] += e.get("kind") == "dry_run"
            s["errors"] += e.get("kind") == "error"
            s["skipped"] += e.get("kind") == "skip"
    return s


def axm_usd(records):
    """Цена 1 AXM в долларах по последнему срезу пары AXM/стейблкоин в
    журнале (AUSD, BSC, TUSD …): сколько стейблкоина пул даёт за AXM."""
    for r in reversed(records):
        name = r.get("pair") or ""
        if r.get("kind") == "market" and name.split("/")[-1] in STABLES:
            probe, out = int(r.get("probe") or 0), int(r.get("out") or 0)
            if probe and out:
                return out / probe
    return None


def decision_hours(records):
    """Сколько часов работали узлы: по каждому вечеру (вопросы модели с
    перерывом меньше 2 ч) — от первого до последнего вопроса плюс 15 минут
    на подъём и проверку узлов."""
    ts = sorted(int(r["t"]) for r in records if r.get("kind") == "decision"
                and r.get("t") is not None)
    hours, start = 0.0, None
    for i, t in enumerate(ts):
        if start is None:
            start = t
        if i + 1 == len(ts) or ts[i + 1] - t > 2 * 3600:
            hours += (t - start) / 3600 + 0.25
            start = None
    return hours


def storozh_rent(path, day):
    """Сколько узлы на самом деле работали и стоили за день `day`
    (ГГГГ-ММ-ДД): сумма строк сторожа «⏹ Уничтожена …, работала X ч,
    ≈$Y». Узлы теперь поднимаются по сигналу, а не на 45 минут в день."""
    hours = usd = 0.0
    pat = re.compile(r"работала ([0-9.]+) ч, ≈\$([0-9.]+)")
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith(day) and "Уничтожена" in line:
                m = pat.search(line)
                if m:
                    hours += float(m.group(1))
                    usd += float(m.group(2))
    return hours, usd


def rent(records, usd_per_hour, hours=None, price=None, usd=None):
    """Аренда узлов за период в AXM: часы × $/час ÷ цена AXM (или
    готовая сумма `usd`, если она известна)."""
    if not usd_per_hour and usd is None:
        return None
    hours = decision_hours(records) if hours is None else hours
    price = price or axm_usd(records)
    if usd is None:
        usd = usd_per_hour * hours
    return {"hours": hours, "usd": usd, "axm_usd": price,
            "axm": round(usd / price * 1_000_000) if price else None}


def pnl(records):
    """Итог торговли за период журнала, в uaxm.

    Сейф оценивается в AXM: AXM на счёте, плюс AXM в своих открытых
    заявках, плюс токены пар по цене пула на КОНЕЦ периода — и на начало,
    и на конец. Так движение цены за час не выдаётся за прибыль: считается
    только то, что изменили сделки. Расходы — сколько потерял кошелёк
    агента (оплата модели и газ); если его баланса в журнале нет — сумма
    оплат модели и комиссий сделок из журнала. Нет срезов рынка — `None`.
    """
    placed = {}
    pending = {}
    first, last = {}, {}
    bal1 = []
    wallet = []
    paid = fees = tail = 0
    for r in records:
        k = r.get("kind")
        if k == "placed" and r.get("input") == "token1":
            placed[str(r.get("id"))] = int(r.get("amount") or 0)
            q = pending.get(r.get("pair"))
            if q:
                q.pop(0)
        elif k == "market":
            name = r.get("pair") or "AXM/AUSD"
            # Журнал до записей `placed`: номер новой заявки впервые виден
            # в срезе рынка, сумма — в отправленной заявке этой пары.
            for o in r.get("orders") or []:
                q = pending.get(name)
                if str(o) not in placed and q:
                    placed[str(o)] = q.pop(0)
            first.setdefault(name, r)
            last[name] = r
            bal1.append(int(r.get("bal1") or 0))
        elif k == "wallet":
            wallet.append(int(r.get("bal") or 0))
            tail = 0
        elif k == "sent":
            fees += int(r.get("fee") or 0)
            po = ((r.get("msg") or {}).get("trade") or {}).get("place_order")
            if po and po.get("input") == "token1":
                pending.setdefault(r.get("pair"), []).append(
                    int(po.get("amount") or 0))
        elif k == "decision":
            v = (r.get("decision") or {}).get("verification") or {}
            # BARTR куплен за AXM кошелька или сейфа раньше, и эта покупка
            # уже видна в их балансе; второй раз она не прибавляется.
            paid += paid_in(v)
            tail += paid_in(v)
    if not bal1:
        return None

    def locked(m):
        return sum(placed.get(str(o), 0) for o in m.get("orders") or [])

    def worth(n, name):
        # Токен по цене конца: probe uaxm дают out токена.
        m = last[name]
        probe, out = int(m.get("probe") or 0), int(m.get("out") or 0)
        return int(n) * probe // out if out else 0

    start = bal1[0] + sum(locked(m) + worth(m.get("bal2") or 0, n)
                          for n, m in first.items())
    end = bal1[-1] + sum(locked(m) + worth(m.get("bal2") or 0, n)
                         for n, m in last.items())
    if len(wallet) >= 2:
        # Вопрос модели после последнего среза кошелька ещё не виден в
        # балансе: добавляем его оплату.
        cost = wallet[0] - wallet[-1] + tail
        how = "по балансу кошелька агента"
    else:
        cost, how = paid + fees, "оплата модели и комиссии сделок из журнала"
    return {"start": start, "end": end, "trade": end - start,
            "cost": cost, "cost_how": how, "net": end - start - cost,
            "paid": paid, "fees": fees}


def signed(n):
    return ("+" if n > 0 else "−" if n < 0 else "") + human(abs(n))


def pnl_text(p):
    if not p:
        return "Итог: в журнале нет срезов рынка, считать не из чего."
    return (f"Итог периода: сейф {human(p['start'])} → {human(p['end'])} AXM "
            f"(сделки {signed(p['trade'])} AXM), расходы агента "
            f"{human(p['cost'])} AXM ({p['cost_how']}), "
            f"чистый результат {signed(p['net'])} AXM. " + rent_text(p) +
            "Токены оценены по цене пула на конец периода.")


def rent_text(p):
    """Хвост итога: аренда узлов. Пусто, если аренда не задана."""
    r = p.get("rent")
    if not r:
        return ""
    if r["axm"] is None:
        return (f"Аренда узлов: ${r['usd']:.2f} за {r['hours']:.1f} ч "
                "(цены AXM в журнале нет, в AXM не пересчитана). ")
    return (f"С арендой узлов (${r['usd']:.2f} за {r['hours']:.1f} ч ≈ "
            f"{human(r['axm'])} AXM по {r['axm_usd']:.6f} $/AXM): "
            f"{signed(p['net'] - r['axm'])} AXM. ")


def to_md(rs, title, p=None):
    s = summary(rs)
    out = [f"# {title}", "", pnl_text(p), "",
           f"Кругов: {s['rounds']}. Решения модели: ждать {s['hold']}, "
           f"заявка {s['place']}, обмен {s['swap']}, снятие {s['cancel']}. "
           f"Отвергнуто пределами: {s['rejected']}. Сделок в цепочке: "
           f"{s['sent']}, без отправки: {s['dry']}. Ответов модели с "
           f"подтверждением проверяющих: {s['verified']} из {s['jobs']}, "
           f"оплачено {paid_text(s['paid'], s['paid_bartr'])}. Кругов без вопроса модели "
           f"(цены не сдвинулись): {s['skipped']}.", "",
           "| Время | Цена 1 AXM | Сейф (AXM / токен) | Решение модели | Проверка | Итог |",
           "|---|---|---|---|---|---|"]
    for r in rs:
        d = r.get("decision") or {}
        v = d.get("verification") or {}
        price, safe = market_cells(r, "; ")
        dec = d.get("action", "")
        if d.get("pair"):
            dec += f" [{d['pair']}]"
        if d.get("reason"):
            dec += f": {d['reason']}"
        ver = (f"задание №{v['job_id']}, {v.get('verdict') or v.get('state')}"
               if v.get("job_id") is not None else "")
        res = []
        if r.get("rejected"):
            res.append(f"отвергнуто: {r['rejected']}")
        for e in r["events"]:
            k = e.get("kind")
            if k in ("sent", "dry_run"):
                res.append(("отправлено " if k == "sent" else "без отправки ")
                           + describe(e.get("msg"))
                           + (f" ({e['txhash']})" if e.get("txhash") else ""))
            elif k == "skip":
                res.append("модель не спрошена: " + str(e.get("reason")))
            elif k in ("error", "warn", "order_gone"):
                res.append(f"{k}: {e.get('text') or e.get('id')}")
        cells = [when(r["t"]), price, safe, dec, ver, "; ".join(res)]
        out.append("| " + " | ".join(c.replace("|", "/").replace("\n", " ")
                                     for c in cells) + " |")
    return "\n".join(out) + "\n"


CSS = """body{font:15px/1.5 system-ui,sans-serif;max-width:1100px;margin:32px auto;
padding:0 16px;color:#1d1d1f}h1{font-size:24px}table{border-collapse:collapse;
width:100%;font-size:13px}th,td{border-bottom:1px solid #e3e3e6;padding:6px 8px;
text-align:left;vertical-align:top}th{background:#f5f5f7}.k{display:inline-block;
margin:0 16px 12px 0}.k b{display:block;font-size:22px}.ok{color:#1a7f37}
.no{color:#b42318}code{font-size:12px;word-break:break-all}"""


def to_html(rs, title, p=None):
    s = summary(rs)
    esc = html.escape
    kpi = ([("Чистый результат", f"{signed(p['net'])} AXM"),
            ("Сделки", f"{signed(p['trade'])} AXM"),
            ("Расходы агента", f"{human(p['cost'])} AXM")] if p else []) + (
           [("С арендой узлов", f"{signed(p['net'] - p['rent']['axm'])} AXM")]
           if p and p.get("rent") and p["rent"]["axm"] is not None else []) + [
           ("Кругов", s["rounds"]), ("Сделок в цепочке", s["sent"]),
           ("Отвергнуто пределами", s["rejected"]),
           ("Ответов подтверждено", f"{s['verified']} из {s['jobs']}"),
           ("Оплачено за инференс", paid_text(s["paid"], s["paid_bartr"]))]
    rows = []
    for r in rs:
        d = r.get("decision") or {}
        v = d.get("verification") or {}
        price, safe = market_cells(r, "\n")
        res = []
        if r.get("rejected"):
            res.append(f'<span class="no">отвергнуто: {esc(r["rejected"])}'
                       "</span>")
        for e in r["events"]:
            k = e.get("kind")
            if k in ("sent", "dry_run"):
                tx = (f'<br><code>{esc(e["txhash"])}</code>'
                      if e.get("txhash") else "")
                res.append(f'<span class="ok">{"отправлено" if k == "sent" else "без отправки"}:'
                           f"</span> {esc(describe(e.get('msg')))}{tx}")
            elif k == "skip":
                res.append("модель не спрошена: " + esc(str(e.get("reason"))))
            elif k in ("error", "warn", "order_gone"):
                res.append(f"{esc(k)}: {esc(str(e.get('text') or e.get('id')))}")
        ver = ""
        if v.get("job_id") is not None:
            ok = v.get("verified") or v.get("verdict") == "confirmed"
            ver = (f'задание №{esc(str(v["job_id"]))}<br><span class="'
                   f'{"ok" if ok else "no"}">{esc(str(v.get("verdict") or v.get("state")))}'
                   f"</span><br>"
                   f"{paid_text(paid_in(v), paid_in(v, 'ubartr'))}")
        dec = f"<b>{esc(d.get('action', ''))}</b>"
        if d.get("pair"):
            dec += f" {esc(d['pair'])}"
        if d.get("reason"):
            dec += f"<br>{esc(d['reason'])}"
        rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in [
            esc(when(r["t"])),
            esc(price).replace("\n", "<br>"),
            esc(safe).replace("\n", "<br>"),
            dec, ver, "<br>".join(res)]) + "</tr>")
    first = when(rs[0]["t"]) if rs else ""
    last = when(rs[-1]["t"]) if rs else ""
    return f"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<title>{esc(title)}</title><style>{CSS}</style></head><body>
<h1>{esc(title)}</h1>
<p>Агент торгует из своего сейфа лимитными заявками на споте Axiome. Каждое
решение принимает модель через реестр проверяемого инференса: агент сам
платит за запрос, а проверяющие узлы подтверждают ответ. Решение исполняется,
только если укладывается в пределы сейфа и цикла. Период: {esc(first)} — {esc(last)} МСК.</p>
<p>{esc(pnl_text(p))}</p>
<div>{"".join(f'<div class="k"><b>{esc(str(v))}</b>{esc(k)}</div>' for k, v in kpi)}</div>
<table><tr><th>Время, МСК</th><th>Цена 1 AXM</th><th>Сейф (AXM / токен)</th>
<th>Решение модели</th><th>Проверка ответа</th><th>Итог</th></tr>
{"".join(rows)}</table></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("journal")
    ap.add_argument("-o", "--out")
    ap.add_argument("--md", action="store_true")
    ap.add_argument("--title", default="Торги ИИ-агента на споте Axiome")
    ap.add_argument("--rent-usd-hour", type=float, default=0,
                    help="аренда узлов, $ в час (0 — не считать)")
    ap.add_argument("--node-hours", type=float,
                    help="часы работы узлов (по умолчанию — по вопросам модели)")
    ap.add_argument("--storozh-log",
                    help="лог сторожа vast.ai: аренда по факту за --day")
    ap.add_argument("--day", help="день для --storozh-log, ГГГГ-ММ-ДД (UTC)")
    ap.add_argument("--axm-usd", type=float,
                    help="цена AXM в $ (по умолчанию — из пары к стейблкоину)")
    a = ap.parse_args()
    records = load(a.journal)
    rs = rounds([r for r in records if r.get("kind") not in ("wallet",
                                                              "placed")])
    p = pnl(records)
    if p:
        usd = hours = None
        if a.storozh_log and a.day:
            hours, usd = storozh_rent(a.storozh_log, a.day)
        p["rent"] = rent(records, a.rent_usd_hour,
                         hours if hours is not None else a.node_hours,
                         a.axm_usd, usd)
    text = to_md(rs, a.title, p) if a.md else to_html(rs, a.title, p)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
