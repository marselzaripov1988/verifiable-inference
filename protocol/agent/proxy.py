#!/usr/bin/env python3
"""Прокси для автономного агента: OpenAI-совместимый API, оплата в BARTR или AXM.

Агент говорит с прокси как с любым OpenAI-совместимым сервером
(`/v1/chat/completions`), а прокси превращает каждый запрос в задание
реестра и **платит кошельком самого агента**. Чем платить, решает
реестр: при расчёте в BARTR прокси отправляет токен через `send`, а когда
BARTR не хватает, сам покупает его за AXM в пуле SPOT; при расчёте в AXM
`submit_job` уходит с монетой `uaxm`. Посредника с деньгами нет — ни
счёта у шлюза, ни баланса в базе: деньги лежат на адресе агента и
уходят прямо в реестр, а возвраты (снятое, непроверенное, негодное)
контракт шлёт туда же.

Чем это отличается от Telegram-бота (`../telegram/bot.py`), с которым у
прокси общая механика:

  * бот платит СВОИМ кошельком за людей — прокси стоит рядом с агентом
    и платит ЕГО кошельком; один прокси — один агент — один ключ;
  * вместо чата — HTTP, который понимает любой клиент OpenAI;
  * вместо дневного лимита на человека — потолок трат в сутки: агент
    автономен, и без потолка ошибка в его цикле опустошит кошелёк.

Что сохранено от бота без изменений, потому что это и есть протокол:

  * текст выкладывается ДО сделки и раздаётся узлам по `PROMPT_URI`
    только участникам задания (подпись запроса, ответ шифром);
  * ответ берётся у исполнителя и сверяется с обоими хэшами задания —
    тем же `client.fetch_answer`; прокси курьер, а не источник доверия;
  * «ответ получен» и «ответ подтверждён» не склеиваются: в режиме
    `settled` (по умолчанию) агент получает ответ только с вердиктом
    «подтверждён», а негодный и непроверенный не получает вовсе.

Запуск и настройка — README.md рядом.
"""

import http.server
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "daemon"))
sys.path.insert(0, os.path.join(HERE, "..", "telegram"))
import chain     # noqa: E402
import client    # noqa: E402
import delivery  # noqa: E402
import sign      # noqa: E402
import tx        # noqa: E402
import wallet    # noqa: E402
# Раздача текстов узлам и шаблоны диалога — те же, что у бота: две копии
# одного правила допуска разошлись бы, и одна из них отдавала бы лишнее.
from bot import CHAT_TEMPLATES, serve_prompts, template_for  # noqa: E402

#: Чем агент умеет платить: родной монетой и токеном BARTR. Реестр с
#: другим расчётом прокси не обслуживает. Цена и потолок трат заданы для
#: каждой единицы отдельно: 10000 uaxm и 10000 единиц BARTR — разные деньги,
#: и при переключении реестра одно число не должно молча стать другим.
DENOM = "uaxm"
BARTR_UNIT = "ubartr"
BARTR = "axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz"
#: Пул AXM/BARTR на SPOT: token1 — uaxm, token2 — BARTR.
BARTR_POOL = "axm1vxx9duyqfwzgf2896avp6lkfe60yd9e2467szgaxfu40w9lxdtfscrmakd"
#: Пробная сумма, по которой оценивается курс перед покупкой: 1 AXM.
PROBE = 1_000_000

#: Чем Qwen кончает реплику. Узел продолжает текст, и маркер конца
#: реплики может остаться в ответе — агенту он не нужен.
STOP_MARKERS = ("<|im_end|>", "<|endoftext|>")


# --- настройки ------------------------------------------------------------

