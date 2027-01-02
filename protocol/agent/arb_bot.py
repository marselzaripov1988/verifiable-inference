#!/usr/bin/env python3
"""Арбитражный бот агента: круги в 2–4 шага по пулам спота Axiome.

Кто что решает:

  * **Сейф** (`protocol/agent-account`, `route`) исполняет круг одной
    транзакцией и в конце сверяет, что AXM вернулось не меньше
    `min_return` > входа. Иначе откат: убыточный круг не пройдёт, даже
    если бот ошибся или цену сдвинули раньше нас. Сейф же держит белый
    список пулов и пределы по AXM.
  * **Бот** (этот файл) каждый круг читает резервы пулов из белого списка,
    ищет выгодные круги (`routes.py`, точная формула), прикидывает газ
    симуляцией и отправляет лучший. Решение по каждой сделке — арифметика,
    модель здесь не нужна и стоила бы дороже выигрыша.
  * **Агент** (модель через проверяемый прокси, `proxy.py`). Два режима:

    - `"mode": "agent"` — агент сам торгует связками. Программа считает
      для каждой открытой связки точные числа: лот (лучший и половина),
      выход каждого шага с комиссией пула, газ, чистую прибыль и
      тейк-профит `min_return`, ниже которого сейф откатит круг. Модель
      видит эти варианты и выбирает, какую связку и каким лотом торговать,
      или «ждать», с причиной. Перед отправкой круг пересчитывается на
      свежих резервах. Бот пишет сигнал будильнику (`signal_file`, тот же
      формат, что у трейдера): узлы поднимаются, только когда открыта
      связка с чистой прибылью от `min_profit`, о которой модель ещё не
      спрашивали.
    - `"mode": "auto"` — круги отправляет сам бот, а агент раз в
      `mandate_every` секунд выдаёт мандат (`"mandate": "model"`): включён
      ли бот, потолок входа, минимальный выигрыш, шаги, какие токены
      обходить.

    В обоих режимах агент может только ужесточить жёсткие пределы из
    настроек. Ответ модели подтверждён проверяющими, номер задания и
    вердикт пишутся в журнал.

Режим `dry_run` (по умолчанию) делает всё, кроме отправки.

    python3 arb_bot.py --config arb.json --once
    python3 arb_bot.py --config arb.json

Только стандартная библиотека Python 3.10+.
"""

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "daemon"))

import routes  # noqa: E402
from trader import (Lcd, Model, TraderError, gate_open, human,  # noqa: E402
                    in_hours, tx_fee)

log = logging.getLogger("arb")

DEFAULTS = {
    "rest": "https://axm-lcd.trickle.pro",
    "chain_id": "axiome-3",
    "gas_prices": "0.05uaxm",
    "tx_wait": 120,
    "gas_adjustment": 1.3,         # запас газа к симуляции
    "dry_run": True,
    "interval": 30,                # с между кругами
    "start": "uaxm",               # круги из AXM в AXM
    # "agent" — связку и лот выбирает модель из рассчитанных вариантов;
    # "auto" — бот отправляет лучший круг сам, модель выдаёт мандат.
    "mode": "agent",
    "signal_file": None,           # сигнал будильнику: открыта связка
    # "all" — все пулы кодов, разрешённых сейфом для маршрутов
    # (set_route_codes), плюс белый список: активы и путь бот выбирает сам;
    # "whitelist" — только белый список сейфа.
    "universe": "all",
    # Пулы мельче этого (обе стороны в AXM) не участвуют в связках.
    "min_liquidity_axm": 500,
    # Коды пулов для обхода, если сейф их не разрешил (старый код сейфа):
    # бот ищет связки и пишет журнал, но отправить их сейф не даст —
    # годится только для dry_run.
    "pool_codes": [],
    "reask_after": 21600,          # снова спросить о той же связке, с
    "agent_routes": 4,             # связок в одном вопросе к модели
    "lot_fractions": [1.0, 0.5],   # лоты: доли лучшего объёма
    "max_prompt_chars": 3500,
    # Жёсткие пределы. Мандат агента может их только ужесточить.
    "max_trade": "5000000",        # потолок входа, uaxm
    "min_profit": "20000",         # чистый выигрыш после газа, uaxm
    "max_hops": 4,
    "slippage_bps": 50,            # допуск в min_return
    "max_routes_day": 50,          # отправленных кругов в сутки (UTC)
    # Оценка газа до симуляции: отсеять круги, которые газ точно съест.
    "gas_base": 400000,            # замер 18.12: круг в 3 шага — 1,72 млн газа
    "gas_per_hop": 450000,
    "simulate": True,              # уточнять газ симуляцией перед отправкой
    "pool_refresh": 3600,
    # Отказ «insufficient funds»: на кошельке нет AXM на газ — пауза, а не
    # повтор раз в interval. Подряд идущие отказы — пауза растёт вдвое.
    "funds_pause": 1800,
    # Пробный порог ниже min_profit (uaxm, чистыми после газа). Если за
    # сутки сорвались try_max_fails круга (газ сгорел), бот возвращается к
    # min_profit, пока срывы не выйдут из суточного окна. None — без пробы.
    "min_profit_try": None,
    # Газ платит кошелёк рабочего ключа, а не сейф. Меньше gas_warn_axm —
    # предупреждение в журнал и админам Telegram-бота (tg_env: файл с
    # TG_TOKEN и ADMINS, как у расписания), не чаще раза в gas_warn_repeat с.
    "gas_warn_axm": 10,
    "gas_check_every": 600,
    "gas_warn_repeat": 21600,
    "tg_env": None,
    # Автопополнение газа из сейфа: на кошельке меньше gas_topup_below AXM —
    # бот снимает из сейфа gas_topup_axm AXM ({"withdraw"} от владельца),
    # не больше gas_topup_day_max AXM за 24 ч. 0 — выключено. Работает,
    # только если ключ бота — ключ владельца сейфа. gas_topup_from — другой
    # сейф того же ключа, из которого брать газ: так основной сейф может
    # принадлежать кошельку вне сервера, а бот торгует рабочим ключом.
    "gas_topup_axm": 0,
    "gas_topup_from": None,
    "gas_topup_below": 5,
    "gas_topup_day_max": 60,
    "wallet_address": None,
    "try_max_fails": 2,
    "fail_pause_max": 1800,          # белый список и комиссии, с
    # Круг сорвался в блоке (разницу забрали раньше) — этот же круг не
    # пробовать route_cooldown с; другие круги бот шлёт как обычно.
    "route_cooldown": 900,
    # Несколько ботов кругов на одном сервере: круг (те же пулы) за claim_ttl
    # секунд отправляет только тот, кто первым занял его в claim_dir. Иначе
    # два бота шлют один круг в один блок, второй срывается и платит газ.
    "claim_dir": None,
    "claim_ttl": 30,
    # Мандат агента.
    "mandate": "static",           # "static" — пределы из настроек; "model"
    "mandate_every": 86400,        # как часто спрашивать агента, с
    "model_hours": None,           # когда подняты узлы ("ЧЧ:ММ-ЧЧ:ММ" UTC)
    "model_gate": None,
    "model_gate_max_age": 3600,
    "model_url": "http://127.0.0.1:8080/v1/chat/completions",
    "model_token": "",
    "model_name": "verified",
    "model_timeout": 1500,
    "max_tokens": 300,
    "state": "arb-state.json",
    "journal": "arb-journal.jsonl",
}


