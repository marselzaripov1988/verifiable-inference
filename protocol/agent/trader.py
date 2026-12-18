#!/usr/bin/env python3
"""Торговый цикл агента на споте Axiome.

Агент держит средства в своём сейфе (`protocol/agent-account`) и торгует
лимитными заявками SPOT. Решение принимает модель, а запрос к модели
идёт через прокси агента (`proxy.py`), который платит за инференс
кошельком самого агента. Так агент сам оплачивает свои решения.

Один круг цикла:

  1. Цена пула: `token1_for_token2_price` и обратный запрос.
  2. Исполнение своих заявок. Keeper SPOT внешние заявки не обслуживает
     (ответ SPOT 7 декабря), поэтому цикл сам смотрит каждую свою
     заявку и вызывает `execute_order`, когда пул даёт не меньше
     `min_output`. Просроченные заявки снимаются.
  3. Докупка BARTR для оплаты инференса, если его меньше порога.
  3а. Обратный выкуп (`buyback`): токен пары от исполненной продажи
     меняется обратно на AXM, как только пул даёт проданное плюс
     `buyback_profit_bps`. Без модели и видеокарт.
  4. Решение модели: поставить заявку, снять заявку, обменять по рынку
     или ничего не делать. Ответ модели проверяется здесь же: сумма не
     больше предела, цена заявки не дальше заданного коридора от рынка,
     у обмена защита от проскальзывания. Непонятный ответ значит «ждать».
  5. Отправка через сейф: `{"trade": {...}}` рабочим ключом. Сейф сам
     держит белый список пар и суточные пределы, так что даже ошибка
     здесь не выведет средства наружу.

Режим `dry_run` (по умолчанию включён) делает всё, кроме отправки:
читает цепочку, спрашивает модель и пишет в журнал, что отправил бы.

Запуск:

    python3 trader.py --config trader.json            # круги без конца
    python3 trader.py --config trader.json --once     # один круг

Только стандартная библиотека Python 3.10+.
"""

import argparse
import base64
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "daemon"))

log = logging.getLogger("trader")

#: Ключи настроек и их значения по умолчанию. Обязательные — без умолчания.
DEFAULTS = {
    "rest": "https://axm-lcd.trickle.pro",
    "chain_id": "axiome-3",
    # Публичный LCD axiome-3 требует не меньше 0.05uaxm за газ.
    "gas_prices": "0.05uaxm",
    "dry_run": True,
    "interval": 60,
    # Модель: OpenAI-совместимый адрес прокси агента.
    "model_url": "http://127.0.0.1:8080/v1/chat/completions",
    "model_token": "",
    "model_name": "verified",
    # Прокси ждёт оплату задания в блоке до TX_WAIT (600 с), потом ответ
    # модели: запрос должен ждать дольше.
    "model_timeout": 1500,
    "tx_wait": 600,                # сделка сейфа в блоке, с
    "max_tokens": 400,
    # Пределы цикла. Сейф проверяет свои пределы сам, эти строже.
    "max_trade": "1000000",        # самая крупная заявка или обмен, мин. ед.
    "price_band_bps": 1000,        # заявка не дальше 10 % от рынка
    # Наценка варианта не ниже этого: при крупном лоте малая наценка не
    # окупает запуск (≈ 165 AXM на заявку, docs/анализ-размера-лота.md).
    "min_markup_bps": 0,
    "max_slippage_bps": 100,       # обмен по рынку: не хуже рынка на 1 %
    "order_expiry": 86400,         # срок заявки, с
    # Открытых своих заявок в одной паре. 1 — новая заявка в паре только
    # после исполнения или снятия прежней: иначе модель раз за разом ставит
    # ту же заявку и выбирает весь дневной предел сейфа за несколько кругов.
    "max_open_orders": 1,
    # Сколько пар показывать модели за круг (0 — все). Запрос к прокси
    # ограничен по длине, поэтому при многих парах они идут по очереди.
    "pairs_per_round": 0,
    # Предел длины запроса к модели, символов. У модели на узлах окно 4096
    # токенов, из них до 2048 на ответ; русский текст — около 2,5 символа
    # на токен. Длиннее — узел получает 400 и задание пропадает оплаченным.
    "max_prompt_chars": 3500,
    # Докупка BARTR для оплаты инференса.
    "bartr": None,                 # {"token", "pool", "min", "buy_axm"}
    # Часы, когда спрашивать модель, по UTC: "15:55-16:55". Вне окна цикл
    # не платит за инференс, а только исполняет и снимает свои заявки и
    # записывает цены — так заявка исполняется, когда бы цена ни дошла.
    # None — модель спрашивается всегда.
    "model_hours": None,
    "keeper_interval": 300,        # круг вне окна модели, с
    # Видеокарты по сигналу вместо часов. signal_file — сюда каждый круг
    # пишется, о каких парах есть что решать (есть варианты и цена ушла
    # с прошлого вопроса на min_move_bps); будильник поднимает узлы по
    # нему. model_gate — файл «узлы готовы»: пока его нет (или он старше
    # model_gate_max_age с), модель не спрашивается.
    "signal_file": None,
    "model_gate": None,
    "model_gate_max_age": 3600,
    # Не спрашивать модель (и не платить), если ни одна показанная пара не
    # сдвинулась хотя бы на столько с прошлого вопроса о ней. 0 — всегда.
    "min_move_bps": 10,
    "price_every": 600,            # как часто записывать цену в историю, с
    # Модель выбирает из вариантов, которые рассчитала программа (пара,
    # размер, наценка по размаху цены за сутки), а не придумывает числа
    # сама. Нет вариантов (пулы стоят) — модель не спрашивается.
    "options": True,
    # Обратный выкуп. Заявка сейфа продаёт AXM за токен пары; когда её
    # исполняет цикл, полученный токен2 помнится как «нога». Как только
    # пул даёт за него AXM не меньше проданного плюс buyback_profit_bps,
    # цикл сам (без модели и видеокарт) меняет токен2 обратно на AXM с
    # min_output = эта цель. Круг закрыт с прибылью в AXM. Сейфу нужен
    # предел по токену2 (`set_limit` владельцем), иначе обмен он отвергнет.
    "buyback": False,
    "buyback_profit_bps": 100,
    "state": "trader-state.json",
    "journal": "trader-journal.jsonl",
}
REQUIRED = ("account",)
PAIR_KEYS = ("pool", "orders", "token1", "token2")