class Config:
    """Всё из окружения. Без реестра, ключа и адреса раздачи — отказ при
    запуске, а не при первом запросе агента."""

    def __init__(self, env=os.environ):
        def need(k):
            v = env.get(k, "").strip()
            if not v:
                raise SystemExit(f"ОТКАЗ: не задан {k} (см. README.md)")
            return v
        self.contract = need("CONTRACT")
        self.agent_account = env.get("AGENT_ACCOUNT", "").strip() or None
        #: Файл с ключом агента (64 hex, `keytool.py`): подпись сделок,
        #: подпись запросов к узлам и расшифровка ответов.
        self.sign_key = need("SIGN_KEY")
        #: Чем подписывать сделки: `python` — сам прокси, ключом SIGN_KEY,
        #: через LCD (ничего ставить не нужно); `axmd` — утилитой цепочки,
        #: ключом KEY из её связки.
        self.signer = env.get("SIGNER", "python")
        if self.signer not in SIGNERS:
            raise SystemExit(f"SIGNER: одно из {', '.join(SIGNERS)}, а не "
                             f"{self.signer!r}")
        #: Имя ключа в связке axmd. Нужно только при SIGNER=axmd и должно
        #: давать тот же адрес, что SIGN_KEY.
        self.key = need("KEY") if self.signer == "axmd" else env.get("KEY")
        #: Адрес, по которому УЗЛЫ возьмут текст запроса. Снаружи, а не
        #: localhost: исполнитель стоит на чужой машине.
        self.prompt_uri = need("PROMPT_URI").rstrip("/")
        self.prompt_port = int(env.get("PROMPT_PORT", "8090"))
        #: За HTTPS-прокси на той же машине достаточно 127.0.0.1.
        self.prompt_host = env.get("PROMPT_HOST", "0.0.0.0")
        self.prompts = env.get("PROMPTS_DIR", "./prompts")
        #: API для агента. По умолчанию только с этой машины: кто достучится
        #: до порта, тратит деньги агента.
        self.api_host = env.get("API_HOST", "127.0.0.1")
        self.api_port = int(env.get("API_PORT", "8088"))
        self.api_token = env.get("API_TOKEN", "").strip() or None
        self.api_token_compat = env.get("API_TOKEN_COMPAT", "").strip() or None
        if (self.agent_account or self.api_host not in ("127.0.0.1", "localhost", "::1")) \
                and not self.api_token:
            raise SystemExit("ОТКАЗ: API открыт наружу (API_HOST="
                             f"{self.api_host}) без API_TOKEN — любой, кто "
                             "достучится, потратит кошелёк агента")
        self.rest = env.get("REST", "https://axm-lcd.trickle.pro")
        self.node = env.get("NODE", "https://api-chain.axiomechain.org")
        self.chain_id = env.get("CHAIN_ID", "axiome-3")
        self.gas_prices = env.get("GAS_PRICES", "0.0025uaxm")
        #: Сколько ждать, пока оплата задания попадёт в блок, с. В декабре
        #: 2026 axiome-3 включал сделки в блок за 2–5 минут, а 90 с
        #: хватало не всегда: прокси отвечал 502, хотя оплата позже
        #: проходила и задание висело без вопроса.
        self.tx_wait = int(env.get("TX_WAIT", "600"))
        self.home = env.get("AXMD_HOME") or None
        self.keyring = env.get("KEYRING_BACKEND", "test")
        #: Цена задания узлу, uaxm. Доля проверяющих — сверху, по цепочке.
        self.price = int(env.get("PRICE", "10000"))
        #: Потолок трат в сутки (UTC), uaxm: цена + доля, без газа.
        self.max_spend = int(env.get("MAX_SPEND_DAY", "1000000"))
        #: То же для реестра с расчётом в BARTR, в миллионных долях токена.
        #: 12 BARTR узлу: комиссии сети за ответ 1,07 AXM (задание №55), это
        #: 10 BARTR по курсу 28 декабря 2026, остальное — запас на курс.
        self.price_bartr = int(env.get("PRICE_BARTR", "12000000"))
        self.max_spend_bartr = int(env.get("MAX_SPEND_DAY_BARTR",
                                           "150000000"))
        self.bartr = env.get("BARTR_TOKEN", BARTR)
        self.bartr_pool = env.get("BARTR_POOL", BARTR_POOL)
        #: Покупать BARTR самому, когда его не хватает на запрос.
        self.auto_buy = env.get("AUTO_BUY", "1") not in ("0", "false", "no")
        #: На сколько запросов покупать разом: обмен сам стоит комиссии.
        self.buy_requests = max(1, int(env.get("BUY_REQUESTS", "5")))
        #: Потолок покупок в сутки (UTC), uaxm. Он же защищает от скачка
        #: цены BARTR: дороже потолка агент не купит.
        self.max_buy = int(env.get("MAX_BUY_AXM_DAY", "20000000"))
        self.buy_slippage_bps = int(env.get("BUY_SLIPPAGE_BPS", "100"))
        if not 0 <= self.buy_slippage_bps < 10000:
            raise SystemExit("BUY_SLIPPAGE_BPS: от 0 до 9999")
        #: Сколько uaxm не тратить на покупку: из них платится газ.
        self.gas_reserve = int(env.get("GAS_RESERVE", "3000000"))
        self.max_chars = int(env.get("MAX_CHARS", "8000"))
        #: Сколько ждать, пока задание возьмут; потом снять и вернуть деньги.
        self.open_timeout = int(env.get("OPEN_TIMEOUT", "900"))
        #: Сколько держать HTTP-запрос агента. Дальше — 504 с номером
        #: задания: задание живёт, ответ забирается `GET /v1/jobs/<номер>`.
        self.wait = int(env.get("WAIT_TIMEOUT", "1800"))
        self.poll = float(env.get("POLL", "5"))
        #: settled — отдавать ответ только с вердиктом «подтверждён»;
        #: answer — как только узел сдал ответ и он сошёлся с хэшами, с
        #: пометкой verified=false. Агент может выбрать на запрос.
        self.mode = env.get("MODE", "settled")
        if self.mode not in MODES:
            raise SystemExit(f"MODE: одно из {', '.join(MODES)}, а не "
                             f"{self.mode!r}")
        self.template = env.get("CHAT_TEMPLATE", "auto")
        if self.template != "auto" and self.template not in CHAT_TEMPLATES:
            raise SystemExit(f"CHAT_TEMPLATE: одно из auto, "
                             f"{', '.join(CHAT_TEMPLATES)}, а не "
                             f"{self.template!r}")
        self.db = env.get("DB", "./agent.sqlite")
        if self.agent_account:
            self.db = need("DB")
            if self.signer != "python":
                raise SystemExit("AGENT_ACCOUNT требует SIGNER=python")


MODES = ("settled", "answer")
SIGNERS = ("python", "axmd")


# --- хранилище ------------------------------------------------------------