def load_config(path):
    with open(path) as f:
        cfg = json.load(f)
    if not cfg.get("account"):
        raise TraderError("в настройках нет account (адрес сейфа)")
    out = dict(DEFAULTS)
    out.update(cfg)
    if not out["dry_run"] and not (out.get("key_file") or out.get("key")):
        raise TraderError("для сделок нужен key_file рабочего ключа сейфа")
    return out


def gas_price(spec):
    m = re.match(r"^([0-9.]+)", str(spec))
    return float(m.group(1)) if m else 0.0


# --- мандат агента ----------------------------------------------------------

def parse_mandate(text):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    for m in re.finditer(r"\{[^{}]*\}", text):
        try:
            d = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(d, dict) and "enabled" in d:
            return d
    return None


def clamp_mandate(raw, cfg):
    """Ответ модели → мандат в пределах настроек. Непонятный ответ —
    бот выключен: без ясного разрешения агента круги не идут."""
    hard_trade = int(cfg["max_trade"])
    hard_profit = int(cfg["min_profit"])
    hard_hops = int(cfg["max_hops"])
    if not isinstance(raw, dict):
        return {"enabled": False, "reason": "агент не дал мандата",
                "max_trade": 0, "min_profit": hard_profit,
                "max_hops": hard_hops, "skip_tokens": []}

    def axm(key, default):
        try:
            return int(float(raw[key]) * 1e6)
        except (KeyError, TypeError, ValueError):
            return default

    skip = raw.get("skip_tokens") or []
    return {
        "enabled": raw.get("enabled") is True,
        "max_trade": max(0, min(axm("max_trade_axm", hard_trade), hard_trade)),
        "min_profit": max(axm("min_profit_axm", hard_profit), hard_profit),
        "max_hops": max(2, min(int(raw.get("max_hops") or hard_hops), hard_hops)),
        "skip_tokens": [str(t) for t in skip if isinstance(t, str)][:20],
        "reason": str(raw.get("reason", ""))[:300],
    }


def static_mandate(cfg):
    return {"enabled": True, "max_trade": int(cfg["max_trade"]),
            "min_profit": int(cfg["min_profit"]),
            "max_hops": int(cfg["max_hops"]), "skip_tokens": [],
            "reason": "пределы из настроек"}


# --- бот --------------------------------------------------------------------

