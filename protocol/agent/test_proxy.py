#!/usr/bin/env python3
"""Прокси агента на подставной цепочке, через настоящий HTTP.

Проверяется то, из-за чего агент либо получает верный ответ, либо его
кошелёк платит зря:

  * сделка — та же, что у заказчика из командной строки
    (`client.submit_message`), монетой uaxm, и текст выложен ДО неё;
  * диалог OpenAI собирается в шаблон модели, хэш задания — от него;
  * в режиме `settled` ответ отдаётся только с вердиктом «подтверждён»,
    негодный и непроверенный не отдаются вовсе;
  * в режиме `answer` ответ отдаётся сразу, с `verified: false`;
  * потолок трат держится, а непрошедшая сделка его не съедает;
  * невзятое по сроку снимается;
  * при расчёте в BARTR токен уходит через `send`, а недостающее агент
    покупает сам — из кошелька или из сейфа, в пределах потолков;
  * реестр с расчётом не в uaxm и не в BARTR не обслуживается;
  * без токена API закрыт, если токен задан;
  * узлам текст отдаётся только по подписи участника задания.

Запуск:  python protocol/agent/test_proxy.py
"""

import base64
import json
import os
import sqlite3
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proxy   # noqa: E402
import chain   # noqa: E402
import sign    # noqa: E402

PARAMS = chain.Params(
    checks_required=1, pinned_model="Qwen/Qwen2.5-7B-Instruct",
    pinned_runtime="vllm-0.31.0", pinned_dtype="bfloat16",
    pinned_arch="sm_89", kernel_cache_hash="ab" * 32,
    settlement={"native": "uaxm"}, stake_unit={"native": "uaxm"},
    min_stake=300000, verifier_fee_bps=485, conformance_limit_micro=0,
    conformance_ref_hash="cd" * 32, conformance_lens=(1,),
    claim_ttl_seconds=600, check_ttl_seconds=3600, conformance_version=1)

TOKEN, POOL = "axm1bartr", "axm1pool"
#: Реестр после переключения: расчёт в BARTR, доля проверяющих 25%.
IN_BARTR = replace(PARAMS, settlement={"cw20": TOKEN}, verifier_fee_bps=2500)
ONE = 15_000_000   # один запрос: 12 BARTR узлу и 3 проверяющему

FAILS = []


def ok(cond, what):
    print(("ок   " if cond else "ПРОВАЛ ") + what)
    if not cond:
        FAILS.append(what)


class Chain:
    ChainUnavailable = chain.ChainUnavailable

    def __init__(self):
        self.jobs, self.nodes, self.params = {}, {}, PARAMS
        self.axm, self.bartr, self.rate = 100_000_000, 0, 9
        self.policy = {"pairs": [], "limits": []}

    def balance(self, rest, address, denom):
        return self.axm

    def query_smart(self, rest, contract, q):
        if "balance" in q:
            return {"balance": str(self.bartr)}
        if "info" in q:
            return {"token1_denom": {"native": "uaxm"},
                    "token2_denom": {"cw20": TOKEN}}
        if "token1_for_token2_price" in q:
            n = int(q["token1_for_token2_price"]["token1_amount"])
            return {"token2_amount": str(n * self.rate)}
        if "trade_policy" in q:
            return self.policy
        if "can_read_result" in q:
            return True
        raise AssertionError(q)

    def load_params(self, rest, contract):
        return self.params

    def load_job(self, rest, contract, job_id):
        return dict(self.jobs[int(job_id)])

    def job_or_none(self, rest, contract, job_id):
        return self.jobs.get(int(job_id))

    def load_executor(self, rest, contract, addr):
        return self.nodes.get(addr)