class TraderError(Exception):
    pass


def in_hours(spec, now):
    """`now` (unix, UTC) внутри окна "ЧЧ:ММ-ЧЧ:ММ"; окно может переходить
    через полночь. Пустое окно — всегда."""
    if not spec:
        return True
    try:
        a, b = [int(x[:2]) * 60 + int(x[3:5]) for x in spec.split("-")]
    except (ValueError, IndexError) as e:
        raise TraderError(f"model_hours {spec!r}: нужно ЧЧ:ММ-ЧЧ:ММ") from e
    m = int(now) // 60 % 1440
    return a <= m < b if a <= b else (m >= a or m < b)


def gate_open(path, now, max_age):
    """Файл «узлы готовы» есть и не старше `max_age` с. Нет пути — открыто."""
    if not path:
        return True
    try:
        return now - os.path.getmtime(path) <= max_age
    except OSError:
        return False


def price_change(hist, now, out):
    """Сдвиг цены по истории [[t, out2], ...]: (часов назад, процент,
    сколько раз цена менялась). Берётся запись не моложе 18 ч (ближайшая к
    суткам), иначе самая старая, если ей хотя бы час. Нет — `None`."""
    if not hist or not out:
        return None
    old = [h for h in hist if now - h[0] >= 18 * 3600]
    base = old[-1] if old else hist[0]
    if now - base[0] < 3600 or not base[1]:
        return None
    since = [h[1] for h in hist if h[0] >= base[0]] + [out]
    moves = sum(1 for x, y in zip(since, since[1:]) if x != y)
    pct = (int(out) - int(base[1])) * 100 / int(base[1])
    return (now - base[0]) // 3600, pct, moves


def pair_configs(cfg):
    """Пары цикла. В настройках либо список `pairs`, либо одна пара прямо
    в корне (как раньше). Каждая пара — общие настройки плюс свои поля:
    `name`, `pool`, `orders`, `token1`, `token2`, `symbols`, при желании
    свои `max_trade`, `max_open_orders` и т.п."""
    out = []
    for p in cfg.get("pairs") or [{}]:
        c = {k: v for k, v in cfg.items() if k != "pairs"}
        c.update(p)
        sym = c.get("symbols") or ["TOKEN1", "TOKEN2"]
        c.setdefault("name", f"{sym[0]}/{sym[1]}")
        out.append(c)
    names = [c["name"] for c in out]
    if len(set(names)) != len(names):
        raise TraderError(f"имена пар повторяются: {names}")
    return out


def load_config(path):
    with open(path) as f:
        cfg = json.load(f)
    missing = [k for k in REQUIRED if not cfg.get(k)]
    for i, p in enumerate(cfg.get("pairs") or [cfg]):
        missing += [f"pairs[{i}].{k}" if "pairs" in cfg else k
                    for k in PAIR_KEYS if not p.get(k)]
    if missing:
        raise TraderError(f"в настройках нет: {', '.join(missing)}")
    out = dict(DEFAULTS)
    out.update(cfg)
    if not out["dry_run"] and not (out.get("key_file") or out.get("key")):
        raise TraderError("для сделок нужен key_file рабочего ключа сейфа")
    return out


# --- цепочка ----------------------------------------------------------------

