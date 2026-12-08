#!/usr/bin/env python3
"""Табло для показа: один вопрос — от оплаты до выплат — с комментариями.

Только читает цепочку (REST), ключей не нужно. Запускается рядом с окном
Telegram; задаёте вопрос боту, а табло по шагам показывает, что делает
сеть, и в конце — сколько получил и потратил каждый кошелёк.

    python tablo.py --who "Бот-заказчик=axm1…" --who "Узел 1=axm1…" …

Деньги считаются двумя способами, и оба выводятся: «по контракту» — что
контракт обязан выплатить по своим правилам, и «по балансу» — насколько
изменился кошелёк на самом деле. Разница между ними — газ: плата сети за
транзакции, её получают валидаторы.
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "daemon"))
import chain  # noqa: E402

REST = "https://axm-lcd.trickle.pro"
CONTRACT = "axm106jyr6sdutlwhpng0q9qclxfn5kz20e3np594fyqx38fyzuw0xfs0mm3fm"
EXPLORER = "https://axiomechain.org"

if os.name == "nt":
    os.system("")  # включить ANSI-цвета в консоли Windows
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

B, DIM, G, Y, C, R, M, X = ("\033[1m", "\033[2m", "\033[32m", "\033[33m",
                            "\033[36m", "\033[31m", "\033[35m", "\033[0m")


def say(text="", color=""):
    print(f"{color}{text}{X}" if color else text, flush=True)


def note(text):
    """Комментарий для зрителя — серым, с отступом."""
    for line in text.strip("\n").splitlines():
        say(f"    {line}", DIM)


def stamp():
    return time.strftime("%H:%M:%S")


def short(addr):
    return f"{addr[:8]}…{addr[-4:]}" if addr else "—"


class Tablo:
    def __init__(self, rest, contract, who, usd, poll):
        self.rest, self.contract, self.usd, self.poll = rest, contract, usd, poll
        self.who = who                     # адрес -> имя
        self.cfg = chain.query_smart(rest, contract, {"config": {}})
        self.denom = chain.settlement_label(self.cfg["settlement"])
        self.total = {a: {"contract": 0, "real": 0} for a in who}

    # --- деньги ---------------------------------------------------------
    def name(self, addr):
        return self.who.get(addr, short(addr))

    def bal(self, addr):
        try:
            return chain.balance(self.rest, addr, self.denom)
        except chain.ChainUnavailable:
            return None

    def snapshot(self):
        return {a: self.bal(a) for a in self.who}

    def money(self, units):
        axm = units / 1e6
        s = f"{units:+,} {self.denom}".replace(",", " ")
        return f"{s}  ({axm:+.6f} AXM ≈ ${axm * self.usd:+.6f})"

    # --- показ ----------------------------------------------------------
    def intro(self):
        c = self.cfg
        say()
        say("══════════════════════════════════════════════════════════════", C)
        say("  ПРОВЕРЯЕМЫЙ ИНФЕРЕНС — один вопрос от оплаты до выплат", B + C)
        say("══════════════════════════════════════════════════════════════", C)
        note(f"""
Реестр (смарт-контракт) в сети Axiome: {self.contract}
Модель {c['pinned_model']}, {c['pinned_runtime']}, {c['pinned_dtype']}, карты класса {c['pinned_arch']}.
Каждый ответ перепроверяют {c['checks_required']} других узла. Проверяющим идёт {c['verifier_fee_bps'] / 100:g}% сверху цены.
Чтобы брать задания, узел вносит залог; за подмену ответа залог изымается.
Расчёт в {self.denom}; курс для пересчёта в доллары: 1 AXM ≈ ${self.usd}.""")
        say()
        say(f"[{stamp()}] Кошельки перед вопросом:", B)
        snap = self.snapshot()
        for a, v in snap.items():
            say(f"    {self.name(a):<16} {short(a)}   {v if v is not None else '?':>12} {self.denom}")
        return snap

    def wait_new_job(self, after):
        say()
        say(f"[{stamp()}] Ждём вопрос. Задайте его боту в Telegram.", Y)
        note("Бот — это заказчик: он платит за ответ из своего кошелька.")
        while True:
            try:
                jobs, _ = chain.jobs_page(self.rest, self.contract, after, 10)
            except chain.ChainUnavailable:
                jobs = []
            if jobs:
                return int(jobs[0]["job_id"]), jobs[0]["job"]
            time.sleep(self.poll)

    def job(self, jid):
        try:
            return chain.load_job(self.rest, self.contract, jid)
        except Exception:
            return None

    def follow(self, jid, snap):
        t0 = time.time()
        el = lambda: f"+{time.time() - t0:4.0f} с"
        j = self.job(jid) or {}
        price, fee = int(j.get("price", 0)), int(j.get("fee_total", 0))
        client = j.get("client")
        say()
        say(f"[{stamp()}] ① Вопрос №{jid} оплачен", B + G)
        say(f"    заказчик {self.name(client)} ({short(client)})")
        say(f"    цена ответа  {price:>10} {self.denom}   — получит исполнитель")
        say(f"    за проверку  {fee:>10} {self.denom}   — поделят проверяющие")
        note(f"""
Деньги не ушли никому: они заперты в контракте, пока ответ не проверят.
Сам вопрос в цепочку не попадает — только его хэш {j.get('prompt_hash', '')[:16]}…
Текст бот отдаёт по подписи и в шифре только узлу, взявшему задание.""")

        seen_state, seen_checks = j.get("state"), 0
        while True:
            j = self.job(jid) or j
            st = j.get("state")
            if st != seen_state and st == "claimed":
                say(f"[{stamp()}] {el()}  ② Задание взял исполнитель: {self.name(j.get('executor'))}", B + G)
                note("Узел с залогом первым забрал задание. Теперь у него есть время ответить.")
            if st == "answered" and seen_state in (None, "open", "claimed"):
                if seen_state != "claimed":
                    say(f"[{stamp()}] {el()}  ② Задание взял исполнитель: {self.name(j.get('executor'))}", B + G)
                say(f"[{stamp()}] {el()}  ③ Ответ готов: {j.get('answer_tokens')} токенов", B + G)
                note(f"""