class Store:
    """Задания агента. Не баланс: деньги лежат на кошельке, а здесь —
    что поставлено, что с ним и сколько потрачено за сутки."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.q("""CREATE TABLE IF NOT EXISTS jobs(
            job_id INTEGER PRIMARY KEY, prompt_hash TEXT, created REAL,
            day TEXT, total INTEGER, txhash TEXT, state TEXT,
            done INTEGER DEFAULT 0, guilty TEXT, executor TEXT,
            answer TEXT)""")
        # Базы до оплаты в BARTR: всё, что в них есть, оплачено в uaxm.
        if "unit" not in {c[1] for c in self.q("PRAGMA table_info(jobs)")}:
            self.q("ALTER TABLE jobs ADD COLUMN unit TEXT NOT NULL "
                   "DEFAULT 'uaxm'")
        self.q("""CREATE TABLE IF NOT EXISTS purchases(
            id INTEGER PRIMARY KEY, day TEXT, created REAL, axm INTEGER,
            txhash TEXT)""")

    def q(self, sql, *args):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.fetchall()

    def bind_account(self, account):
        """Keep cached answers scoped to the wallet that owns their jobs."""
        self.q("CREATE TABLE IF NOT EXISTS agent_identity (account TEXT PRIMARY KEY)")
        rows = self.q("SELECT account FROM agent_identity")
        if rows:
            if rows != [(account,)]:
                raise SystemExit("DB принадлежит другому аккаунту агента")
        elif account:
            if self.q("SELECT 1 FROM jobs LIMIT 1"):
                raise SystemExit("Для AGENT_ACCOUNT нужна отдельная DB")
            self.q("INSERT INTO agent_identity VALUES (?)", account)

    def bought(self, day):
        """Сколько uaxm ушло за сутки на покупку BARTR."""
        return int(self.q("SELECT COALESCE(SUM(axm),0) FROM purchases "
                          "WHERE day=?", day)[0][0])

    def spent(self, day, unit=DENOM):
        """Потрачено за сутки — по поставленным, вместе с возвращёнными.

        Возвраты не вычитаются нарочно: потолок защищает от сбоя в цикле
        агента, а сбой как раз и даёт поток снятых заданий."""
        r = self.q("SELECT COALESCE(SUM(total),0) FROM jobs WHERE day=? "
                   "AND unit=?", day, unit)
        return int(r[0][0])


# --- текст запроса --------------------------------------------------------

class BadRequest(Exception):
    pass


def render_chat(messages, template):
    """Диалог OpenAI → текст, который продолжит узел.

    Узел не ведёт диалог, а продолжает текст (`/v1/completions`), поэтому
    диалог собирается здесь в шаблон модели. Шаблон один на реестр:
    его задаёт модель, прибитая в цепочке. Хэш задания — от этого текста,
    и узлы с проверяющими считают ровно его.
    """
    if not isinstance(messages, list) or not messages:
        raise BadRequest("messages: нужен непустой список")
    if template == CHAT_TEMPLATES["none"]:
        parts = []
        for m in messages:
            parts.append(_content(m))
        return "\n\n".join(parts)
    out = []
    for m in messages:
        role = m.get("role") if isinstance(m, dict) else None
        if role not in ("system", "user", "assistant"):
            raise BadRequest(f"роль {role!r} не поддерживается: только "
                             f"system, user, assistant")
        out.append(f"<|im_start|>{role}\n{_content(m)}<|im_end|>\n")
    if messages[-1].get("role") == "assistant":
        raise BadRequest("последняя реплика должна быть не assistant")
    # Хвост шаблона — то, с чего начинается ответ модели: у qwen3 там ещё
    # пустой блок рассуждений.
    tail = template.split("{q}<|im_end|>\n", 1)[1]
    return "".join(out) + tail


def _content(m):
    c = m.get("content") if isinstance(m, dict) else None
    if isinstance(c, list):
        # Формат частей OpenAI: берётся только текст. Картинок модель
        # реестра не понимает, и отказ честнее молчаливого пропуска.
        texts = []
        for part in c:
            if not isinstance(part, dict) or part.get("type") != "text":
                raise BadRequest("поддерживаются только текстовые части")
            texts.append(str(part.get("text", "")))
        c = "".join(texts)
    if not isinstance(c, str):
        raise BadRequest("content: нужна строка")
    return c


def clean_answer(text):
    for s in STOP_MARKERS:
        i = text.find(s)
        if i >= 0:
            text = text[:i]
    return text.strip()


# --- работа с реестром ----------------------------------------------------

class Refused(Exception):
    """Запрос не поставлен — деньги не тронуты. `code` — HTTP-код."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def tx_uncertain(e):
    """Сделка могла пройти: ушла, но в блоке её не дождались, или связь
    оборвалась посреди отправки. Отказ контракта сюда не входит."""
    return ("не попала в блок" in str(e)
            or tx.classify(str(e)) == "retry"
            or not isinstance(e, tx.TxFailed))