class Lcd:
    """Чтение цепочки через LCD."""

    def __init__(self, rest, timeout=20):
        self.rest = rest.rstrip("/")
        self.timeout = timeout

    def _get(self, path):
        try:
            with urllib.request.urlopen(self.rest + path,
                                        timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            raise TraderError(f"LCD {path}: HTTP {e.code}: {body}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise TraderError(f"LCD {path}: {e}") from e

    def smart(self, contract, query):
        q = base64.b64encode(json.dumps(query).encode()).decode()
        return self._get(f"/cosmwasm/wasm/v1/contract/{contract}/smart/{q}")[
            "data"]

    def native_balance(self, address, denom):
        d = self._get(f"/cosmos/bank/v1beta1/balances/{address}/by_denom"
                      f"?denom={denom}")
        return int((d.get("balance") or {}).get("amount", 0))

    def balance(self, address, asset):
        if "native" in asset:
            return self.native_balance(address, asset["native"])
        d = self.smart(asset["cw20"], {"balance": {"address": address}})
        return int(d.get("balance", 0))


def _first_amount(d):
    """Ответ пула на запрос цены: `{"token2_amount": "…"}` или похожее.
    Берём первое число, чтобы не зависеть от имени поля."""
    if isinstance(d, (int, str)):
        return int(d)
    for v in d.values():
        try:
            return int(v)
        except (TypeError, ValueError):
            continue
    raise TraderError(f"в ответе пула нет суммы: {d!r}")


class Market:
    """Котировки AMM-пула (код 2). Сторона по имени входа."""

    def __init__(self, lcd, pool):
        self.lcd = lcd
        self.pool = pool

    def quote(self, side, amount):
        """Сколько выдаст пул за `amount` стороны `side` прямо сейчас."""
        if side == "token1":
            q = {"token1_for_token2_price": {"token1_amount": str(amount)}}
        elif side == "token2":
            q = {"token2_for_token1_price": {"token2_amount": str(amount)}}
        else:
            raise TraderError(f"сторона {side!r}")
        return _first_amount(self.lcd.smart(self.pool, q))


# --- модель -----------------------------------------------------------------

PROMPT_HEAD = """Ты торговый агент на споте Axiome. Суммы в JSON пиши в
минимальных единицах: 1 токен = 1000000.
"""

PROMPT_PAIR = """
Пара {pair}. Сейчас пул даёт:
- за {probe1_h} {sym1} ({probe1} мин. ед.): {out2_h} {sym2} ({out2} мин. ед.)
- за {probe2_h} {sym2} ({probe2} мин. ед.): {out1_h} {sym1} ({out1} мин. ед.)
Баланс сейфа: {bal1_h} {sym1} ({bal1}), {bal2_h} {sym2} ({bal2}).
{change}Открытые заявки: {orders}
amount — НЕ БОЛЬШЕ {max_trade} ({max_trade_h} {sym1}), даже если на балансе
больше: крупнее предела решение отвергается целиком.
Лимитную заявку можно ставить только с {sym1} на входе (input token1).
{sym2} продаётся только обменом по рынку (swap, input token2).
"""

PROMPT_TAIL = """
Пределы по {sym1} общие для всех пар. За круг — одно действие в одной паре.
Суммы считает программа. Ты называешь только:
- "size" — сколько отдать, в ЦЕЛЫХ токенах на входе (например "0.5");
  больше {max_size} {sym1} программа урежет до {max_size};
- "price_pct" — для заявки: на сколько процентов дороже рынка продать,
  от 0 до {band_pct} (например "2" — на 2 % выше текущей цены пула).

Ответь ОДНИМ JSON без пояснений, одним из вариантов ("pair" — имя пары
из списка выше: {names}):
{{"action":"hold","reason":"..."}}
{{"action":"place","pair":"...","input":"token1","size":"0.5","price_pct":"2","reason":"..."}}
{{"action":"cancel","pair":"...","order_id":<номер>,"reason":"..."}}
{{"action":"swap","pair":"...","input":"token1|token2","size":"0.5","reason":"..."}}
"""


PROMPT_PAIR_SHORT = """
{pair}: за {probe1_h} {sym1} пул даёт {out2_h} {sym2}. В сейфе {bal1_h} {sym1}, \
{bal2_h} {sym2}. {change}Открытые заявки: {orders}
"""

PROMPT_OPTIONS = """
Программа уже рассчитала варианты: пару, размер и цену. Выбери один или
ничего не делай. Заявка продаёт {sym1} дороже рынка и исполнится, только
если цена пула дойдёт до неё. Без исполнения снимается через {expiry_h} ч.
Варианты:
{options}
Ответь ОДНИМ JSON без пояснений:
{{"action":"option","id":<номер варианта>,"reason":"..."}}
{{"action":"hold","reason":"..."}}
"""


def trade_options(pairs, snaps, prices, now, cfg, orders):
    """Варианты заявок для модели. Наценка — от размаха цены пары за
    сутки: заявка ставится туда, куда цена за сутки уже доходила
    (половина и 90 % размаха). Пары, где цена за сутки не менялась ни
    разу, и пары с заявками на пределе вариантов не получают. Без истории
    (меньше часа) — осторожные +0,5 % и +1 %."""
    band = int(cfg["price_band_bps"]) / 100
    out = []
    for p in pairs:
        if len(orders[p["pool"]]) >= int(p.get("max_open_orders",
                                                cfg["max_open_orders"])):
            continue
        x = snaps[p["name"]]
        cur = int(x["out2"])
        if not cur:
            continue
        hist = [h for h in prices.get(p["name"]) or []
                if now - h[0] <= 86400]
        change = price_change(hist, now, cur)
        if change and not change[2]:
            continue                                  # пул стоит
        hi = max([h[1] for h in hist] + [cur])
        up = (hi - cur) * 100 / cur
        if change and up >= 0.6:
            pcts = [up * 0.5, up * 0.9]
            why = f"за сутки цена доходила до +{up:.2f} %"
        else:
            pcts = [0.5, 1.0]
            why = ("истории цены ещё нет" if not change else
                   f"за сутки цена выше текущей не поднималась больше "
                   f"+{up:.2f} %")
        size = int(p["max_trade"])
        low = int(cfg.get("min_markup_bps") or 0) / 100
        for pct, sz in ((pcts[0], size), (pcts[1], size // 2)):
            pct = min(max(round(pct, 2), low), band)
            if sz <= 0 or pct <= 0:
                continue
            out.append({"pair": p["name"], "size": human(sz),
                        "price_pct": f"{pct:g}", "why": why,
                        "sym1": (p.get("symbols") or ["TOKEN1"])[0]})
    return out


def human(n, decimals=6):
    """Минимальные единицы → целые: 651 → «0.000651»."""
    q, r = divmod(int(n), 10 ** decimals)
    return f"{q}.{r:0{decimals}d}".rstrip("0").rstrip(".")


def parse_decision(text):
    """JSON решения из ответа модели. Размышления `<think>` и обёртки
    ```json отбрасываются. Нет JSON — `hold`."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    for m in re.finditer(r"\{[^{}]*\}", text):
        try:
            d = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("action"):
            return d
    return {"action": "hold", "reason": "модель не дала решения"}


class Model:
    """Решение через OpenAI-совместимый прокси агента."""

    def __init__(self, url, token="", name="verified", timeout=600,
                 max_tokens=400, post=None):
        self.url = url
        self.token = token
        self.name = name
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.post = post or self._post

    def _post(self, body):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url, json.dumps(body).encode(),
                                     headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read())

    def decide(self, prompt):
        body = {"model": self.name, "max_tokens": self.max_tokens,
                "temperature": 0,
                "messages": [{"role": "user", "content": prompt}]}
        try:
            d = self.post(body)
            text = d["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            # Причину прокси пишет в теле ответа: без него 502 немой.
            try:
                body = e.read().decode(errors="replace")[:400]
            except Exception:
                body = ""
            return {"action": "hold",
                    "reason": f"модель недоступна: {e}: {body}"}
        except Exception as e:      # сеть, пустой ответ
            return {"action": "hold", "reason": f"модель недоступна: {e}"}
        out = parse_decision(text)
        out.setdefault("raw", text[:500])
        # Что прокси сказал о задании: номер, вердикт проверяющих, кто
        # считал, сколько заплачено. Это доказательство для журнала.
        v = d.get("verification")
        if isinstance(v, dict):
            out["verification"] = {k: v.get(k) for k in (
                "job_id", "state", "verdict", "verified", "executor",
                "txhash", "paid", "denom")}
        return out


# --- проверка решения -------------------------------------------------------

def _int(v, name):
    try:
        n = int(str(v))
    except (TypeError, ValueError):
        raise TraderError(f"{name}: не число {v!r}")
    if n <= 0:
        raise TraderError(f"{name}: должно быть больше нуля")
    return n


def _amount(decision, decimals=6):
    """Размер сделки в минимальных единицах. `size` — целые токены (новый
    формат ответа), `amount` — сразу минимальные единицы (прежний)."""
    if decision.get("size") is not None:
        try:
            v = Decimal(str(decision["size"]).replace(",", ".").strip())
        except InvalidOperation:
            raise TraderError(f"size: не число {decision['size']!r}")
        n = int(v * (10 ** decimals))
        if n <= 0:
            raise TraderError("size: должно быть больше нуля")
        return n
    return _int(decision.get("amount"), "amount")


def validate(decision, cfg, market, orders, now):
    """Решение модели → сообщение сейфу `{"trade": …}` или None (ждать).
    Любое нарушение пределов — `TraderError`: такое решение не исполняется."""
    action = decision.get("action")
    pool = cfg["pool"]
    max_trade = int(cfg["max_trade"])
    if action == "hold":
        return None
    if action == "cancel":
        oid = _int(decision.get("order_id"), "order_id")
        if oid not in orders:
            raise TraderError(f"заявка {oid} не наша")
        return {"cancel_order": {"pool": pool, "id": oid}}
    if action not in ("place", "swap"):
        raise TraderError(f"неизвестное действие {action!r}")
    side = decision.get("input")
    if side not in ("token1", "token2"):
        raise TraderError(f"input {side!r}")
    amount = _amount(decision)
    # Предел — в токене1; для токена2 — сколько пул даёт за предел токена1.
    limit = max_trade if side == "token1" else \
        market.quote("token1", max_trade)
    if amount > limit:
        # Модель (8B) путается в числах и ставит весь баланс. Решение
        # «что и куда» оставляем ей, а размер урезаем до предела.
        decision["adjusted"] = f"amount {amount} урезан до предела {limit}"
        amount = limit
    market_out = market.quote(side, amount)
    if market_out <= 0:
        raise TraderError("пул ничего не даёт за эту сумму")
    # Side в сейфе — cw_serde, то есть строчными: "token1" / "token2".
    pool_side = side
    if action == "swap":
        slip = int(cfg["max_slippage_bps"])
        min_output = market_out * (10000 - slip) // 10000
        if min_output <= 0:
            raise TraderError("сумма слишком мала для обмена")
        return {"swap": {"pool": pool, "input": pool_side,
                         "amount": str(amount), "min_output": str(min_output)}}
    # place
    if side != "token1" or "native" not in cfg["token1"]:
        raise TraderError("заявка возможна только с родной монетой на входе")
    if len(orders) >= int(cfg["max_open_orders"]):
        raise TraderError("открытых заявок уже предел")
    band = int(cfg["price_band_bps"])
    lo = market_out * (10000 - band) // 10000
    hi = market_out * (10000 + band) // 10000
    if decision.get("price_pct") is not None:
        # Цену считает программа от рынка: модель называет только наценку.
        try:
            bps = int(round(float(str(decision["price_pct"])
                                  .replace(",", ".").strip("% ")) * 100))
        except ValueError:
            raise TraderError(f"price_pct: не число "
                              f"{decision['price_pct']!r}")
        bps = max(-band, min(band, bps))
        min_output = market_out * (10000 + bps) // 10000
    else:
        min_output = _int(decision.get("min_output"), "min_output")
    if min_output <= 0:
        raise TraderError("сумма слишком мала для заявки")
    if not lo <= min_output <= hi:
        raise TraderError(f"min_output {min_output} вне коридора {lo}..{hi} "
                          f"(рынок {market_out})")
    # Срок в заявку не пишем: хранилище SPOT отвергает наш срок («invalid
    # amount, minimum or expiry», 12 декабря), а `expires: 0` у него
    # поддержан. Просроченные заявки снимает сам цикл (`keeper_actions`).
    expires = 0
    return {"place_order": {"pool": pool, "input": pool_side,
                            "amount": str(amount),
                            "min_output": str(min_output),
                            "expires": expires}}


# --- заявки -----------------------------------------------------------------

def order_ids_from_tx(result, orders_contract):
    """Номер новой заявки из событий сделки. Список заявок SPOT нельзя
    отфильтровать по владельцу, поэтому свои номера берём отсюда."""
    found = []
    events = ((result or {}).get("tx") or {}).get("events") or []
    for ev in events:
        if ev.get("type") != "wasm":
            continue
        attrs = {a.get("key"): a.get("value")
                 for a in ev.get("attributes") or []}
        if attrs.get("_contract_address") != orders_contract:
            continue
        for key in ("order_id", "id"):
            if attrs.get(key, "").isdigit():
                found.append(int(attrs[key]))
                break
    return found


def tx_fee(res):
    """Комиссия сделки в uaxm из ответа цепочки (0, если её там нет)."""
    try:
        coins = res["tx"]["tx"]["auth_info"]["fee"]["amount"]
    except (KeyError, TypeError):
        return 0
    return sum(int(c.get("amount", 0)) for c in coins
               if c.get("denom") == "uaxm")


def keeper_actions(lcd, market, cfg, orders, now, placed=None, seen=None):
    """Что сделать со своими заявками: исполнить, снять или забыть.
    `placed` — {номер: когда поставлена}: по нему цикл снимает заявки
    старше `order_expiry`. В `seen` (если передан) — номер → (заявка,
    сколько пул даёт за неё сейчас) для исполняемых заявок. Возвращает
    (сообщения сейфу, ушедшие номера)."""
    placed = placed or {}
    ttl = int(cfg.get("order_expiry") or 0)
    msgs, gone = [], []
    for oid in sorted(orders):
        try:
            o = lcd.smart(cfg["orders"], {"order": {"id": oid}})
        except TraderError as e:
            if "not found" in str(e).lower():
                gone.append(oid)     # исполнена или снята
                continue
            raise
        expires = int(o.get("expires") or 0)
        at = placed.get(oid)
        if (expires and expires <= now) or (ttl and at and now - at >= ttl):
            msgs.append({"cancel_order": {"pool": cfg["pool"], "id": oid}})
            continue
        out = market.quote(o["input"], int(o["amount"]))
        if out >= int(o["min_output"]):
            msgs.append({"execute_order": {"pool": cfg["pool"], "id": oid}})
            if seen is not None:
                seen[oid] = (o, out)
    return msgs, gone


def open_leg(pair, order, out, now):
    """Нога выкупа после исполненной продажи: сколько AXM продано и
    сколько токена2 получено. Получено не меньше `min_output` заявки;
    `out` — котировка пула в момент исполнения."""
    got = max(int(order["min_output"]), 0)
    if out and int(out) > got:
        got = int(out)
    return {"pair": pair["name"], "sold": int(order["amount"]),
            "got": got, "t": int(now)}


def buyback_action(leg, market, have, cfg):
    """Обмен токена2 ноги обратно на AXM, если пул даёт не меньше цели.
    `have` — сколько токена2 в сейфе. Возвращает (сообщение, цель) или
    (None, цель)."""
    target = leg["sold"] * (10000 + int(cfg.get("buyback_profit_bps")
                                        or 0)) // 10000
    amount = min(int(leg["got"]), int(have))
    if amount <= 0:
        return None, target
    if market.quote("token2", amount) < target:
        return None, target
    return {"swap": {"pool": cfg["pool"], "input": "token2",
                     "amount": str(amount), "min_output": str(target)}}, \
        target


def topup_bartr(lcd, cfg):
    """Сообщение сейфу на докупку BARTR, если его меньше порога."""
    b = cfg.get("bartr")
    if not b:
        return None
    have = lcd.balance(cfg["account"], {"cw20": b["token"]})
    if have >= int(b["min"]):
        return None
    amount = int(b["buy_axm"])
    out = Market(lcd, b["pool"]).quote("token1", amount)
    min_output = out * (10000 - int(cfg["max_slippage_bps"])) // 10000
    if min_output <= 0:
        return None
    return {"swap": {"pool": b["pool"], "input": "token1",
                     "amount": str(amount), "min_output": str(min_output)}}


# --- цикл -------------------------------------------------------------------

class Trader:
    def __init__(self, cfg, lcd=None, model=None, wallet=None,
                 clock=time.time):
        self.cfg = cfg
        self.lcd = lcd or Lcd(cfg["rest"])
        self.pairs = pair_configs(cfg)
        self.markets = {p["name"]: Market(self.lcd, p["pool"])
                        for p in self.pairs}
        self.model = model or Model(cfg["model_url"], cfg["model_token"],
                                    cfg["model_name"], cfg["model_timeout"],
                                    cfg["max_tokens"])
        self.wallet = wallet
        self.clock = clock
        state = self._load_state()
        self.cursor = int(state.get("cursor", 0))
        #: пара → [[t, out2], ...] за двое суток: сдвиг цены для модели.
        self.prices = state.get("prices") or {}
        #: пара → out2, когда о ней последний раз спрашивали модель.
        self.asked = state.get("asked") or {}
        #: пары, о которых есть что решать (сигнал будильнику).
        self.signal = list(state.get("signal") or [])
        #: сутки (UTC), за которые уже записано «предел исчерпан».
        self._limit_day = None
        #: номер заявки → когда поставлена (для снятия по сроку).
        self.placed = {int(k): int(v)
                       for k, v in (state.get("placed") or {}).items()}
        #: ноги выкупа: проданный AXM ждёт обмена токена2 обратно.
        self.legs = list(state.get("legs") or [])
        saved = state.get("orders", [])
        if isinstance(saved, list):
            # Состояние одной пары из прежней версии.
            saved = {self.pairs[0]["pool"]: saved}
        #: pool → номера своих заявок.
        self.orders = {p["pool"]: set(saved.get(p["pool"], []))
                       for p in self.pairs}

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
            json.dump({"orders": {k: sorted(v)
                                  for k, v in self.orders.items()},
                       "cursor": self.cursor,
                       "prices": self.prices,
                       "asked": self.asked,
                       "signal": self.signal,
                       "legs": self.legs,
                       "placed": {str(k): v for k, v in self.placed.items()
                                  if any(k in o for o in
                                         self.orders.values())}}, f)
        os.replace(tmp, self.cfg["state"])

    def journal(self, kind, **data):
        rec = {"t": int(self.clock()), "kind": kind, **data}
        log.info("%s %s", kind, json.dumps(data, ensure_ascii=False))
        if self.cfg.get("journal"):
            with open(self.cfg["journal"], "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def send(self, msg, why, pair=None):
        """Сообщение сейфу. В dry_run только запись в журнал."""
        name = pair["name"] if pair else None
        if self.cfg["dry_run"]:
            self.journal("dry_run", why=why, pair=name, msg={"trade": msg})
            return None
        res = self.wallet.send({"trade": msg}, contract=self.cfg["account"])
        self.journal("sent", why=why, pair=name, msg={"trade": msg},
                     txhash=res.get("txhash"), fee=tx_fee(res))
        if "place_order" in msg and pair:
            new = order_ids_from_tx(res, pair["orders"])
            if not new:
                self.journal("warn", text="номер заявки не найден в событиях",
                             txhash=res.get("txhash"))
            self.orders[pair["pool"]].update(new)
            for oid in new:
                self.placed[oid] = int(self.clock())
                # Сколько лежит в заявке: отчёт считает это частью сейфа.
                self.journal("placed", pair=name, id=oid,
                             input=msg["place_order"]["input"],
                             amount=msg["place_order"]["amount"])
        return res

    def wallet_address(self):
        if self.cfg.get("wallet_address"):
            return self.cfg["wallet_address"]
        addr = getattr(self.wallet, "address", None)
        return addr() if callable(addr) else addr

    def snapshot(self, p):
        """Рынок и баланс пары: для запроса модели и для журнала."""
        probe1 = int(p.get("probe1", 1000000))
        probe2 = int(p.get("probe2", 1000000))
        m = self.markets[p["name"]]
        return {"probe1": probe1, "probe2": probe2,
                "out2": m.quote("token1", probe1),
                "out1": m.quote("token2", probe2),
                "bal1": self.lcd.balance(p["account"], p["token1"]),
                "bal2": self.lcd.balance(p["account"], p["token2"])}

    def shown(self):
        """Пары этого круга: все или очередное окно по `pairs_per_round`.
        Пары со своими открытыми заявками показываются всегда: модели
        нужно видеть, что снимать."""
        n = int(self.cfg.get("pairs_per_round") or 0)
        if self.cfg.get("model_gate") and self.signal:
            # Узлы подняты по сигналу: спрашивать о тех парах, ради
            # которых подняты.
            want = [p for p in self.pairs if p["name"] in self.signal]
            want = want[:n] if n else want
            busy = [p for p in self.pairs
                    if self.orders[p["pool"]] and p not in want]
            return busy + want
        if not n or n >= len(self.pairs):
            return list(self.pairs)
        k = len(self.pairs)
        window = [self.pairs[(self.cursor + i) % k] for i in range(n)]
        busy = [p for p in self.pairs
                if self.orders[p["pool"]] and p not in window]
        return busy + window

    def record_price(self, p, out, now):
        hist = self.prices.setdefault(p["name"], [])
        if hist and now - hist[-1][0] < int(self.cfg.get("price_every") or 0):
            return
        hist.append([int(now), int(out)])
        while hist and now - hist[0][0] > 48 * 3600:
            hist.pop(0)

    def axm_left(self, now, t1=None):
        """Сколько token1 сейф ещё даст продать сегодня (сутки UTC, как
        считает контракт). None — не прочитано: тогда не ограничиваем.

        14.12 ночью модель трижды выбирала заявку, которую сейф отверг
        («daily trading limit exceeded»): вопрос модели и газ узлов были
        оплачены впустую. Варианты больше остатка теперь не предлагаются,
        а без вариантов нет ни сигнала, ни вопроса."""
        # token1 — у каждой пары свой (в корне настроек его может не быть,
        # если пары заданы списком `pairs`: 15.12 тут был KeyError).
        t1 = t1 if t1 is not None else self.cfg["token1"]
        key = (f"native:{t1['native']}" if "native" in t1
               else f"cw20:{t1.get('cw20')}")
        try:
            pol = self.lcd.smart(self.cfg["account"], {"trade_policy": {}})
            lim = dict(pol["limits"]).get(key)
        except Exception as e:  # noqa: BLE001 — предел подождёт
            log.warning("предел сейфа не прочитан: %s", e)
            return None
        if not lim:
            return None
        spent = int(lim["spent"]) if int(lim["day"]) == now // 86400 else 0
        return max(int(lim["daily"]) - spent, 0)

    def feasible(self, opts, now):
        if not opts:
            return opts
        t1s = {p["name"]: p["token1"] for p in self.pairs}
        accts = {p["name"]: p.get("account") or self.cfg.get("account")
                 for p in self.pairs}
        lefts = {}

        def left_for(o):
            """Меньшее из остатка дневного предела и того, что лежит в
            сейфе: заявка на 5 000 AXM при 5 AXM в сейфе — та же пустая
            трата вопроса модели, что и сверх предела."""
            t1 = t1s.get(o["pair"]) or self.cfg.get("token1")
            acct = accts.get(o["pair"])
            k = json.dumps([t1, acct], sort_keys=True)
            if k not in lefts:
                lim = self.axm_left(now, t1) if t1 else None
                try:
                    have = int(self.lcd.balance(acct, t1)) if t1 and acct \
                        else None
                except Exception as e:  # noqa: BLE001 — не ограничиваем
                    log.warning("остаток сейфа не прочитан: %s", e)
                    have = None
                known = [v for v in (lim, have) if v is not None]
                lefts[k] = min(known) if known else None
            return lefts[k]

        # Размер варианта — в целых токенах («0.5»), предел — в микро.
        def units(o):
            return Decimal(str(o["size"])) * 1_000_000
        ok = [o for o in opts
              if left_for(o) is None or units(o) <= left_for(o)]
        known = [v for v in lefts.values() if v is not None]
        left = min(known) if known else 0
        if opts and not ok and self._limit_day != now // 86400:
            self._limit_day = now // 86400
            self.journal("skip", reason=f"дневной предел сейфа исчерпан или в сейфе не хватает: "
                         f"осталось {left / 1e6:g}, а меньший вариант "
                         f"{min(Decimal(str(o['size'])) for o in opts):g}")
        return ok

    def buyback(self, now):
        """Закрыть ноги, у которых пул уже даёт AXM не меньше цели."""
        by_name = {p["name"]: p for p in self.pairs}
        keep = []
        for leg in self.legs:
            p = by_name.get(leg["pair"])
            if not p:
                keep.append(leg)
                continue
            try:
                have = self.lcd.balance(self.cfg["account"], p["token2"])
                m, target = buyback_action(leg, self.markets[p["name"]],
                                           have, p)
            except Exception as e:  # noqa: BLE001 — следующий круг
                log.warning("выкуп %s: %s", p["name"], e)
                keep.append(leg)
                continue
            if not m:
                keep.append(leg)
                continue
            try:
                self.send(m, "buyback", p)
            except Exception as e:  # noqa: BLE001 — нога остаётся
                self.journal("error", text=f"выкуп {p['name']}: {e}"[:400])
                keep.append(leg)
                continue
            if self.cfg["dry_run"]:
                keep.append(leg)
                continue
            self.journal("buyback", pair=p["name"], sold=leg["sold"],
                         back_min=target, spent2=m["swap"]["amount"],
                         profit_min=target - leg["sold"], id=leg.get("id"))
        self.legs = keep

    def model_window(self, now):
        return (in_hours(self.cfg.get("model_hours"), now) and gate_open(
            self.cfg.get("model_gate"), now,
            int(self.cfg.get("model_gate_max_age") or 3600)))

    def update_signal(self, now):
        """Цены всех пар в историю и сигнал: пары, у которых есть варианты
        заявки и цена ушла с прошлого вопроса модели на min_move_bps (или
        о них не спрашивали). Пишется в signal_file каждый круг — будильник
        видит и что сигнал есть, и что он свежий."""
        snaps = {}
        for p in self.pairs:
            try:
                out = self.markets[p["name"]].quote(
                    "token1", int(p.get("probe1", 1000000)))
            except Exception as e:  # noqa: BLE001 — цена подождёт
                log.warning("цена %s: %s", p["name"], e)
                continue
            self.record_price(p, out, now)
            snaps[p["name"]] = {"out2": int(out)}
        if not self.cfg.get("signal_file"):
            return
        pairs = [p for p in self.pairs if p["name"] in snaps]
        opts = self.feasible(trade_options(pairs, snaps, self.prices, now,
                                           self.cfg, self.orders), now)
        bps = int(self.cfg.get("min_move_bps") or 0)
        sig, why = [], {}
        for name in dict.fromkeys(o["pair"] for o in opts):
            cur, was = snaps[name]["out2"], self.asked.get(name)
            if was and abs(cur - was) * 10000 < bps * was:
                continue
            sig.append(name)
            why[name] = ("о паре модель ещё не спрашивали" if not was else
                         f"цена ушла на {(cur - was) * 100 / was:+.2f} % "
                         "с прошлого вопроса")
        if sig != self.signal:
            self.journal("signal", pairs=sig, why=why)
        self.signal = sig
        path = self.cfg["signal_file"]
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"t": now, "pairs": sig, "why": why}, f,
                      ensure_ascii=False)
        os.replace(tmp, path)

    def change_text(self, p, out):
        c = price_change(self.prices.get(p["name"]), int(self.clock()), out)
        if not c:
            return ""
        h, pct, moves = c
        if not moves:
            return f"За {h} ч цена не менялась ни разу: в пуле нет сделок.\n"
        return (f"За {h} ч цена изменилась на {pct:+.2f} %, "
                f"изменений цены: {moves}.\n")

    def orders_text(self, p):
        own = sorted(self.orders[p["pool"]])
        if not own:
            return "нет"
        text = ", ".join(f"№{o}" for o in own)
        if len(own) >= int(p.get("max_open_orders",
                                 self.cfg["max_open_orders"])):
            text += (" — это предел: новую заявку в этой паре не ставь "
                     "(можно cancel или действие в другой паре)")
        return text

    def prompt(self, snaps=None, pairs=None, options=None):
        pairs = pairs or self.pairs
        snaps = snaps or {p["name"]: self.snapshot(p) for p in pairs}
        if options is not None:
            return self.prompt_options(snaps, pairs, options)
        parts = [PROMPT_HEAD]
        for p in pairs:
            sym1, sym2 = p.get("symbols") or ["TOKEN1", "TOKEN2"]
            x = snaps[p["name"]]
            parts.append(PROMPT_PAIR.format(
                pair=p["name"], sym1=sym1, sym2=sym2,
                probe1=x["probe1"], probe1_h=human(x["probe1"]),
                out2=x["out2"], out2_h=human(x["out2"]),
                probe2=x["probe2"], probe2_h=human(x["probe2"]),
                out1=x["out1"], out1_h=human(x["out1"]),
                bal1=x["bal1"], bal1_h=human(x["bal1"]),
                bal2=x["bal2"], bal2_h=human(x["bal2"]),
                orders=self.orders_text(p),
                change=self.change_text(p, x["out2"]),
                max_trade=p["max_trade"], max_trade_h=human(p["max_trade"])))
        sym1 = (self.pairs[0].get("symbols") or ["TOKEN1"])[0]
        parts.append(PROMPT_TAIL.format(
            band_pct=f'{int(self.cfg["price_band_bps"]) / 100:g}', sym1=sym1,
            max_size=human(self.cfg["max_trade"]),
            names=", ".join(p["name"] for p in pairs)))
        return "".join(parts)

    def prompt_options(self, snaps, pairs, options):
        parts = ["Ты торговый агент на споте Axiome.\n"]
        for p in pairs:
            sym1, sym2 = p.get("symbols") or ["TOKEN1", "TOKEN2"]
            x = snaps[p["name"]]
            parts.append(PROMPT_PAIR_SHORT.format(
                pair=p["name"], sym1=sym1, sym2=sym2,
                probe1_h=human(x["probe1"]), out2_h=human(x["out2"]),
                bal1_h=human(x["bal1"]), bal2_h=human(x["bal2"]),
                change=self.change_text(p, x["out2"]).replace("\n", " "),
                orders=self.orders_text(p)))
        sym1 = (self.pairs[0].get("symbols") or ["TOKEN1"])[0]
        lines = [f"{i}) {o['pair']}: заявка — продать {o['size']} "
                 f"{o['sym1']} на {o['price_pct']} % дороже рынка "
                 f"({o['why']})" for i, o in enumerate(options, 1)]
        parts.append(PROMPT_OPTIONS.format(
            sym1=sym1, expiry_h=f'{int(self.cfg["order_expiry"]) / 3600:g}',
                                           options="\n".join(lines)))
        return "".join(parts)

    def pair_for(self, decision, pairs=None):
        """Пара решения — только из показанных модели. Без поля `pair` —
        если показана одна пара."""
        pairs = pairs or self.pairs
        name = decision.get("pair")
        if name is None and len(pairs) == 1:
            return pairs[0]
        for p in pairs:
            if p["name"] == name:
                return p
        raise TraderError(f"пара {name!r} не из списка")

    def step(self):
        now = int(self.clock())
        acted = False
        # 1–2. свои заявки в каждой паре
        for p in self.pairs:
            own = self.orders[p["pool"]]
            seen = {}
            msgs, gone = keeper_actions(self.lcd, self.markets[p["name"]], p,
                                        own, now, self.placed, seen)
            for oid in gone:
                acted = True
                own.discard(oid)
                self.journal("order_gone", pair=p["name"], id=oid)
            for m in msgs:
                acted = True
                self.send(m, "keeper", p)
                if not self.cfg["dry_run"]:
                    oid = next(iter(m.values()))["id"]
                    own.discard(oid)
                    if "execute_order" in m and oid in seen and \
                            self.cfg.get("buyback") and \
                            seen[oid][0].get("input") == "token1":
                        leg = open_leg(p, *seen[oid], now)
                        leg["id"] = oid
                        self.legs.append(leg)
                        self.journal("leg_open", **leg)
        # обратный выкуп: без модели, по котировке пула
        if self.cfg.get("buyback"):
            self.buyback(now)
        self.update_signal(now)
        if not self.model_window(now):
            # Вне окна модели: только свои заявки (выше), история цен и
            # сигнал будильнику.
            self._save_state()
            return
        if self.cfg.get("model_gate") and not self.signal and not acted:
            # Узлы подняты, но решать уже нечего — не платить за вопрос.
            self.journal("skip", reason="узлы подняты, но сигнала нет: "
                         "о всех парах модель уже спросили")
            self._save_state()
            return
        # 3. BARTR на инференс
        m = topup_bartr(self.lcd, self.cfg)
        if m:
            self.send(m, "bartr_topup")
        # 4–5. одно решение модели на все пары
        snaps = {}
        shown = self.shown()
        if int(self.cfg.get("pairs_per_round") or 0):
            self.cursor = (self.cursor + int(self.cfg["pairs_per_round"])) \
                % len(self.pairs)
        for p in shown:
            x = self.snapshot(p)
            snaps[p["name"]] = x
            self.record_price(p, x["out2"], now)
            self.journal("market", pair=p["name"], probe=x["probe1"],
                         out=x["out2"], bal1=x["bal1"], bal2=x["bal2"],
                         orders=sorted(self.orders[p["pool"]]))
        # Кошелёк агента платит за модель и газ: по нему отчёт считает
        # расходы.
        addr = self.wallet_address()
        if addr:
            try:
                self.journal("wallet", address=addr,
                             bal=self.lcd.native_balance(addr, "uaxm"))
            except Exception as e:  # noqa: BLE001 — отчёт, не торговля
                log.warning("баланс кошелька: %s", e)
        opts = None
        if self.cfg.get("options"):
            opts = self.feasible(trade_options(shown, snaps, self.prices, now,
                                               self.cfg, self.orders), now)
            if not opts:
                self.journal("skip", reason="вариантов нет: у показанных "
                             "пар цена за сутки стоит или заявки на пределе")
                self._save_state()
                return
        text = self.prompt(snaps, shown, opts)
        limit = int(self.cfg.get("max_prompt_chars") or 0)
        while limit and len(text) > limit and len(shown) > 1:
            # Не влезает в окно модели: убираем пары с конца окна (пары
            # со своими заявками стоят первыми и остаются).
            shown = shown[:-1]
            if opts is not None:
                names = {p["name"] for p in shown}
                opts = [o for o in opts if o["pair"] in names]
            text = self.prompt(snaps, shown, opts)
        if limit and len(text) > limit:
            self.journal("rejected", reason=f"запрос {len(text)} символов "
                         f"длиннее предела {limit}: вопрос модели не задан")
            self._save_state()
            return
        bps = int(self.cfg.get("min_move_bps") or 0)
        if bps and not acted and all(
                self.asked.get(p["name"]) and abs(
                    snaps[p["name"]]["out2"] - self.asked[p["name"]]
                ) * 10000 < bps * self.asked[p["name"]]
                for p in shown):
            # Цены те же, что при прошлом вопросе: ответ был бы тем же, а
            # вопрос стоит денег.
            self.journal("skip", reason="цены показанных пар не сдвинулись "
                         f"на {bps / 100:g} % с прошлого вопроса модели")
            self._save_state()
            return
        for p in shown:
            self.asked[p["name"]] = snaps[p["name"]]["out2"]
        decision = self.model.decide(text)
        if decision.get("action") == "option" and opts:
            # Вариант → обычное решение «заявка»: дальше те же проверки.
            try:
                o = opts[int(str(decision.get("id")).strip()) - 1]
                decision.update(action="place", pair=o["pair"],
                                input="token1", size=o["size"],
                                price_pct=o["price_pct"])
            except (ValueError, IndexError):
                decision["action"] = "hold"
                decision["reason"] = (f"нет варианта {decision.get('id')!r}: "
                                      + str(decision.get("reason") or ""))
        self.journal("decision", decision=decision)
        m = pair = None
        try:
            if decision.get("action") != "hold":
                pair = self.pair_for(decision, shown)
                m = validate(decision, pair, self.markets[pair["name"]],
                             self.orders[pair["pool"]], now)
        except TraderError as e:
            self.journal("rejected", reason=str(e))
            m = None
        if m and decision.get("adjusted"):
            self.journal("adjusted", reason=decision["adjusted"])
        if m:
            self.send(m, "model", pair)
        self._save_state()

    def run(self, once=False):
        while True:
            try:
                self.step()
            except Exception as e:      # сеть, LCD, сделка: следующий круг
                self.journal("error", text=str(e)[:400])
            if once:
                return
            inside = self.model_window(self.clock())
            time.sleep(int(self.cfg["interval"] if inside
                           else self.cfg.get("keeper_interval") or 300))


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
                         wait=int(cfg.get("tx_wait") or 600))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(a.config)
    w = None if cfg["dry_run"] else make_wallet(cfg)
    log.info("сейф %s, пары %s, %s", cfg["account"],
             ", ".join(p["name"] for p in pair_configs(cfg)),
             "БЕЗ СДЕЛОК (dry_run)" if cfg["dry_run"] else "СДЕЛКИ ВКЛЮЧЕНЫ")
    Trader(cfg, wallet=w).run(once=a.once)


if __name__ == "__main__":
    main()