class Sender:
    """Подставной кошелёк. `script(job)` — что цепочка сделает с заданием
    после постановки: тест задаёт ход событий."""

    def __init__(self, ch, prompts, fail=False):
        self.ch, self.prompts, self.fail = ch, prompts, fail
        self.sent, self.next, self.seen_file = [], 1, None
        self.fail_swap = None

    def address(self):
        return "axm1agent"

    def send(self, msg, funds=None, contract=None):
        if self.fail:
            raise proxy.tx.TxFailed("insufficient funds")
        self.sent.append((msg, funds, contract))
        if "cancel_job" in msg:
            j = self.ch.jobs[msg["cancel_job"]["job_id"]]
            j.update(state="settled", guilty=None)
            return {"txhash": "CC"}
        swap = msg.get("swap") or (msg.get("trade") or {}).get("swap")
        if swap:
            if self.fail_swap:
                raise proxy.tx.TxFailed(self.fail_swap)
            self.ch.bartr += int(swap["min_output"])
            self.ch.axm -= int(swap.get("input_amount") or swap["amount"])
            return {"txhash": "SWAP"}
        if "send" in msg:
            self.ch.bartr -= int(msg["send"]["amount"])
            msg = json.loads(base64.b64decode(msg["send"]["msg"]))
        ph = msg["submit_job"]["prompt_hash"]
        self.seen_file = os.path.isfile(os.path.join(self.prompts,
                                                     f"{ph}.txt"))
        jid = self.next
        self.next += 1
        self.ch.jobs[jid] = {"state": "open", "prompt_hash": ph,
                             "client": "axm1agent", "executor": None,
                             "answer_hash": None, "guilty": None}
        return {"txhash": f"TX{jid}", "tx": {"events": [{"type": "wasm",
                "attributes": [{"key": "job_id", "value": str(jid)}]}]}}


class Cfg:
    def __init__(self, tmp, **kw):
        self.contract, self.key = "axm1reg", "agent"
        self.prompt_uri = "http://agent:8090"
        self.rest = "rest"
        self.prompts = os.path.join(tmp, "prompts")
        self.api_token = None
        self.price, self.max_spend, self.max_chars = 10000, 100000, 1000
        self.price_bartr, self.max_spend_bartr = 12_000_000, 150_000_000
        self.bartr, self.bartr_pool = TOKEN, POOL
        self.auto_buy, self.buy_requests = True, 5
        self.max_buy, self.gas_reserve = 20_000_000, 3_000_000
        self.buy_slippage_bps = 100
        self.open_timeout, self.wait, self.poll = 900, 60, 1
        self.mode, self.template = "settled", "auto"
        self.__dict__.update(kw)


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


def make(tmp, plan, fail=False, **kw):
    """`plan(ch, job_id, n)` — ход цепочки на n-м шаге ожидания."""
    ch = Chain()
    cfg = Cfg(tmp, **kw)
    store = proxy.Store(os.path.join(tmp, "a.sqlite"))
    snd = Sender(ch, cfg.prompts, fail)
    clock = Clock()
    steps = {}

    def sleep(sec):
        clock.t += sec
        for jid in list(ch.jobs):
            steps[jid] = steps.get(jid, 0) + 1
            plan(ch, jid, steps[jid])

    def fetch(job, sources, job_id):
        if job.get("answer_hash"):
            return {"answer": job["_answer"]}, "узел", []
        return None, None, ["нет"]

    p = proxy.Proxy(cfg, store, snd, chainmod=ch, fetch=fetch,
                    sources=lambda *a: ["узел"], now=clock, sleep=sleep)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.make_handler(p))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return p, ch, snd, srv, clock


def call(srv, method, path, body=None, token=None):
    url = f"http://127.0.0.1:{srv.server_address[1]}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def honest(answer):
    """Взяли, ответили, подтвердили."""
    def plan(ch, jid, n):
        j = ch.jobs[jid]
        if n == 1:
            j.update(state="claimed", executor="axm1node")
        elif n == 2:
            j.update(state="answered", answer_hash="h", _answer=answer)
        elif n == 3:
            j.update(state="settled", guilty=False)
    return plan


def guilty(ch, jid, n):
    j = ch.jobs[jid]
    if n == 1:
        j.update(state="answered", executor="axm1node", answer_hash="h",
                 _answer="подлог")
    elif n == 2:
        j.update(state="settled", guilty=True)