class Proxy:
    def __init__(self, cfg, store, sender, chainmod=chain,
                 fetch=client.fetch_answer, sources=client.answer_sources,
                 now=time.time, sleep=time.sleep):
        self.cfg, self.store, self.sender, self.chain = (cfg, store, sender,
                                                         chainmod)
        self.agent_account = getattr(cfg, "agent_account", None)
        self.fetch, self.sources, self.now, self.sleep = (fetch, sources,
                                                          now, sleep)
        #: Одна сделка за раз: у кошелька один номер последовательности.
        #: Под тем же замком — проверка потолка, иначе два запроса разом
        #: оба прошли бы под ним и вместе его превысили.
        self.tx_lock = threading.Lock()
        self.job_locks = [threading.Lock() for _ in range(64)]
        self._params, self._params_at = None, 0
        #: Хэши, выложенные до сделки: между файлом и строкой в базе
        #: проходит сделка, и раздавать текст в это время уже нужно.
        self.pending = set()
        self.access = sign.Access(cfg.rest, cfg.contract, chainmod, now=now)

    def require_account_access(self):
        if self.agent_account and not self.access.account_may_read(
                self.agent_account, self.sender.address()):
            raise Refused(403, "рабочий ключ аккаунта отозван или истёк")

    def params(self):
        if not self._params or self.now() - self._params_at > 300:
            p = self.chain.load_params(self.cfg.rest, self.cfg.contract)
            if self.unit(p) is None:
                raise Refused(503, f"реестр берёт оплату в "
                                   f"{chain.settlement_label(p.settlement)},"
                                   f" а агент платит только в AXM или BARTR")
            self._params, self._params_at = p, self.now()
        return self._params

    # --- чем платить ------------------------------------------------------

    def unit(self, p):
        """Единица расчёта реестра или None, если агент так не платит."""
        if p.settlement == {"native": DENOM}:
            return DENOM
        if p.settlement == {"cw20": self.cfg.bartr}:
            return BARTR_UNIT
        return None

    def tariff(self, p):
        """(единица, цена узлу, потолок трат в сутки)."""
        if self.unit(p) == BARTR_UNIT:
            return BARTR_UNIT, self.cfg.price_bartr, self.cfg.max_spend_bartr
        return DENOM, self.cfg.price, self.cfg.max_spend

    def payer(self):
        """С чьего адреса уходят деньги: сейф агента или его кошелёк."""
        return self.agent_account or self.sender.address()

    def bartr_balance(self):
        return int(self.chain.query_smart(
            self.cfg.rest, self.cfg.bartr,
            {"balance": {"address": self.payer()}})["balance"])

    def _quote(self, axm):
        """Сколько BARTR пул даёт за `axm` uaxm, комиссия пула учтена."""
        return int(self.chain.query_smart(
            self.cfg.rest, self.cfg.bartr_pool,
            {"token1_for_token2_price": {"token1_amount": str(axm)}}
        )["token2_amount"])

    def _vault_room(self):
        """Сколько uaxm сейф разрешает потратить на этот обмен сейчас."""
        policy = self.chain.query_smart(self.cfg.rest, self.agent_account,
                                        {"trade_policy": {}})
        if self.cfg.bartr_pool not in {p[0] for p in policy["pairs"]}:
            raise Refused(402, "сейф не разрешает пару AXM/BARTR: владелец "
                               "должен добавить её (set_pair)")
        limit = dict(map(tuple, policy["limits"])).get(f"native:{DENOM}")
        if limit is None:
            raise Refused(402, "в сейфе нет предела трат AXM: владелец "
                               "должен задать его (set_limit)")
        spent = (int(limit["spent"])
                 if int(limit["day"]) == int(self.now()) // 86400 else 0)
        return min(int(limit["per_trade"]), int(limit["daily"]) - spent)

    def ensure_bartr(self, total):
        """Купить BARTR на SPOT, если на запрос ценой `total` не хватает.

        Вызывается под `tx_lock`. Покупается сразу на `buy_requests`
        запросов, но не больше потолка в сутки и того, что есть. Если и
        этого мало даже на один запрос, сделки нет вовсе: половина покупки
        запрос не оплатит, а комиссию за неё возьмут."""
        have = self.bartr_balance()
        if have >= total:
            return
        cfg = self.cfg
        lack = f"BARTR не хватает: есть {have}, запрос стоит {total}"
        if not cfg.auto_buy:
            raise Refused(402, f"{lack}, а автопокупка выключена (AUTO_BUY)")
        info = self.chain.query_smart(cfg.rest, cfg.bartr_pool, {"info": {}})
        if (info.get("token1_denom") != {"native": DENOM}
                or info.get("token2_denom") != {"cw20": cfg.bartr}):
            raise Refused(503, "BARTR_POOL — не пул AXM/BARTR")
        rate = self._quote(PROBE)
        if rate <= 0:
            raise Refused(503, "пул AXM/BARTR ничего не даёт за AXM")
        keep = 10000 - cfg.buy_slippage_bps
        # Запас 2% сверх допуска: на большей сумме курс хуже пробного.
        want = (total * cfg.buy_requests - have) * PROBE * 10200 // (
            rate * keep) + 1
        day = self.day()
        axm = self.chain.balance(cfg.rest, self.payer(), DENOM)
        room = {"потолок покупок в сутки (MAX_BUY_AXM_DAY)":
                cfg.max_buy - self.store.bought(day)}
        if self.agent_account:
            room["остаток AXM в сейфе"] = axm
            room["предел сейфа на AXM"] = self._vault_room()
        else:
            room["остаток AXM без запаса на газ"] = axm - cfg.gas_reserve
        why = min(room, key=room.get)
        amount = min(want, room[why])
        min_output = (self._quote(amount) * keep // 10000
                      if amount > 0 else 0)
        if min_output <= 0 or have + min_output < total:
            raise Refused(402, f"{lack}, а купить нужное не даёт {why}: "
                               f"{max(0, room[why])} {DENOM}")
        if self.agent_account:
            args = ({"trade": {"swap": {
                "pool": cfg.bartr_pool, "input": "token1",
                "amount": str(amount), "min_output": str(min_output)}}},
                None, self.agent_account)
        else:
            args = ({"swap": {
                "input_token": "Token1", "input_amount": str(amount),
                "min_output": str(min_output)}},
                f"{amount}{DENOM}", cfg.bartr_pool)
        # Запись — ДО сделки: если её исход останется неизвестен, потолок
        # считает деньги потраченными.
        self.store.q("INSERT INTO purchases(day,created,axm) VALUES(?,?,?)",
                     day, self.now(), amount)
        row = self.store.q("SELECT MAX(id) FROM purchases")[0][0]
        msg, funds, to = args
        try:
            res = self.sender.send(msg, funds=funds, contract=to)
        except Exception as e:
            if not tx_uncertain(e):
                self.store.q("DELETE FROM purchases WHERE id=?", row)
            raise Refused(502, f"покупка BARTR не прошла: {str(e)[:300]}")
        self.store.q("UPDATE purchases SET txhash=? WHERE id=?",
                     res.get("txhash"), row)
        print(f"куплено не меньше {min_output} {BARTR_UNIT} за {amount} "
              f"{DENOM}: {res.get('txhash')}", file=sys.stderr)

    def job_unit(self, job_id):
        return self.store.q("SELECT unit FROM jobs WHERE job_id=?",
                            job_id)[0][0]

    def day(self):
        return time.strftime("%Y-%m-%d", time.gmtime(self.now()))

    def template(self):
        return template_for(self.cfg.template, self.params().pinned_model)

    # --- раздача текста узлам ---------------------------------------------

    def active_hashes(self):
        rows = self.store.q("SELECT prompt_hash FROM jobs WHERE done=0")
        return {r[0] for r in rows} | set(self.pending)

    def authorize(self, headers, path, ph):
        """Кому отдавать текст: None — отдать, иначе (код, причина)."""
        try:
            who = sign.requester(headers, path, self.now(), self.access.hrp)
        except sign.Unsigned:
            return 401, "signature required"
        except sign.BadSignature:
            return 403, "bad signature"
        for (job_id,) in self.store.q("SELECT job_id FROM jobs WHERE "
                                      "prompt_hash=? AND done=0", ph):
            try:
                job = self.access.job(job_id)
            except chain.ChainUnavailable:
                return 503, "chain unavailable"
            if self.access.may_read("prompt", job, who)[0]:
                return None
        return 403, "not a job participant"

    def _path(self, ph):
        return os.path.join(self.cfg.prompts, f"{ph}.txt")

    def forget(self, job_id):
        """Задание закрыто: стереть текст, если он не нужен другому."""
        rows = self.store.q("SELECT prompt_hash FROM jobs WHERE job_id=?",
                            job_id)
        ph = rows[0][0] if rows else None
        if ph and ph not in self.active_hashes():
            try:
                os.remove(self._path(ph))
            except FileNotFoundError:
                pass

    def purge(self):
        """При запуске: стереть тексты, не нужные заданиям в работе."""
        keep = self.active_hashes()
        n = 0
        if os.path.isdir(self.cfg.prompts):
            for name in os.listdir(self.cfg.prompts):
                m = re.fullmatch(r"([0-9a-f]{64})\.txt", name)
                if m and m.group(1) not in keep:
                    os.remove(os.path.join(self.cfg.prompts, name))
                    n += 1
        return n

    # --- постановка -------------------------------------------------------

    def submit(self, prompt):
        """Поставить задание. (номер, сделка, сколько заплачено)."""
        if not prompt.strip():
            raise Refused(400, "запрос пустой")
        if len(prompt) > self.cfg.max_chars:
            raise Refused(400, f"запрос длиннее {self.cfg.max_chars} "
                               f"символов")
        p = self.params()
        unit, price, cap = self.tariff(p)
        _, _, total = client.totals(p, price)
        ph = chain.text_hash(prompt)
        os.makedirs(self.cfg.prompts, exist_ok=True)
        with self.tx_lock:
            day = self.day()
            spent = self.store.spent(day, unit)
            if spent + total > cap:
                raise Refused(402, f"потолок трат на сутки: потрачено "
                                   f"{spent}, задание стоит {total}, потолок "
                                   f"{cap} {unit}")
            if unit == BARTR_UNIT:
                self.ensure_bartr(total)
            # Текст — ДО сделки: задание возьмут сразу.
            with open(self._path(ph), "w", encoding="utf-8",
                      newline="") as f:
                f.write(prompt)
            self.pending.add(ph)
            msg, funds, to = client.submit_message(p, ph, price,
                                                   self.cfg.prompt_uri)
            try:
                if self.agent_account:
                    # The outer signer pays gas. The contract pays the
                    # registry and picks AXM or CW20 itself, so it always
                    # gets a plain submit_job.
                    msg = {"submit_job": {"prompt_hash": ph,
                                          "prompt_uri": self.cfg.prompt_uri,
                                          "price": str(price)}}
                    res = self.sender.send(msg, contract=self.agent_account)
                else:
                    if to:
                        msg["send"]["contract"] = self.cfg.contract
                    res = self.sender.send(msg, funds=funds, contract=to)
            except Exception as e:
                # Отказ мог означать, что реестр переключили или сменили
                # долю: следующий запрос прочитает настройки заново.
                self._params = None
                self.pending.discard(ph)
                if ph not in self.active_hashes():
                    os.remove(self._path(ph))
                raise Refused(502, f"сделка не прошла: {str(e)[:300]}")
            job_id = tx.attribute(res.get("tx"), "job_id")
            if job_id is None:
                # Деньги, возможно, ушли — потолок считает их потраченными.
                self.store.q("INSERT INTO jobs(job_id,prompt_hash,created,"
                             "day,total,txhash,state,unit,done) "
                             "VALUES(?,?,?,?,?,?,?,?,1)",
                             -int(self.now() * 1000), ph, self.now(), day,
                             total, res.get("txhash"), "unknown", unit)
                self.pending.discard(ph)
                raise Refused(502, f"сделка {res.get('txhash')} прошла, но "
                                   f"номера задания в ней нет")
            job_id = int(job_id)
            self.store.q("INSERT INTO jobs(job_id,prompt_hash,created,day,"
                         "total,txhash,state,unit) VALUES(?,?,?,?,?,?,?,?)",
                         job_id, ph, self.now(), day, total,
                         res.get("txhash"), "open", unit)
            self.pending.discard(ph)
        return job_id, res.get("txhash"), total

    # --- присмотр за заданием ---------------------------------------------

    def collect_pending(self):
        """Advance jobs even when no API client is connected."""
        # The relay retains settled results for one day by default. Retry
        # beyond that window briefly, then leave old jobs to manual inspection.
        cutoff = self.now() - 2 * 86400
        rows = self.store.q(
            "SELECT job_id FROM jobs WHERE done=0 "
            "AND (state != 'settled' OR created >= ?) ORDER BY job_id", cutoff,
        )
        for (job_id,) in rows:
            try:
                self.step(job_id)
            except Exception as exc:
                print(f"collect job {job_id}: {exc}", file=sys.stderr)

    def collect_forever(self):
        while True:
            self.collect_pending()
            self.sleep(max(5, self.cfg.poll))

    def step(self, job_id):
        # HTTP reads, synchronous requests and the collector share job state.
        with self.job_locks[job_id % len(self.job_locks)]:
            return self._step(job_id)

    def recover_settled_job(self, job_id):
        # A previous runtime may have settled this job before its local DB was lost.
        if not self.agent_account:
            return None
        try:
            job = self.chain.job_or_none(self.cfg.rest, self.cfg.contract, job_id)
        except chain.ChainUnavailable as exc:
            raise Refused(503, "история аккаунта недоступна") from exc
        if not job or job["client"] != self.agent_account or job["state"] != "settled":
            return None
        guilty = job.get("guilty")
        answer = None
        if guilty is False and job.get("answer_hash"):
            bundle, _, _ = self.fetch(
                job, self.sources(self.cfg.rest, self.cfg.contract, job, ()), job_id,
            )
            if bundle is not None:
                answer = bundle["answer"]
        verdict = {True: "guilty", False: "confirmed", None: "no_verdict"}[guilty]
        return {"job_id": job_id, "state": "settled", "verdict": verdict,
                "executor": job.get("executor"), "txhash": None,
                "paid": int(job["price"]) + int(job["fee_total"]),
                # В задании единицы нет: берётся нынешняя единица реестра.
                "denom": self.unit(self.params()),
                "verified": guilty is False, "answer": answer}

    def _step(self, job_id):
        """Один шаг по заданию: прочитать цепочку, забрать ответ, снять
        невзятое по сроку. Возвращает состояние для агента."""
        rows = self.store.q("SELECT created,total,txhash,done,answer,state,"
                            "guilty,executor,unit FROM jobs WHERE job_id=?",
                            job_id)
        if not rows:
            recovered = self.recover_settled_job(job_id)
            if recovered is not None:
                return recovered
            raise Refused(404, f"задание {job_id} ставил не этот прокси")
        created, total, txhash, done, answer, state, guilty, executor, \
            unit = rows[0]
        if not done:
            try:
                job = self.chain.load_job(self.cfg.rest, self.cfg.contract,
                                          job_id)
            except chain.ChainUnavailable:
                job = None
            if job is not None:
                state = str(job.get("state", "")).lower()
                executor = job.get("executor")
                g = job.get("guilty")
                guilty = None if g is None else ("1" if g else "0")
                if job.get("answer_hash") and answer is None:
                    b, _, why = self.fetch(
                        job, self.sources(self.cfg.rest, self.cfg.contract,
                                          job, ()), job_id)
                    if b is not None:
                        answer = b["answer"]
                if state == "open" and not self.agent_account and \
                        self.now() - created > self.cfg.open_timeout:
                    if self.cancel(job_id):
                        state, guilty = "settled", None
                # Закрыто, а ответ подтверждён, но не забран — держать
                # задание открытым: следующий шаг попробует снова.
                done = int(state == "settled" and not (
                    guilty == "0" and answer is None))
                self.store.q("UPDATE jobs SET state=?,guilty=?,executor=?,"
                             "answer=?,done=? WHERE job_id=?", state, guilty,
                             executor, answer, done, job_id)
                if done:
                    if guilty != "0":
                        # Негодный и непроверенный ответ не хранится:
                        # отдавать его агенту нельзя, а держать — незачем.
                        answer = None
                        self.store.q("UPDATE jobs SET answer=NULL WHERE "
                                     "job_id=?", job_id)
                    self.forget(job_id)
        verdict = {"1": "guilty", "0": "confirmed"}.get(
            guilty, "no_verdict" if state == "settled" else None)
        return {"job_id": job_id, "state": state, "verdict": verdict,
                "executor": executor, "txhash": txhash, "paid": total,
                "denom": unit, "verified": verdict == "confirmed",
                "answer": answer if (verdict == "confirmed" or
                                     verdict is None) else None}

    def cancel(self, job_id):
        try:
            with self.tx_lock:
                self.sender.send({"cancel_job": {"job_id": int(job_id)}})
            return True
        except tx.TxFailed as e:
            # Гонка: узел мог взять задание в ту же секунду.
            print(f"cancel {job_id}: {e}", file=sys.stderr)
            return False

    def wait(self, job_id, mode, timeout):
        """Ждать, пока задание дойдёт до того, что нужно агенту."""
        end = self.now() + timeout
        while True:
            s = self.step(job_id)
            if s["state"] == "settled" and (s["verdict"] != "confirmed"
                                            or s["answer"] is not None):
                return s
            if mode == "answer" and s["answer"] is not None:
                return s
            if self.now() >= end:
                return s
            self.sleep(self.cfg.poll)


