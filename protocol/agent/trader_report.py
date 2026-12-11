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
import sys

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


def summary(rs):
    s = {"rounds": len(rs), "hold": 0, "place": 0, "swap": 0, "cancel": 0,
         "rejected": 0, "sent": 0, "dry": 0, "errors": 0, "paid": 0,
         "verified": 0, "jobs": 0}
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
            s["paid"] += int(v.get("paid") or 0)
            if v.get("verified") or v.get("verdict") == "confirmed":
                s["verified"] += 1
        for e in r["events"]:
            s["sent"] += e.get("kind") == "sent"
            s["dry"] += e.get("kind") == "dry_run"
            s["errors"] += e.get("kind") == "error"
    return s


def to_md(rs, title):
    s = summary(rs)
    out = [f"# {title}", "",
           f"Кругов: {s['rounds']}. Решения модели: ждать {s['hold']}, "
           f"заявка {s['place']}, обмен {s['swap']}, снятие {s['cancel']}. "
           f"Отвергнуто пределами: {s['rejected']}. Сделок в цепочке: "
           f"{s['sent']}, без отправки: {s['dry']}. Ответов модели с "
           f"подтверждением проверяющих: {s['verified']} из {s['jobs']}, "
           f"оплачено {human(s['paid'])} AXM.", "",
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


def to_html(rs, title):
    s = summary(rs)
    esc = html.escape
    kpi = [("Кругов", s["rounds"]), ("Сделок в цепочке", s["sent"]),
           ("Отвергнуто пределами", s["rejected"]),
           ("Ответов подтверждено", f"{s['verified']} из {s['jobs']}"),
           ("Оплачено за инференс", f"{human(s['paid'])} AXM")]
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
            elif k in ("error", "warn", "order_gone"):
                res.append(f"{esc(k)}: {esc(str(e.get('text') or e.get('id')))}")
        ver = ""
        if v.get("job_id") is not None:
            ok = v.get("verified") or v.get("verdict") == "confirmed"
            ver = (f'задание №{esc(str(v["job_id"]))}<br><span class="'
                   f'{"ok" if ok else "no"}">{esc(str(v.get("verdict") or v.get("state")))}'
                   f"</span><br>{human(v.get('paid') or 0)} AXM")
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
    a = ap.parse_args()
    rs = rounds(load(a.journal))
    text = to_md(rs, a.title) if a.md else to_html(rs, a.title)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