def nobody(ch, jid, n):
    pass


CHAT = {"model": "any", "messages": [
    {"role": "system", "content": "Отвечай кратко."},
    {"role": "user", "content": "Столица Франции?"}]}


def main():
    tmp = tempfile.mkdtemp()
    try:
        run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print(f"\nпровалов: {len(FAILS)}")
        return 1
    print("\nпрокси ведёт себя как задумано")
    return 0


def fresh(tmp, name):
    d = os.path.join(tmp, name)
    os.makedirs(d)
    return d


def test_background_collection(tmp):
    p, ch, _, srv, _ = make(fresh(tmp, "background"), honest("Paris"))
    try:
        status, started = call(srv, "POST", "/v1/jobs", {"prompt": "Capital?"})
        job_id = started["job_id"]
        ok(status == 202, "фоновый тест: заявка принята")
        plan = honest("Paris")
        for phase in (1, 2, 3):
            plan(ch, job_id, phase)
            p.collect_pending()
        saved = p.store.q("SELECT answer, done FROM jobs WHERE job_id=?", job_id)
        ok(saved == [("Paris", 1)], "ответ сохранён без GET от клиента")
        p.fetch = lambda *args: (None, None, ["relay expired"])
        status, job = call(srv, "GET", f"/v1/jobs/{job_id}")
        ok(status == 200 and job["verified"] and job["answer"] == "Paris",
           "API отдаёт сохранённый ответ после исчезновения файла на релеере")
    finally:
        srv.shutdown()
        srv.server_close()


def test_contract_account(tmp):
    token, account = "test-token", "axm1agentcontract"
    p, ch, snd, srv, _ = make(fresh(tmp, "nft-account"), honest("Paris"),
                               api_token=token, api_token_compat="previous-token",
                               agent_account=account)
    allowed = {snd.address()}

    def query(rest, contract, request):
        assert contract == account
        return request["can_read_result"]["address"] in allowed

    ch.query_smart = query
    try:
        status, started = call(srv, "POST", "/v1/jobs", {"prompt": "Capital?"}, token)
        ok(status == 202 and snd.sent[0][1:] == (None, account),
           "прокси платит через аккаунт с отдельной подписью за газ")
        job_id = started["job_id"]
        plan = honest("Paris")
        for phase in (1, 2, 3):
            plan(ch, job_id, phase)
            p.collect_pending()
        status, job = call(srv, "GET", f"/v1/jobs/{job_id}", token=token)
        ok(status == 200 and job["answer"] == "Paris",
           "прокси отдаёт сохранённый ответ разрешённому рантайму")
        status, _ = call(srv, "GET", f"/v1/jobs/{job_id}", token="previous-token")
        ok(status == 200, "действующий токен совместимости получает ответ")
        p.store.q("DELETE FROM jobs WHERE job_id=?", job_id)
        ch.jobs[job_id].update(client=account, price="10000", fee_total="1000")
        status, job = call(srv, "GET", f"/v1/jobs/{job_id}", token=token)
        ok(status == 200 and job["answer"] == "Paris" and job["verified"] and job["paid"] == 11000,
           "подтверждённое задание аккаунта читается при утрате локальной строки")
        ch.jobs[job_id]["client"] = "axm1other"
        status, _ = call(srv, "GET", f"/v1/jobs/{job_id}", token=token)
        ok(status == 404, "цепочка не позволяет прочитать чужое задание")
        allowed.clear()
        status, _ = call(srv, "GET", f"/v1/jobs/{job_id}", token="previous-token")
        ok(status == 403, "прежний API-токен не выдаёт сохранённый ответ после отзыва")
        status, _ = call(srv, "POST", "/v1/jobs", {"prompt": "Again?"}, token)
        ok(status == 403 and len(snd.sent) == 1, "отозванный рантайм не отправляет сделку")
    finally:
        srv.shutdown()
        srv.server_close()