# --- HTTP для агента --------------------------------------------------------

def completion_body(kind, s, model, created):
    """Ответ в форме OpenAI плюс поле `verification` — что с заданием."""
    text = clean_answer(s["answer"] or "")
    verification = {k: s[k] for k in ("job_id", "state", "verdict",
                                       "executor", "txhash", "paid",
                                       "denom")}
    verification["verified"] = s["verified"]
    base = {"id": f"vi-{s['job_id']}", "created": int(created),
            "model": model, "verification": verification,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0}}
    if kind == "chat":
        base.update(object="chat.completion", choices=[{
            "index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": text}}])
    else:
        base.update(object="text_completion", choices=[{
            "index": 0, "finish_reason": "stop", "text": text,
            "logprobs": None}])
    return base


def failure(s):
    """Задание закрыто без годного ответа: (код, текст)."""
    if s["verdict"] == "guilty":
        return 502, (f"задание {s['job_id']}: проверяющие признали ответ "
                     f"негодным, цена возвращена на кошелёк агента")
    if s["verdict"] == "no_verdict":
        return 504, (f"задание {s['job_id']}: закрыто без вердикта (не взяли "
                     f"или проверки не собрались в срок), деньги возвращены")
    return 504, (f"задание {s['job_id']} ещё в работе ({s['state']}): "
                 f"ответ заберите GET /v1/jobs/{s['job_id']}")