class ArbBot:
    def __init__(self, cfg, lcd=None, wallet=None, model=None,
                 clock=time.time):
        self.cfg = cfg
        self.lcd = lcd or Lcd(cfg["rest"])
        self.wallet = wallet
        self.clock = clock
        self.model = model
        if self.model is None and (cfg["mandate"] == "model" or
                                   cfg["mode"] == "agent"):
            self.model = Model(cfg["model_url"], cfg["model_token"],
                               cfg["model_name"], cfg["model_timeout"],
                               cfg["max_tokens"])
        st = self._load_state()
        # Статический мандат всегда из настроек: сохранённый в состоянии
        # мандат старого запуска не должен перекрывать arb.json.
        if cfg["mandate"] == "static":
            self.mandate = static_mandate(cfg)
        else:
            self.mandate = st.get("mandate") or clamp_mandate(None, cfg)
        self.mandate_at = int(st.get("mandate_at", 0))
        self.day = st.get("day", 0)
        self.sent_today = int(st.get("sent_today", 0))
        #: сводка для агента: что видели и что сделали с прошлого мандата.
        self.stats = st.get("stats") or self._empty_stats()
        #: связка → когда о ней спрашивали модель / когда открылась.
        self.asked = st.get("asked") or {}
        self.opened = st.get("opened") or {}
        self.pause_until = int(st.get("pause_until", 0))
        self.fails = int(st.get("fails", 0))
        #: когда сорвались круги, на которых сгорел газ (не «insufficient funds»).
        self.burned = [int(t) for t in st.get("burned") or []]
        #: связка → до какого времени её не слать после срыва.
        self.cooldown = {k: int(v) for k, v in (st.get("cooldown") or {}).items()}
        #: шагов в круге → газ последней симуляции/отправки, uaxm.
        self.gas_seen = {int(k): int(v) for k, v in (st.get("gas_seen") or {}).items()}
        #: почему стоит пауза — для часовой сводки.
        self.pause_why = st.get("pause_why") or ""
        #: когда и сколько (uaxm) бот снял из сейфа на газ.
        self.topups = [[int(t), int(a)] for t, a in st.get("topups") or []]
        self.gas_checked = 0
        self.gas_warned = int(st.get("gas_warned", 0))
        self.pools = {}            # пул → [token1, token2] из белого списка
        self.fees = {}
        self.names = {}
        self.limit = None          # предел сейфа по стартовому активу
        self.pools_at = 0
        self.depth = {}
        self.universe = (0, 0)

    @staticmethod
    def _empty_stats():
        return {"rounds": 0, "seen": 0, "best_net": 0, "sent": 0,
                "failed": 0, "gross": 0, "gas": 0, "routes": {}}

    # состояние и журнал
    def _load_state(self):
        try:
            with open(self.cfg["state"]) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        tmp = self.cfg["state"] + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"mandate": self.mandate, "mandate_at": self.mandate_at,
                       "day": self.day, "sent_today": self.sent_today,
                       "stats": self.stats, "asked": self.asked,
                       "opened": self.opened, "pause_until": self.pause_until,
                       "fails": self.fails, "burned": self.burned,
                       "gas_warned": self.gas_warned,
                       "cooldown": self.cooldown, "gas_seen": self.gas_seen,
                       "pause_why": self.pause_why, "topups": self.topups},
                      f, ensure_ascii=False)
        os.replace(tmp, self.cfg["state"])

    def journal(self, kind, **data):
        rec = {"t": int(self.clock()), "kind": kind, **data}
        log.info("%s %s", kind, json.dumps(data, ensure_ascii=False))
        if self.cfg.get("journal"):
            with open(self.cfg["journal"], "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # цепочка
    def refresh_pools(self):
        """Какие пулы смотреть. Белый список и пределы — из сейфа. При
        `universe: all` — ещё все пулы кодов, которые сейф разрешил для
        маршрутов: токены и резервы бот узнаёт у самих пулов."""
        now = self.clock()
        if self.pools and now - self.pools_at < int(self.cfg["pool_refresh"]):
            return
        pol = self.lcd.smart(self.cfg["account"], {"trade_policy": {}})
        denom = lambda a: a.get("native") or a.get("cw20")
        pools = {addr: [denom(p["token1"]), denom(p["token2"])]
                 for addr, p in pol.get("pairs", [])}
        key = "native:" + self.cfg["start"]
        self.limit = next((l for k, l in pol.get("limits", []) if k == key), None)
        codes = pol.get("route_codes") or []
        if self.cfg["universe"] == "all":
            if not codes and self.cfg.get("pool_codes"):
                codes = list(self.cfg["pool_codes"])
                if not self.cfg["dry_run"]:
                    self.journal("warn", text="сейф не разрешил коды пулов "
                                 "(set_route_codes): круги вне белого списка "
                                 "он не пропустит")
            if not codes:
                self.journal("warn", text="сейф не разрешил коды пулов для "
                             "маршрутов (set_route_codes): смотрю только белый список")
            for code in codes:
                for addr in self.list_code(code):
                    pools.setdefault(addr, None)
        self.pools = pools
        for pool in self.pools:
            if pool in self.fees:
                continue
            try:
                f = self.lcd.smart(pool, {"fee": {}})
                self.fees[pool] = (float(f.get("lp_fee_percent", 0)) +
                                   float(f.get("protocol_fee_percent", 0))) / 100
            except TraderError:
                self.fees[pool] = routes.DEFAULT_FEE
        self.pools_at = now

    def list_code(self, code):
        out, key = [], None
        while True:
            path = f"/cosmwasm/wasm/v1/code/{int(code)}/contracts?pagination.limit=200"
            if key:
                path += "&pagination.key=" + urllib.parse.quote(key)
            d = self.lcd._get(path)
            out += d.get("contracts", [])
            key = (d.get("pagination") or {}).get("next_key")
            if not key:
                return out

    def learn_names(self, snap):
        for p in snap.values():
            for t in (p[0], p[2]):
                if t in self.names:
                    continue
                if not t.startswith("axm1"):
                    self.names[t] = "AXM" if t == "uaxm" else t
                    continue
                try:
                    self.names[t] = self.lcd.smart(t, {"token_info": {}}).get("symbol", t[-6:])
                except TraderError:
                    self.names[t] = t[-6:]

    def reserves(self):
        snap = {}
        for pool in self.pools:
            try:
                i = self.lcd.smart(pool, {"info": {}})
            except TraderError as e:
                self.journal("warn", text=f"пул {pool}: {e}")
                continue
            d = lambda x: x.get("native") or x.get("cw20")
            snap[pool] = [d(i["token1_denom"]), i["token1_reserve"],
                          d(i["token2_denom"]), i["token2_reserve"]]
        self.learn_names(snap)
        return snap

    def room(self):
        """Сколько ещё можно пустить в круг: потолок мандата, предел сейфа
        на сделку и остаток суточного, баланс сейфа."""
        cap = int(self.mandate["max_trade"])
        if self.limit:
            cap = min(cap, int(self.limit["per_trade"]))
            day = int(self.clock()) // 86400
            spent = int(self.limit["spent"]) if int(self.limit["day"]) == day else 0
            cap = min(cap, int(self.limit["daily"]) - spent)
        else:
            return 0                          # сейф без предела не пустит
        bal = self.lcd.balance(self.cfg["account"], {"native": self.cfg["start"]})
        return max(0, min(cap, bal))

    # мандат
    def summary(self):
        s = self.stats
        top = sorted(s["routes"].items(), key=lambda kv: -kv[1]["net"])[:6]
        lines = [
            f"С прошлого мандата: кругов бота {s['rounds']}, из них с выгодным "
            f"маршрутом {s['seen']}, лучший чистый выигрыш {human(s['best_net'])} AXM.",
            f"Отправлено {s['sent']}, не прошло {s['failed']}; валовой выигрыш "
            f"{human(s['gross'])} AXM, газ {human(s['gas'])} AXM.",
            f"Пулов в белом списке: {len(self.pools)}.",
        ]
        if top:
            lines.append("Маршруты (раз видели, лучший чистый, AXM):")
            lines += [f"- {n}: {v['n']}, {human(v['net'])}" for n, v in top]
        return "\n".join(lines)

    def mandate_prompt(self):
        c = self.cfg
        return (
            "Ты управляешь арбитражным ботом на споте Axiome. Бот сам ищет "
            "круги AXM→…→AXM в 2–4 шага по пулам и отправляет их сейфу, а "
            "сейф откатывает круг, если AXM вернулось меньше вложенного. "
            "Комиссии пулов 1,2–2,4 % за шаг, газ платится и при откате.\n\n"
            + self.summary() + "\n\n"
            f"Жёсткие пределы: вход до {human(c['max_trade'])} AXM, чистый "
            f"выигрыш от {human(c['min_profit'])} AXM, до {c['max_hops']} шагов.\n"
            f"Текущий мандат: {json.dumps(self.mandate, ensure_ascii=False)}\n\n"
            "Ответь одним JSON: {\"enabled\": true|false, \"max_trade_axm\": "
            "число, \"min_profit_axm\": число, \"max_hops\": 2|3|4, "
            "\"skip_tokens\": [символы], \"reason\": \"кратко\"}. Выключай бот, "
            "если отправленные круги часто не проходят или газ съедает выигрыш.")

    def update_mandate(self):
        if self.cfg["mandate"] != "model":
            return
        now = self.clock()
        if now - self.mandate_at < int(self.cfg["mandate_every"]):
            return
        if not in_hours(self.cfg["model_hours"], now):
            return
        if not gate_open(self.cfg.get("model_gate"), now,
                         int(self.cfg["model_gate_max_age"])):
            return
        d = self.model.decide(self.mandate_prompt())
        raw = parse_mandate(d.get("raw", "")) if d.get("raw") else None
        if raw is None and "enabled" in d:
            raw = d
        new = clamp_mandate(raw, self.cfg)
        self.journal("mandate", mandate=new, raw=(d.get("raw") or "")[:500],
                     verification=d.get("verification"),
                     summary=self.stats)
        if raw is None and "модель недоступна" in str(d.get("reason", "")):
            return                       # спросим ещё раз в следующем круге
        self.mandate, self.mandate_at = new, int(now)
        self.stats = self._empty_stats()

    # круг
    # сводка за час для ленты
    def hour_note(self, now, found=None, sent=False, why=None, got=None,
                  txhash=None):
        """Сводка за час: сколько проверок, лучшая связка и почему не
        отправлена. Готовый час пишется в журнал (`digest`) часом позже:
        открытую связку не показываем, пока её могут забрать другие."""
        hour = int(now) // 3600
        cur = getattr(self, "_hour", None)
        if cur is None or cur["hour"] != hour:
            if getattr(self, "_hour_done", None):
                self.journal("digest", **self._hour_done)
            self._hour_done = cur
            cur = self._hour = {"hour": hour, "rounds": 0, "sent": 0,
                                "best": None, "pools": None,
                                "min_profit": self.threshold(),
                                "why": None}
        if found is not None:
            cur["rounds"] += 1
            cur["pools"] = list(self.universe) if getattr(
                self, "universe", None) else None
            if found and (cur["best"] is None
                          or found[0].net > cur["best"]["net"]):
                o = found[0]
                cur["best"] = {"route": o.name(self.names),
                               "hops": len(o.route), "amount": o.amount,
                               "gross": o.gross, "gas": o.gas, "net": o.net}
        if sent:
            cur["sent"] += 1
        if txhash:
            cur.setdefault("txs", []).append(txhash)
        if got:                    # отправленный круг: выигрыш, газ по факту
            cur["got_gross"] = cur.get("got_gross", 0) + got[0]
            cur["got_gas"] = cur.get("got_gas", 0) + got[1]
            if cur["best"] and got[2] == cur["best"]["route"]:
                cur["best"]["taken"] = True
        if why:
            cur["why"] = why
        cur["min_profit"] = self.threshold()

    def step(self):
        now = self.clock()
        day = int(now) // 86400
        if day != self.day:
            self.day, self.sent_today = day, 0
        self.hour_note(now)
        self.check_gas(now)
        if now < self.pause_until:
            if self.pause_why:
                self.hour_note(now, why=self.pause_why)
            return None
        self.update_mandate()
        self.stats["rounds"] += 1
        m = self.mandate
        if not m["enabled"]:
            self._save_state()
            return None
        self.refresh_pools()
        snap = self.reserves()
        cap = self.room()
        if cap <= 0:
            self.hour_note(now, why="дневной предел сейфа исчерпан"
                           if self.limit else "в сейфе нет предела на AXM")
            self._save_state()
            return None
        price = gas_price(self.cfg["gas_prices"])
        gas = lambda hops: max(
            routes.gas_cost(hops, self.cfg["gas_base"], self.cfg["gas_per_hop"],
                            price),
            self.gas_seen.get(hops, 0))
        skip = {t for t, n in self.names.items() if n in m["skip_tokens"]}
        skip |= set(m["skip_tokens"])
        # Анализ ликвидности: глубина каждого пула в AXM, мелкие — мимо.
        self.depth = routes.liquidity(snap, self.cfg["start"])
        floor_liq = float(self.cfg["min_liquidity_axm"]) * 1e6
        deep = {p for p, v in self.depth.items() if v >= floor_liq}
        self.universe = (len(snap), len(deep))
        found = routes.best_routes(snap, self.fees, self.cfg["start"],
                                   pools=deep, max_hops=m["max_hops"],
                                   cap=cap, gas=gas, skip_tokens=skip)
        self.cooldown = {k: t for k, t in self.cooldown.items() if t > now}
        good = [o for o in found if o.net >= self.threshold()
                and o.key() not in self.cooldown]
        self.hour_note(now, found)
        if found and found[0].net >= self.threshold() and not good:
            self.hour_note(now, why="круг недавно сорвался, ждёт")
        for o in found[:5]:
            name = o.name(self.names)
            r = self.stats["routes"].setdefault(name, {"n": 0, "net": 0})
            r["n"] += 1
            r["net"] = max(r["net"], o.net)
        if found:
            self.stats["best_net"] = max(self.stats["best_net"], found[0].net)
        live = {o.key() for o in good}
        self.opened = {k: v for k, v in self.opened.items() if k in live}
        for o in good:
            self.opened.setdefault(o.key(), int(now))
        if not good:
            self.write_signal([], now)
            self._save_state()
            return None
        self.stats["seen"] += 1
        if self.cfg["mode"] == "agent":
            res = self.agent_step(good, price, now)
            self._save_state()
            return res
        if self.sent_today >= int(self.cfg["max_routes_day"]):
            self.journal("skip", why="предел кругов на сутки")
            self.hour_note(now, why="предел кругов на сутки")
            self._save_state()
            return None
        best = good[0]
        res = self.send(best, price)
        self._save_state()
        return res

    # газ
    def gas_address(self):
        if self.cfg.get("wallet_address"):
            return self.cfg["wallet_address"]
        addr = getattr(self.wallet, "address", None)
        return addr() if callable(addr) else addr

    def notify(self, text):
        """Сообщение админам Telegram-бота. Не вышло — только журнал."""
        path = self.cfg.get("tg_env")
        if not path:
            return False
        try:
            with open(path, encoding="utf-8") as f:
                env = dict(l.split("=", 1) for l in f.read().splitlines()
                           if "=" in l and not l.lstrip().startswith("#"))
        except OSError:
            return False
        token = env.get("TG_TOKEN", "").strip()
        chats = re.findall(r"-?\d+", env.get("ADMINS", ""))
        sent = False
        for chat in chats if token else []:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            try:
                urllib.request.urlopen(urllib.request.Request(
                    f"https://api.telegram.org/bot{token}/sendMessage", data=data),
                    timeout=20).read()
                sent = True
            except Exception as e:      # noqa: BLE001 — сообщение подождёт
                self.journal("warn", text=f"telegram: {type(e).__name__}")
        return sent

    def warn_gas(self, axm, now, why=""):
        if now - self.gas_warned < int(self.cfg["gas_warn_repeat"]):
            return
        self.gas_warned = int(now)
        text = (f"⚠️ Арбитражному боту мало AXM на газ: на кошельке "
                f"{self.gas_address()} осталось {axm:.2f} AXM (круг стоит "
                f"около {human(max(self.gas_seen.values(), default=2_400_000))} AXM). Пополните, иначе бот не сможет отправлять "
                f"круги.{why}")
        self.journal("warn", text=text, gas_axm=axm)
        self.notify(text)

    def topup_gas(self, axm, now):
        """Снять газ из сейфа (gas_topup_from или торгового) на кошелёк
        его владельца. True — снято."""
        amount = int(float(self.cfg["gas_topup_axm"]) * 1e6)
        if amount <= 0 or axm >= float(self.cfg["gas_topup_below"]):
            return False
        self.topups = [x for x in self.topups if now - x[0] < 86400]
        day = sum(a for _, a in self.topups)
        cap = int(float(self.cfg["gas_topup_day_max"]) * 1e6)
        if day + amount > cap:
            self.journal("warn", text=f"автопополнение газа: предел "
                         f"{human(cap)} AXM за сутки исчерпан", gas_axm=axm)
            return False
        try:
            res = self.wallet.send({"withdraw": {"amount": str(amount)}},
                                   contract=self.cfg.get("gas_topup_from")
                                   or self.cfg["account"])
        except Exception as e:          # noqa: BLE001
            self.journal("warn", text=f"автопополнение газа не прошло: {e}"[:300],
                         gas_axm=axm)
            self.warn_gas(axm, now, " Автопополнение не прошло.")
            return False
        self.topups.append([int(now), amount])
        self.journal("topup", amount=amount, gas_axm=axm,
                     txhash=res.get("txhash"), fee=tx_fee(res),
                     day=day + amount)
        self._save_state()
        return True

    def check_gas(self, now):
        if self.cfg["dry_run"] or self.wallet is None:
            return
        if now - self.gas_checked < int(self.cfg["gas_check_every"]):
            return
        self.gas_checked = int(now)
        addr = self.gas_address()
        if not addr:
            return
        try:
            axm = self.lcd.balance(addr, {"native": "uaxm"}) / 1e6
        except TraderError:
            return
        if self.topup_gas(axm, now):
            return
        if axm < float(self.cfg["gas_warn_axm"]) and not (
                float(self.cfg["gas_topup_axm"]) > 0 and self.topup_ready(now)):
            self.warn_gas(axm, now)

    def topup_ready(self, now):
        """Хватит ли суточного предела на следующее автопополнение."""
        day = sum(a for t, a in self.topups if now - t < 86400)
        return day + float(self.cfg["gas_topup_axm"]) * 1e6 <= \
            float(self.cfg["gas_topup_day_max"]) * 1e6

    def threshold(self):
        """Порог чистой прибыли сейчас: пробный, пока за сутки сорвалось
        меньше try_max_fails кругов, иначе обычный из мандата."""
        base = int(self.mandate["min_profit"])
        low = self.cfg.get("min_profit_try")
        if low is None:
            return base
        now = int(self.clock())
        self.burned = [t for t in self.burned if now - t < 86400]
        if len(self.burned) >= int(self.cfg["try_max_fails"]):
            return base
        return min(int(low), base)

    # агент торгует связками
    def write_signal(self, pending, now):
        """Сигнал будильнику в формате трейдера: о каких связках есть что
        решать. Пустой список — решать нечего, узлы можно снять."""
        path = self.cfg.get("signal_file")
        if not path or self.cfg["mode"] != "agent":
            return
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t": int(now), "source": "arb",
                       "pairs": [o.name(self.names) for o in pending]},
                      f, ensure_ascii=False)
        os.replace(tmp, path)

    def options(self, pending):
        """Варианты для модели: связка × лот, с точными числами."""
        opts = []
        for o in pending[:int(self.cfg["agent_routes"])]:
            seen = set()
            for frac in self.cfg["lot_fractions"]:
                amount = int(o.amount * float(frac))
                if amount < 1 or amount in seen:
                    continue
                seen.add(amount)
                v = routes.at_size(o.route, amount, o.gas)
                if v.net >= self.threshold():
                    opts.append(v)
        return opts

    def describe(self, i, o, now):
        nm = lambda d: self.names.get(d) or ("AXM" if d == "uaxm" else d[-6:])
        outs = routes.simulate(o.route, o.amount)
        steps = []
        prev = o.amount
        for h, x in zip(o.route, outs):
            steps.append(f"{nm(h.given)}→{nm(h.got)} комиссия {h.fee * 100:g}%: "
                         f"{human(prev)}→{human(x)}")
            prev = x
        since = (int(now) - self.opened.get(o.key(), int(now))) // 60
        shallow = min(self.depth.get(h.pool, 0) for h in o.route)
        floor = int(o.message(int(self.cfg["slippage_bps"]))["route"]["min_return"])
        return (f"{i}. {o.name(self.names)} ({len(o.route)} шага), лот "
                f"{human(o.amount)} AXM\n   " + "; ".join(steps) +
                f"\n   вернётся {human(o.out)} AXM, прибыль {human(o.gross)}, "
                f"газ {human(o.gas)}, чистая {human(o.net)} AXM "
                f"({o.net * 100 / o.amount:.2f}% лота); тейк-профит сейфа "
                f"{human(floor)} AXM; связка открыта {since} мин; самый мелкий пул "
                f"связки {human(shallow)} AXM, лот — {o.amount * 100 / max(shallow, 1):.1f}% его")

    def agent_prompt(self, opts, now):
        head = (
            "Ты торговый ИИ-агент на споте Axiome. Торгуешь арбитражными "
            "связками: круг AXM→…→AXM в 2–4 шага одной транзакцией. Цифры ниже "
            "посчитаны точно по резервам пулов: выход каждого шага с комиссией "
            "пула, газ и чистая прибыль. Тейк-профит сейфа: если AXM вернётся "
            "меньше, сейф откатит весь круг, и потерян будет только газ.\n"
            "Выбери одну связку и лот или ничего. Учитывай: долго открытая "
            "связка в мелком пуле может быть ловушкой (токен с налогом, "
            "манипуляция); больший лот даёт больше прибыли, но дальше двигает "
            "цену; меньше шагов — меньше риска.\n"
            f"Просмотрено пулов: {self.universe[0]}, достаточно глубоких "
            f"(от {self.cfg['min_liquidity_axm']} AXM): {self.universe[1]}. Активы и "
            "путь связок программа нашла сама по всем этим пулам.\n\nВарианты:\n")
        tail = ("\n\nОтветь одним JSON: {\"action\": \"route\", \"id\": номер, "
                "\"reason\": \"кратко\"} или {\"action\": \"hold\", "
                "\"reason\": \"кратко\"}.")
        body, limit = [], int(self.cfg["max_prompt_chars"]) - len(head) - len(tail)
        for i, o in enumerate(opts, 1):
            line = self.describe(i, o, now)
            if sum(len(b) + 1 for b in body) + len(line) > limit:
                break
            body.append(line)
        return head + "\n".join(body) + tail, len(body)

    def agent_step(self, good, price, now):
        reask = int(self.cfg["reask_after"])
        pending = [o for o in good if now - self.asked.get(o.key(), 0) > reask]
        self.write_signal(pending, now)
        if not pending:
            return None
        if not in_hours(self.cfg["model_hours"], now) or not gate_open(
                self.cfg.get("model_gate"), now,
                int(self.cfg["model_gate_max_age"])):
            return None
        opts = self.options(pending)
        if not opts:
            return None
        prompt, shown = self.agent_prompt(opts, now)
        opts = opts[:shown]
        d = self.model.decide(prompt)
        note = {"options": [{"id": i, "route": o.name(self.names),
                             "amount": o.amount, "net": o.net}
                            for i, o in enumerate(opts, 1)],
                "decision": {k: d.get(k) for k in ("action", "id", "reason")},
                "raw": (d.get("raw") or "")[:500],
                "verification": d.get("verification")}
        if "модель недоступна" in str(d.get("reason", "")):
            self.journal("decision", **note)
            return None                  # спросим снова, пока узлы подняты
        for o in pending:
            self.asked[o.key()] = int(now)
        self.write_signal([o for o in good if o.key() not in self.asked or
                           now - self.asked[o.key()] > reask], now)
        if d.get("action") != "route":
            self.journal("decision", **note)
            return None
        try:
            pick = opts[int(d.get("id")) - 1]
            if int(d.get("id")) < 1:
                raise IndexError
        except (TypeError, ValueError, IndexError):
            self.journal("decision", why="нет такого варианта", **note)
            return None
        self.journal("decision", **note)
        if self.sent_today >= int(self.cfg["max_routes_day"]):
            self.journal("skip", why="предел кругов на сутки")
            return None
        # Ответ модели шёл минуты: пересчитать на свежих резервах.
        fresh = routes.requote(pick.route, self.reserves(), self.fees)
        if fresh is None:
            self.journal("skip", why="пул связки пропал или опустел")
            return None
        o = routes.at_size(fresh, min(pick.amount, self.room()), pick.gas)
        if o.amount < 1 or o.net < self.threshold():
            self.journal("skip", why="связка закрылась, пока думала модель",
                         route=o.name(self.names), net=o.net)
            return None
        return self.send(o, price)

    def simulate(self, msg):
        """Симуляция. Тем же ключом подписывает и второй бот: пока его
        сделка ждёт в мемпуле, номер сделки в цепочке на шаг отстаёт, и
        узел отвечает «expected N, got M». Тогда повторить с номером N."""
        seq = None
        for _ in range(3):
            try:
                return self.wallet.simulate(msg, contract=self.cfg["account"],
                                            sequence=seq)
            except Exception as e:      # noqa: BLE001
                m = re.search(r"expected (\d+), got (\d+)", str(e))
                if not m:
                    raise
                seq = int(m.group(1))
        return self.wallet.simulate(msg, contract=self.cfg["account"], sequence=seq)

    def send(self, o, price):
        msg = o.message(int(self.cfg["slippage_bps"]))
        info = {"route": o.name(self.names), "hops": len(o.route),
                "amount": o.amount, "expect": o.out, "gross": o.gross,
                "gas_est": o.gas, "msg": {"trade": msg}}
        if self.cfg["dry_run"]:
            self.journal("dry_run", **info)
            return None
        if self.cfg["simulate"]:
            try:
                g = self.simulate({"trade": msg})
                gas = int(g * float(getattr(self.wallet, "gas_adjustment", 1.3)) * price)
            except Exception as e:      # симуляция упала: сейф не пропустит
                self.journal("skip", why=f"симуляция: {e}"[:300], **info)
                self.hour_note(self.clock(), why="симуляция не прошла")
                return None
            self.gas_seen[len(o.route)] = gas
            if o.gross - gas < self.threshold():
                self.hour_note(self.clock(), why="газ по симуляции съедает выигрыш")
                self.journal("skip", why="газ по симуляции съедает выигрыш",
                             gas=gas, **info)
                return None
        if not self.claim(o.key()):
            self.hour_note(self.clock(), why="этот круг уже отправил другой бот")
            self.journal("skip", why="этот круг уже отправил другой бот", **info)
            return None
        try:
            res = self.wallet.send({"trade": msg}, contract=self.cfg["account"])
        except Exception as e:
            self.stats["failed"] += 1
            err = str(e)
            if "insufficient funds" not in err:
                self.fails += 1
            if "insufficient funds" in err:
                pause = int(self.cfg["funds_pause"])
                why = "на кошельке, который платит газ, не хватает AXM"
                self.pause_why = "нет AXM на газ"
                try:
                    left = self.lcd.balance(self.gas_address(), {"native": "uaxm"}) / 1e6
                except Exception:      # noqa: BLE001
                    left = 0.0
                if self.topup_gas(min(left, float(self.cfg["gas_topup_below"]) - 1e-6),
                                  int(self.clock())):
                    pause = int(self.cfg["interval"])
                    self.pause_why = "газ пополнен из сейфа"
                else:
                    self.warn_gas(left, int(self.clock()),
                                  f" Сейчас пропущен круг на +{human(o.net)} AXM.")
            else:
                pause = min(int(self.cfg["interval"]) * 2 ** self.fails,
                            int(self.cfg["fail_pause_max"]))
                why = f"отказ {self.fails} подряд"
                self.pause_why = "пауза после срыва"
                if "below min_return" in err:
                    self.cooldown[o.key()] = (int(self.clock())
                                              + int(self.cfg["route_cooldown"]))
                    why += "; круг сорвался в блоке, этот круг ждёт"
                was = self.threshold()
                self.burned.append(int(self.clock()))
                if self.threshold() > was:
                    why += (f"; срывов за сутки {len(self.burned)} — порог "
                            f"снова {human(self.threshold())} AXM")
            self.pause_until = int(self.clock()) + pause
            self.hour_note(self.clock(), why=self.pause_why)
            self.journal("failed", error=err[:300], pause=pause, why=why, **info)
            return None
        self.fails = 0
        self.pause_why = ""
        self.sent_today += 1
        self.stats["sent"] += 1
        fee = tx_fee(res)
        self.hour_note(self.clock(), sent=True,
                       got=(o.gross, fee, o.name(self.names)),
                       txhash=res.get("txhash"))
        if fee:                        # сколько круг такой длины стоит на деле
            self.gas_seen[len(o.route)] = fee
        self.stats["gas"] += fee
        self.stats["gross"] += o.gross
        self.journal("sent", txhash=res.get("txhash"), fee=fee, **info)
        return res

    def claim(self, key):
        """True — круг свободен и теперь занят этим ботом."""
        d = self.cfg.get("claim_dir")
        if not d:
            return True
        import hashlib
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, hashlib.sha1(key.encode()).hexdigest()[:16])
        now = time.time()
        ttl = float(self.cfg.get("claim_ttl") or 30)
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if now - os.path.getmtime(path) < ttl:
                        return False
                    os.remove(path)
                except FileNotFoundError:
                    pass
                continue
            os.write(fd, self.cfg["account"].encode())
            os.close(fd)
            return True
        return False

    def run(self, once=False):
        while True:
            try:
                self.step()
            except TraderError as e:
                self.journal("error", text=str(e)[:300])
            if once:
                return
            time.sleep(int(self.cfg["interval"]))


def make_wallet(cfg):
    import wallet  # noqa: E402  (protocol/daemon)
    if cfg.get("key"):
        key = bytes.fromhex(cfg["key"])
    else:
        with open(cfg["key_file"]) as f:
            key = bytes.fromhex(f.read().strip())
    return wallet.Wallet(cfg["account"], key, rest=cfg["rest"],
                         chain_id=cfg["chain_id"],
                         gas_prices=cfg["gas_prices"],
                         gas_adjustment=float(cfg.get("gas_adjustment") or 1.3),
                         wait=int(cfg.get("tx_wait") or 120))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(a.config)
    w = None if cfg["dry_run"] else make_wallet(cfg)
    log.info("сейф %s, мандат %s, %s", cfg["account"], cfg["mandate"],
             "БЕЗ СДЕЛОК (dry_run)" if cfg["dry_run"] else "СДЕЛКИ ВКЛЮЧЕНЫ")
    ArbBot(cfg, wallet=w).run(once=a.once)


if __name__ == "__main__":
    main()