def test_bartr(tmp):
    """Реестр берёт BARTR: агент платит им и докупает его сам."""
    def start(name, plan=nobody, **kw):
        p, ch, snd, srv, clock = make(fresh(tmp, name), plan, **kw)
        ch.params = IN_BARTR
        return p, ch, snd, srv, clock

    def ask(srv, text="x"):
        return call(srv, "POST", "/v1/jobs", {"prompt": text})

    # --- BARTR есть: только оплата -------------------------------------
    p, ch, snd, srv, _ = start("b1", honest("да"))
    ch.bartr = 2 * ONE
    code, r = call(srv, "POST", "/v1/completions", {"prompt": "x"})
    msg, funds, to = snd.sent[0]
    hook = json.loads(base64.b64decode(msg["send"]["msg"]))["submit_job"]
    ok(code == 200 and len(snd.sent) == 1 and to == TOKEN and funds is None
       and msg["send"]["contract"] == "axm1reg"
       and msg["send"]["amount"] == str(ONE) and hook["price"] == "12000000",
       "BARTR: send токена реестру, цена + 25%, без монет и без покупки")
    ok(r["verification"]["denom"] == "ubartr"
       and r["verification"]["paid"] == ONE, "оплата названа в ubartr")
    ok(p.store.spent(p.day(), "ubartr") == ONE
       and p.store.spent(p.day()) == 0, "траты в BARTR и AXM не смешаны")
    srv.shutdown()

    # --- BARTR нет: покупка на пять запросов и оплата ------------------
    p, ch, snd, srv, _ = start("b2")
    code, _ = ask(srv)
    msg, funds, to = snd.sent[0]
    n = int(msg["swap"]["input_amount"])
    ok(code == 202 and to == POOL and funds == f"{n}uaxm"
       and msg["swap"]["input_token"] == "Token1"
       and int(msg["swap"]["min_output"]) == n * 9 * 99 // 100
       and 5 * ONE <= int(msg["swap"]["min_output"]) < 5.2 * ONE,
       f"BARTR нет: куплено на пять запросов за {n} uaxm")
    ok("send" in snd.sent[1][0], "после покупки — оплата задания")
    ok(p.store.bought(p.day()) == n, "покупка записана в потолок")
    ask(srv, "y")
    ok(len(snd.sent) == 3, "второй запрос платит из купленного")
    code, h = call(srv, "GET", "/healthz")
    ok(h["denom"] == "ubartr" and h["per_request"] == ONE
       and h["bought_today_uaxm"] == n, "/healthz: цена и покупки")
    srv.shutdown()

    # --- покупать нельзя -------------------------------------------------
    for name, kw, axm, why in (
            ("b3", {"auto_buy": False}, 10**9, "AUTO_BUY"),
            ("b4", {"max_buy": 1_000_000}, 10**9, "MAX_BUY_AXM_DAY"),
            ("b5", {}, 3_500_000, "запаса на газ"),
            ("b6", {"max_spend_bartr": ONE - 1}, 10**9, "потолок трат")):
        p, ch, snd, srv, _ = start(name, **kw)
        ch.axm = axm
        code, r = ask(srv)
        ok(code == 402 and why in r["error"]["message"] and not snd.sent,
           f"без сделок, причина названа: {why} ({code})")
        srv.shutdown()

    # --- денег хватает не на пять, а на два запроса ----------------------
    p, ch, snd, srv, _ = start("b7", max_buy=4_000_000)
    code, _ = ask(srv)
    ok(code == 202 and snd.sent[0][0]["swap"]["input_amount"] == "4000000",
       "куплено сколько позволяет потолок, если на запрос хватает")
    srv.shutdown()

    # --- покупка сорвалась -----------------------------------------------
    for name, text, kept in (
            ("b8", "code=5: min output", False),
            ("b9", "AB: за 600 с не попала в блок", True)):
        p, ch, snd, srv, _ = start(name)
        snd.fail_swap = text
        code, _ = ask(srv)
        ok(code == 502 and len(snd.sent) == 1
           and bool(p.store.bought(p.day())) is kept
           and p.store.spent(p.day(), "ubartr") == 0,
           f"покупка сорвалась ({text}): задания нет, в потолке: {kept}")
        srv.shutdown()

    # --- сейф --------------------------------------------------------------
    def vault(name, policy, **kw):
        p, ch, snd, srv, clock = start(name, agent_account="axm1vault",
                                       api_token="t", **kw)
        ch.policy = policy(int(clock()) // 86400)
        code, r = call(srv, "POST", "/v1/jobs", {"prompt": "x"}, "t")
        srv.shutdown()
        return code, r, snd

    def limit(day, spent=0, per="10000000"):
        return {"pairs": [[POOL, {}]], "limits": [["native:uaxm", {
            "per_trade": per, "daily": "12000000", "day": day,
            "spent": str(spent)}]]}

    code, _, snd = vault("v1", limit)
    msg, funds, to = snd.sent[0]
    sw = msg.get("trade", {}).get("swap", {})
    ok(code == 202 and to == "axm1vault" and funds is None
       and sw.get("pool") == POOL and sw["input"] == "token1"
       and int(sw["amount"]) < 10_000_000, "сейф покупает BARTR сам")
    ok(snd.sent[1][0]["submit_job"]["price"] == "12000000"
       and snd.sent[1][1:] == (None, "axm1vault"),
       "сейфу уходит submit_job: чем платить, он решает сам")
    code, _, snd = vault("v2", lambda d: limit(d, per="2000000"))
    ok(code == 202
       and snd.sent[0][0]["trade"]["swap"]["amount"] == "2000000",
       "покупка урезана до предела сейфа на сделку")
    code, _, snd = vault("v3", lambda d: limit(d, spent=11_900_000))
    ok(code == 402 and not snd.sent, "суточный предел сейфа выбран: 402")
    code, _, snd = vault("v4", lambda d: limit(d - 1, spent=12_000_000))
    ok(code == 202, "вчерашний расход сейфа сегодня не мешает")
    code, r, snd = vault("v5", lambda d: {"pairs": [], "limits": []})
    ok(code == 402 and "set_pair" in r["error"]["message"] and not snd.sent,
       "пара не разрешена: 402 и что сделать владельцу")

    # --- реестр переключили на ходу ----------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "b10"), nobody)
    ask(srv)
    ch.params, ch.bartr, snd.fail = IN_BARTR, ONE, True
    c1, _ = ask(srv)
    snd.fail = False
    c2, r = ask(srv)
    ok(c1 == 502 and c2 == 202 and r["denom"] == "ubartr",
       "после отказа настройки реестра читаются заново")
    ok(call(srv, "GET", "/v1/jobs/1")[1]["denom"] == "uaxm",
       "прежнее задание по-прежнему в uaxm")
    srv.shutdown()

    # --- база прежней версии -------------------------------------------------
    path = os.path.join(fresh(tmp, "old"), "a.sqlite")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE jobs(job_id INTEGER PRIMARY KEY, prompt_hash "
               "TEXT, created REAL, day TEXT, total INTEGER, txhash TEXT, "
               "state TEXT, done INTEGER DEFAULT 0, guilty TEXT, executor "
               "TEXT, answer TEXT)")
    db.execute("INSERT INTO jobs(job_id,day,total) VALUES(1,'d',10485)")
    db.commit()
    db.close()
    proxy.Store(path)
    s = proxy.Store(path)
    ok(s.spent("d") == 10485 and s.spent("d", "ubartr") == 0,
       "база прежней версии читается, старые траты — в uaxm")


def run(tmp):
    test_bartr(tmp)
    test_background_collection(tmp)
    test_contract_account(tmp)
    # --- честный путь ----------------------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "1"),
                              honest(" Париж.<|im_end|>"))
    code, r = call(srv, "POST", "/v1/chat/completions", CHAT)
    ok(code == 200, f"честный ответ: 200 (было {code} {r})")
    ok(r.get("choices", [{}])[0].get("message", {}).get("content")
       == "Париж.", "ответ очищен от маркера конца реплики")
    v = r.get("verification", {})
    ok(v.get("verified") is True and v.get("verdict") == "confirmed",
       "ответ помечен подтверждённым")
    msg, funds, to = snd.sent[0]
    ok(funds == "10485uaxm" and to is None,
       f"платит кошелёк агента монетой uaxm: цена + 4,85% ({funds})")
    ok(snd.seen_file, "текст выложен ДО сделки")
    prompt = ("<|im_start|>system\nОтвечай кратко.<|im_end|>\n"
              "<|im_start|>user\nСтолица Франции?<|im_end|>\n"
              "<|im_start|>assistant\n")
    ok(msg["submit_job"]["prompt_hash"] == chain.text_hash(prompt),
       "хэш задания — от диалога в шаблоне Qwen")
    ok(msg["submit_job"]["prompt_uri"] == "http://agent:8090",
       "адрес текста — PROMPT_URI")
    ok(not os.listdir(p.cfg.prompts), "после вердикта текст стёрт")
    code, j = call(srv, "GET", "/v1/jobs/1")
    ok(code == 200 and j["answer"] == " Париж.<|im_end|>"
       and j["verified"], "задание читается и после закрытия")
    srv.shutdown()

    # --- негодный ответ --------------------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "2"), guilty)
    code, r = call(srv, "POST", "/v1/chat/completions", CHAT)
    ok(code == 502 and "негодным" in r["error"]["message"],
       f"негодный ответ не отдаётся: {code}")
    code, j = call(srv, "GET", "/v1/jobs/1")
    ok(j["answer"] is None and j["verdict"] == "guilty",
       "негодный ответ не хранится и не читается")
    srv.shutdown()

    # --- режим answer: сразу, но без подтверждения ----------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "3"), honest(" Париж."))
    body = dict(CHAT, verification="answer")
    code, r = call(srv, "POST", "/v1/chat/completions", body)
    v = r.get("verification", {})
    ok(code == 200 and v.get("verified") is False
       and v.get("state") == "answered",
       f"режим answer: ответ до вердикта, verified=false ({code})")
    srv.shutdown()

    # --- невзятое снимается ---------------------------------------------
    p, ch, snd, srv, clock = make(fresh(tmp, "4"), nobody, open_timeout=3)
    code, r = call(srv, "POST", "/v1/completions",
                   {"prompt": "Привет", "max_tokens": 10})
    ok(code == 504 and "без вердикта" in r["error"]["message"],
       f"невзятое снято, агенту 504 ({code})")
    ok(any("cancel_job" in m for m, _, _ in snd.sent),
       "отправлен cancel_job — деньги вернутся")
    srv.shutdown()

    # --- потолок трат ----------------------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "5"), honest("да"),
                              max_spend=21000)
    c1, _ = call(srv, "POST", "/v1/completions", {"prompt": "раз"})
    c2, _ = call(srv, "POST", "/v1/completions", {"prompt": "два"})
    c3, r3 = call(srv, "POST", "/v1/completions", {"prompt": "три"})
    ok(c1 == 200 and c2 == 200 and c3 == 402,
       f"потолок: два по 10485 прошли, третий 402 ({c1}, {c2}, {c3})")
    ok(len([m for m, _, _ in snd.sent if "submit_job" in m]) == 2,
       "сверх потолка сделка не отправлена")
    srv.shutdown()

    # --- непрошедшая сделка ----------------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "6"), nobody, fail=True)
    code, r = call(srv, "POST", "/v1/completions", {"prompt": "x"})
    ok(code == 502 and p.store.spent(p.day()) == 0,
       "сделка не прошла: 502, потолок не тронут")
    ok(not os.listdir(p.cfg.prompts), "текст несостоявшегося задания стёрт")
    srv.shutdown()

    # --- асинхронно ------------------------------------------------------
    p, ch, snd, srv, clock = make(fresh(tmp, "7"), honest("сорок два"))
    code, r = call(srv, "POST", "/v1/jobs", {"prompt": "Ответ?"})
    ok(code == 202 and r["job_id"] == 1, f"POST /v1/jobs: 202 и номер")
    for _ in range(3):
        p.sleep(1)
    code, j = call(srv, "GET", "/v1/jobs/1")
    ok(j["verified"] and j["answer"] == "сорок два",
       "GET /v1/jobs/N отдаёт подтверждённый ответ")
    srv.shutdown()

    # --- чужой расчёт ----------------------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "8"), nobody)
    ch.params = replace(PARAMS, settlement={"cw20": "axm1other"})
    code, r = call(srv, "POST", "/v1/completions", {"prompt": "x"})
    ok(code == 503 and not snd.sent,
       f"расчёт в чужом токене: отказ без сделки ({code})")
    srv.shutdown()

    # --- токен API -------------------------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "9"), honest("да"), api_token="s3")
    c1, _ = call(srv, "POST", "/v1/completions", {"prompt": "x"})
    c2, _ = call(srv, "POST", "/v1/completions", {"prompt": "x"}, token="s3")
    ok(c1 == 401 and c2 == 200, f"без токена 401, с токеном 200 ({c1}, {c2})")
    srv.shutdown()

    # --- неверные запросы ------------------------------------------------
    p, ch, snd, srv, _ = make(fresh(tmp, "10"), nobody)
    c1, _ = call(srv, "POST", "/v1/chat/completions",
                 {"messages": [{"role": "tool", "content": "x"}]})
    c2, _ = call(srv, "POST", "/v1/chat/completions",
                 dict(CHAT, stream=True))
    c3, _ = call(srv, "POST", "/v1/completions", {"prompt": "x" * 2000})
    ok(c1 == c2 == c3 == 400 and not snd.sent,
       f"неверные запросы — 400 без сделки ({c1}, {c2}, {c3})")
    code, m = call(srv, "GET", "/v1/models")
    ok(m["data"][0]["id"] == "Qwen/Qwen2.5-7B-Instruct",
       "/v1/models называет модель реестра")
    srv.shutdown()

    # --- раздача текста узлам --------------------------------------------
    p, ch, snd, srv, clock = make(fresh(tmp, "11"), nobody)
    call(srv, "POST", "/v1/jobs", {"prompt": "тайна"})
    ph = chain.text_hash("тайна")
    node_key = bytes.fromhex("11" * 32)
    other_key = bytes.fromhex("22" * 32)
    node = sign.address(sign.pubkey(node_key))
    ch.jobs[1].update(state="claimed", executor=node)
    path = f"/{ph}.txt"

    def hdr(key):
        return sign.headers_for(key, f"http://agent:8090{path}", clock())

    ok(p.authorize({}, path, ph) == (401, "signature required"),
       "без подписи — 401")
    ok(p.authorize(hdr(node_key), path, ph) is None,
       "исполнитель задания получает текст")
    ok(p.authorize(hdr(other_key), path, ph)[0] == 403,
       "посторонний — 403")
    srv.shutdown()

    # --- чем подписываются сделки ----------------------------------------
    base = {"CONTRACT": "axm1c", "SIGN_KEY": "k", "PROMPT_URI": "http://x"}
    cfg = proxy.Config(base)
    ok(cfg.signer == "python" and cfg.key is None,
       "по умолчанию подпись без axmd, KEY не нужен")
    snd = proxy.make_sender(cfg, bytes.fromhex("11" * 32))
    ok(isinstance(snd, proxy.wallet.Wallet) and snd.address() == node,
       "отправитель — свой, адрес из SIGN_KEY")
    try:
        proxy.Config(dict(base, SIGNER="axmd"))
        ok(False, "SIGNER=axmd без KEY — отказ при запуске")
    except SystemExit:
        ok(True, "SIGNER=axmd без KEY — отказ при запуске")
    try:
        proxy.Config(dict(base, SIGNER="ledger"))
        ok(False, "неизвестный SIGNER — отказ")
    except SystemExit:
        ok(True, "неизвестный SIGNER — отказ")


if __name__ == "__main__":
    raise SystemExit(main())