def make_handler(proxy, *, client_authenticated=False):
    cfg = proxy.cfg

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if proxy.agent_account:
                self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, code, text, extra=None):
            err = {"message": text, "type": "vi_error", "code": code}
            if extra:
                err.update(extra)
            self._send(code, {"error": err})

        def _authed(self):
            got = self.headers.get("Authorization", "").encode()
            tokens = (cfg.api_token, getattr(cfg, "api_token_compat", None))
            if not client_authenticated and cfg.api_token and not any(
                    secrets.compare_digest(got, f"Bearer {value}".encode())
                    for value in tokens if value):
                self._error(401, "нужен заголовок Authorization: Bearer <API_TOKEN>")
                return False
            try:
                proxy.require_account_access()
            except Refused as e:
                self._error(e.code, str(e))
                return False
            except chain.ChainUnavailable:
                self._error(503, "права аккаунта недоступны")
                return False
            return True

        def _json(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4 * cfg.max_chars + 65536:
                raise BadRequest("тело запроса слишком велико")
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                raise BadRequest("тело — не JSON")
            if not isinstance(d, dict):
                raise BadRequest("тело — не объект JSON")
            return d

        def do_GET(self):
            if self.path == "/healthz":
                return self._health()
            if not self._authed():
                return
            if self.path == "/v1/models":
                p = proxy.params()
                return self._send(200, {"object": "list", "data": [{
                    "id": p.pinned_model, "object": "model",
                    "owned_by": "verifiable-inference"}]})
            m = re.fullmatch(r"/v1/jobs/(\d+)", self.path)
            if m:
                try:
                    result = proxy.step(int(m.group(1)))
                except Refused as e:
                    return self._error(e.code, str(e))
                if self._authed():
                    return self._send(200, result)
                return
            self._error(404, "нет такого пути")

        def _health(self):
            try:
                p = proxy.params()
                unit, price, cap = proxy.tariff(p)
                _, fee, total = client.totals(p, price)
                self._send(200, {
                    "ok": True, "agent": proxy.agent_account or proxy.sender.address(),
                    "contract": cfg.contract, "model": p.pinned_model,
                    "price": price, "verifier_fee": fee,
                    "per_request": total, "denom": unit,
                    "spent_today": proxy.store.spent(proxy.day(), unit),
                    "max_spend_day": cap,
                    "bought_today_uaxm": proxy.store.bought(proxy.day())})
            except Exception as e:
                self._send(503, {"ok": False, "error": str(e)[:300]})

        def do_POST(self):
            if not self._authed():
                self.close_connection = True
                return
            try:
                d = self._json()
                if self.path == "/v1/chat/completions":
                    prompt = render_chat(d.get("messages"), proxy.template())
                    kind = "chat"
                elif self.path == "/v1/completions":
                    prompt = d.get("prompt")
                    if isinstance(prompt, list) and len(prompt) == 1:
                        prompt = prompt[0]
                    if not isinstance(prompt, str):
                        raise BadRequest("prompt: нужна строка")
                    kind = "text"
                elif self.path == "/v1/jobs":
                    # Без ожидания: агент сам спрашивает GET /v1/jobs/N.
                    if "messages" in d:
                        prompt = render_chat(d["messages"], proxy.template())
                    else:
                        prompt = d.get("prompt")
                        if not isinstance(prompt, str):
                            raise BadRequest("нужен prompt или messages")
                    job_id, txhash, total = proxy.submit(prompt)
                    return self._send(202, {"job_id": job_id,
                                            "txhash": txhash, "paid": total,
                                            "denom": proxy.job_unit(job_id)})
                else:
                    return self._error(404, "нет такого пути")
                if d.get("stream"):
                    raise BadRequest("stream не поддерживается: ответ "
                                     "отдаётся целиком, после сверки")
                mode = d.get("verification", cfg.mode)
                if mode not in MODES:
                    raise BadRequest(f"verification: одно из "
                                     f"{', '.join(MODES)}")
                job_id, txhash, total = proxy.submit(prompt)
                created = proxy.now()
                s = proxy.wait(job_id, mode, cfg.wait)
                if s["answer"] is None or s["verdict"] in ("guilty",
                                                           "no_verdict"):
                    code, text = failure(s)
                    return self._error(code, text, {"job_id": job_id})
                if not self._authed():
                    return
                self._send(200, completion_body(
                    kind, s, proxy.params().pinned_model, created))
            except BadRequest as e:
                self._error(400, str(e))
            except Refused as e:
                self._error(e.code, str(e))
            except chain.ChainUnavailable as e:
                self._error(503, f"цепочка не ответила: {e}")

        def log_message(self, fmt, *a):
            print(f"{self.address_string()} {fmt % a}", file=sys.stderr)

    return H


def make_sender(cfg, key):
    """Отправитель сделок. По умолчанию — свой, без axmd: агенту хватает
    ключа и Python."""
    if cfg.signer == "python":
        return wallet.Wallet(cfg.contract, key, rest=cfg.rest,
                             chain_id=cfg.chain_id,
                             gas_prices=cfg.gas_prices,
                             hrp=cfg.contract.split("1", 1)[0],
                             wait=cfg.tx_wait)
    return tx.Axmd(cfg.contract, cfg.key, chain_id=cfg.chain_id,
                   node=cfg.node, home=cfg.home, keyring=cfg.keyring,
                   gas_prices=cfg.gas_prices, wait=cfg.tx_wait)


def main(server_factory=None, prompt_server_factory=http.server.ThreadingHTTPServer):
    cfg = Config()
    store = Store(cfg.db)
    store.bind_account(cfg.agent_account)
    key = sign.load_key(cfg.sign_key)
    hrp = cfg.contract.split("1", 1)[0]
    mine = sign.address(sign.pubkey(key), hrp)
    sender = make_sender(cfg, key)
    if mine != sender.address():
        raise SystemExit(f"ОТКАЗ: SIGN_KEY даёт {mine}, а ключ {cfg.key} — "
                         f"{sender.address()}. Узлы отдают ответ только "
                         f"заказчику, а заказчик — адрес KEY")
    delivery.set_sign_key(key)
    proxy = Proxy(cfg, store, sender)
    if cfg.agent_account:
        account = chain.query_smart(cfg.rest, cfg.agent_account, {"account": {}})
        if account["registry"] != cfg.contract:
            raise SystemExit("AGENT_ACCOUNT привязан к другому реестру")
    p = proxy.params()
    unit, price, cap = proxy.tariff(p)
    _, fee, total = client.totals(p, price)
    print(f"агент {mine}, реестр {cfg.contract}, модель {p.pinned_model}; "
          f"запрос стоит {price} + {fee} = {total} {unit}, потолок "
          f"{cap} {unit} в сутки", file=sys.stderr)
    try:
        print(f"на кошельке {chain.balance(cfg.rest, proxy.payer(), DENOM)} "
              f"{DENOM}", file=sys.stderr)
        if unit == BARTR_UNIT:
            print(f"BARTR: {proxy.bartr_balance()} {BARTR_UNIT}, "
                  f"автопокупка {'включена' if cfg.auto_buy else 'выключена'}",
                  file=sys.stderr)
    except chain.ChainUnavailable as e:
        print(f"баланс не прочитан: {e}", file=sys.stderr)
    n = proxy.purge()
    if n:
        print(f"стёрто текстов закрытых заданий: {n}", file=sys.stderr)
    serve_prompts(cfg.prompts, cfg.prompt_port, allowed=proxy.active_hashes,
                  auth=proxy.authorize, prefix=urlsplit(cfg.prompt_uri).path,
                  server_factory=prompt_server_factory,
                  host=cfg.prompt_host)
    print(f"тексты узлам: :{cfg.prompt_port}, снаружи {cfg.prompt_uri}",
          file=sys.stderr)
    if server_factory is None:
        srv = http.server.ThreadingHTTPServer((cfg.api_host, cfg.api_port), make_handler(proxy))
    else:
        srv = server_factory(proxy)
    scheme = "https" if server_factory is not None else "http"
    print(f"API агента: {scheme}://{cfg.api_host}:{cfg.api_port}/v1",
          file=sys.stderr)
    threading.Thread(target=proxy.collect_forever, name="collect-jobs",
                     daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