Исполнитель прогнал модель на своей видеокарте и записал в цепочку
хэш ответа {str(j.get('answer_hash'))[:16]}… и хэш «отпечатка» вычисления
(вероятностей каждого токена) {str(j.get('logprobs_hash'))[:16]}….
Подменить ответ теперь нельзя: он сверяется с этими хэшами.""")
            seen_state = st if st else seen_state
            if st in ("answered", "settled"):
                try:
                    checks = chain.checks_of(self.rest, self.contract, jid)
                except chain.ChainUnavailable:
                    checks = []
                for c in checks[seen_checks:]:
                    same = c.get("logprobs_hash") == j.get("logprobs_hash")
                    seen_checks += 1
                    say(f"[{stamp()}] {el()}  ④ Проверка {seen_checks}/{self.cfg['checks_required']}: "
                        f"{self.name(c.get('checker'))} — "
                        + (f"{G}совпало{X}" if same else f"{R}НЕ совпало{X}")
                        + f", расхождение {c.get('divergence_micro')} микродолей", B)
                    if seen_checks == 1:
                        note("""
Другой узел, на такой же карте, независимо пересчитал «отпечаток» того же ответа.
Если исполнитель схитрил (другая модель, урезанное вычисление) — хэши не сойдутся.""")
            if st == "settled":
                break
            if st == "cancelled":
                say(f"[{stamp()}] {el()}  Задание отменено — деньги вернулись заказчику.", R)
                return
            time.sleep(self.poll)

        guilty = j.get("guilty")
        say(f"[{stamp()}] {el()}  ⑤ Вердикт и выплаты", B + G)
        if guilty:
            say("    исполнитель ВИНОВЕН: цена вернулась заказчику, залог изъят", R)
        else:
            note("Хэши совпали — ответ честный. Контракт сам разослал деньги.")

        checks = chain.checks_of(self.rest, self.contract, jid)
        share = fee // max(len(checks), 1)
        due = {}
        due[client] = due.get(client, 0) - price - fee + (fee - share * len(checks))
        if guilty:
            due[client] += price
        else:
            due[j["executor"]] = due.get(j["executor"], 0) + price
        for c in checks:
            due[c["checker"]] = due.get(c["checker"], 0) + share

        time.sleep(self.poll)  # балансы в REST догоняют блок
        now = self.snapshot()
        say()
        say(f"    {'кошелёк':<16} {'роль':<13} {'по контракту':>14} {'газ':>9} {'итого по балансу':>18}", B)
        role = {client: "заказчик"}
        if j.get("executor"):
            role[j["executor"]] = "исполнитель"
        for c in checks:
            role[c["checker"]] = "проверяющий"
        for a in self.who:
            if snap.get(a) is None or now.get(a) is None:
                continue
            real = now[a] - snap[a]
            d = due.get(a, 0)
            gas = d - real
            self.total[a]["contract"] += d
            self.total[a]["real"] += real
            col = G if real > 0 else (R if real < 0 else "")
            say(f"    {self.name(a):<16} {role.get(a, '—'):<13} {d:>+14,} {-gas:>+9,} "
                f"{col}{real:>+18,}{X}".replace(",", " "))
        say()
        ex = j.get("executor")
        if ex in now and snap.get(ex) is not None and not guilty:
            say(f"    Исполнитель заработал на этом ответе: {self.money(now[ex] - snap[ex])}", B + G)
        note(f"""
«По контракту» — что обязан выплатить контракт: цена исполнителю, по {share} каждому проверяющему.
«Газ» — плата сети за транзакции (взять, ответить, проверить, закрыть); её получают валидаторы.
Всё это видно в обозревателе: {EXPLORER} → контракт {short(self.contract)}, задание №{jid}.
Время от оплаты до выплат: {time.time() - t0:.0f} с.""")
        return now

    def summary(self, n):
        if n < 2:
            return
        say()
        say(f"    Итого за {n} вопросов:", B)
        for a, t in self.total.items():
            say(f"    {self.name(a):<16} {self.money(t['real'])}")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--rest", default=REST)
    p.add_argument("--contract", default=CONTRACT)
    p.add_argument("--who", action="append", default=[], metavar="ИМЯ=АДРЕС",
                   help="кошелёк для показа; можно несколько раз")
    p.add_argument("--usd", type=float, default=0.0014, help="курс: долларов за 1 AXM")
    p.add_argument("--poll", type=float, default=2.0, help="как часто спрашивать цепочку, с")
    p.add_argument("--from-job", type=int, default=None,
                   help="показать начиная с этого номера (по умолчанию — только новые)")
    a = p.parse_args()
    who = {}
    for w in a.who:
        n, _, addr = w.partition("=")
        who[addr.strip()] = n.strip()
    t = Tablo(a.rest, a.contract, who, a.usd, a.poll)
    snap = t.intro()
    if a.from_job is not None:
        after = a.from_job - 1
    else:
        after = chain.next_job(a.rest, a.contract) - 1
    n = 0
    try:
        while True:
            jid, _ = t.wait_new_job(after)
            snap = t.follow(jid, snap) or t.snapshot()
            after = jid
            n += 1
            t.summary(n)
    except KeyboardInterrupt:
        say()
        t.summary(max(n, 2) if n else 0)


if __name__ == "__main__":
    main()
