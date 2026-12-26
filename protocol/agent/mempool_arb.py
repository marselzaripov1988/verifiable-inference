#!/usr/bin/env python3
"""Круги арбитража по мемпулу узла: только расчёт, сделок не отправляет.

Арбитражный бот (`arb_bot.py`) читает пулы раз в 30 секунд, а крупный обмен
и ответный круг конкурента часто ложатся в один блок. Этот файл проверяет,
что даст чтение мемпула: видит чужой обмен до блока, считает резервы пулов
после него и круг, который бот отправил бы следом.

Как это работает:

  1. Раз в `poll` секунд — `/unconfirmed_txs` своего узла. Транзакции
     разбираются здесь же (protobuf без библиотек), вложенные в authz
     MsgExec тоже: так ходит конкурент.
  2. На каждом новом блоке — свежие резервы пулов, через которые проходят
     круги. К ним по порядку применяются все ожидающие обмены: узлы сети
     ставят транзакции в порядке прихода, и наш круг встал бы за ними.
     Обмен, который не проходит свой min_output, резервов не меняет.
  3. Если после этого круг выгоден, в журнал пишется `would_send`: круг,
     лот, прибыль и задержка от появления обмена до готового расчёта.
  4. Когда обмен попал в блок, пишется `outcome`: кто следующим тронул те же
     пулы и видели ли мы его раньше, чем посчитали свой круг.

Ключа, кошелька и отправки в этом файле нет: сделать сделку он не может.
Журнал свой, файлов работающего бота он не трогает.

Чего оценка не учитывает: порядок в мемпуле нашего узла и узла, который
собирает блок, может отличаться; симуляция, подпись и рассылка настоящего
круга добавят задержку.

    python3 mempool_arb.py --config mempool.json
    python3 mempool_arb.py --config mempool.json --once

Только стандартная библиотека Python 3.10+.
"""
import argparse
import base64
import hashlib
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import routes  # noqa: E402

log = logging.getLogger("mempool")

DEFAULTS = {
    "rpc": "http://127.0.0.1:26657",
    "rest": "http://127.0.0.1:1317",
    "pool_codes": [2],             # коды пулов спота
    "poll": 0.2,                   # с между чтениями мемпула
    "pool_refresh": 3600,          # список пулов и комиссии, с
    "min_liquidity_axm": 500,
    "max_trade": "5000000000",     # потолок входа, uaxm (предел сейфа)
    "min_profit": "500000",        # чистый выигрыш после газа, uaxm
    "max_hops": 4,
    # Газ круга через новый сейф: 3 шага ≈ 2,25 AXM, 4 шага ≈ 3,1 AXM.
    "gas_base": -300000,
    "gas_per_hop": 850000,
    "outcome_wait": 60,            # с ждать обмен в блоке
    "journal": "mempool-journal.jsonl",
}

EXECUTE = "/cosmwasm.wasm.v1.MsgExecuteContract"
AUTHZ = "/cosmos.authz.v1beta1.MsgExec"


# --- разбор транзакции ------------------------------------------------------

def fields(buf):
    """Поля protobuf-сообщения: (номер, значение). Байты для длинных полей,
    число для varint."""
    i, n = 0, len(buf)

    def varint():
        nonlocal i
        v = s = 0
        while True:
            if i >= n or s > 63:
                raise ValueError("обрыв varint")
            b = buf[i]
            i += 1
            v |= (b & 127) << s
            if b < 128:
                return v
            s += 7

    while i < n:
        tag = varint()
        num, wire = tag >> 3, tag & 7
        if wire == 0:
            yield num, varint()
            continue
        size = {1: 8, 5: 4}.get(wire)
        if wire == 2:
            size = varint()
        if size is None or i + size > n:
            raise ValueError(f"поле {num}: тип {wire}")
        yield num, buf[i:i + size]
        i += size


def _calls(any_msg, depth=0):
    url, value = "", b""
    for num, v in fields(any_msg):
        if num == 1:
            url = v.decode()
        elif num == 2:
            value = v
    if url == EXECUTE:
        sender = contract = ""
        msg = {}
        for num, v in fields(value):
            if num == 1:
                sender = v.decode()
            elif num == 2:
                contract = v.decode()
            elif num == 3:
                msg = json.loads(v)
        return [(sender, contract, msg if isinstance(msg, dict) else {})]
    if url == AUTHZ and depth < 3:
        out = []
        for num, v in fields(value):
            if num == 2:
                out += _calls(v, depth + 1)
        return out
    return []


def tx_calls(raw):
    """Вызовы контрактов транзакции: [(отправитель, контракт, сообщение)].
    Непонятная транзакция — пустой список."""
    try:
        body = next((v for num, v in fields(raw) if num == 1), b"")
        out = []
        for num, v in fields(body):
            if num == 1:
                out += _calls(v)
        return out
    except (ValueError, TypeError, AttributeError, UnicodeDecodeError,
            RecursionError):
        return []


def tx_hash(raw):
    return hashlib.sha256(raw).hexdigest().upper()


# --- резервы после чужих обменов --------------------------------------------

class Rejected(Exception):
    """Вызов в пуле не пройдёт: транзакция откатится целиком."""


SCALE = 10 ** 4


def fee_parts(info):
    """Комиссия пула → (вся, протокола), в сотых долях процента × 100."""
    pct = lambda k: int(Decimal(str(info.get(k) or 0)) * SCALE)
    lp, proto = pct("lp_fee_percent"), pct("protocol_fee_percent")
    return lp + proto, proto


def swap(snap, fees, pool, side, amount):
    """Обмен в пуле: меняет резервы в `snap` на месте, возвращает выход.
    Комиссия протокола в резерв не попадает, комиссия LP остаётся в нём."""
    p = snap[pool]
    r1, r2 = int(p[1]), int(p[3])
    r_in, r_out = (r1, r2) if side == "token1" else (r2, r1)
    total, proto = fees[pool]
    full = 100 * SCALE
    if amount <= 0 or r_in <= 0 or r_out <= 0:
        raise Rejected("пустой обмен")
    x = amount * (full - total)
    got = r_out * x // (r_in * full + x)
    r_in += amount - amount * proto // full
    r_out -= got
    r1, r2 = (r_in, r_out) if side == "token1" else (r_out, r_in)
    snap[pool] = [p[0], str(r1), p[2], str(r2)]
    return got


def _side(name):
    side = str(name).lower()
    if side not in ("token1", "token2"):
        raise Rejected(f"сторона {name!r}")
    return side


def _at_least(got, floor):
    if got < int(floor or 0):
        raise Rejected("меньше min_output")


def apply_calls(snap, fees, calls):
    """Применить вызовы одной транзакции к срезу. Возвращает новый срез и
    множество тронутых пулов. Откат — тот же срез и пустое множество.
    Срез не меняется на месте. Пулов вне среза, ликвидности и обменов внутри
    чужих контрактов расчёт не видит: на следующем блоке резервы всё равно
    перечитываются."""
    new, touched = dict(snap), set()
    try:
        for _, contract, msg in calls:
            if contract not in new:
                continue
            kind, a = next(iter(msg.items()), ("", {}))
            if not isinstance(a, dict):
                continue
            if kind in ("swap", "swap_and_send_to"):
                got = swap(new, fees, contract, _side(a["input_token"]),
                           int(a["input_amount"]))
                _at_least(got, a.get("min_output", a.get("min_token")))
                touched.add(contract)
            elif kind == "pass_through_swap":
                # Второй пул принимает промежуточный токен; какая это у него
                # сторона, видно по самому токену.
                side = _side(a["input_token"])
                mid = new[contract][2 if side == "token1" else 0]
                got = swap(new, fees, contract, side,
                           int(a["input_token_amount"]))
                touched.add(contract)
                nxt = a["output_amm_address"]
                if nxt not in new:
                    continue
                if mid not in (new[nxt][0], new[nxt][2]):
                    raise Rejected("пулы не стыкуются")
                got = swap(new, fees, nxt,
                           "token1" if new[nxt][0] == mid else "token2", got)
                _at_least(got, a.get("output_min_token"))
                touched.add(nxt)
    except (Rejected, KeyError, TypeError, ValueError):
        return snap, set()
    return new, touched


def share(fees):
    """Комиссии для routes.py: доля от входа."""
    return {p: f[0] / (100 * SCALE) for p, f in fees.items()}


def find(snap, fees, touched, cfg):
    """Лучший круг через тронутые пулы или None."""
    gas = lambda hops: routes.gas_cost(hops, cfg["gas_base"],
                                       cfg["gas_per_hop"], 1)
    good = routes.best_routes(snap, share(fees), max_hops=int(cfg["max_hops"]),
                              cap=int(cfg["max_trade"]), gas=gas)
    for o in good:
        if o.net < int(cfg["min_profit"]):
            return None
        if any(h.pool in touched for h in o.route):
            return o
    return None


# --- узел -------------------------------------------------------------------

class NodeError(Exception):
    pass


class Node:
    """Чтение своего узла: RPC (мемпул, блоки) и LCD (пулы)."""

    def __init__(self, rpc, rest, timeout=10):
        self.rpc, self.rest = rpc.rstrip("/"), rest.rstrip("/")
        self.timeout = timeout
        self.blocks = {}

    def _get(self, url):
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as r:
                return json.load(r)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise NodeError(f"{url}: {e}") from e

    def call(self, path):
        d = self._get(self.rpc + path)
        if d.get("error"):
            raise NodeError(f"{path}: {d['error']}")
        return d["result"]

    def height(self):
        return int(self.call("/status")["sync_info"]["latest_block_height"])

    def mempool(self):
        r = self.call("/unconfirmed_txs?limit=100")
        return [base64.b64decode(t) for t in r.get("txs") or []]

    def block(self, height):
        """Транзакции блока по порядку и коды их исполнения. Блок не
        меняется, поэтому последние держим в памяти."""
        if height in self.blocks:
            return self.blocks[height]
        b = self.call(f"/block?height={height}")["block"]
        r = self.call(f"/block_results?height={height}")
        txs = [base64.b64decode(t) for t in b["data"].get("txs") or []]
        codes = [int(x.get("code") or 0) for x in r.get("txs_results") or []]
        if len(codes) != len(txs):
            raise NodeError(f"блок {height}: исходы ещё не готовы")
        self.blocks[height] = txs, codes
        for h in [h for h in self.blocks if h < height - 20]:
            del self.blocks[h]
        return txs, codes

    def smart(self, contract, query):
        q = base64.b64encode(json.dumps(query).encode()).decode()
        return self._get(f"{self.rest}/cosmwasm/wasm/v1/contract/{contract}"
                         f"/smart/{urllib.parse.quote(q)}")["data"]

    def contracts(self, code):
        out, key = [], None
        while True:
            path = (f"{self.rest}/cosmwasm/wasm/v1/code/{int(code)}/contracts"
                    "?pagination.limit=200")
            if key:
                path += "&pagination.key=" + urllib.parse.quote(key)
            d = self._get(path)
            out += d.get("contracts", [])
            key = (d.get("pagination") or {}).get("next_key")
            if not key:
                return out


# --- слушатель --------------------------------------------------------------

class Watcher:
    def __init__(self, cfg, node=None, clock=time.time):
        self.cfg = cfg
        self.node = node or Node(cfg["rpc"], cfg["rest"])
        self.clock = clock
        self.pools, self.fees, self.names = [], {}, {}
        self.every = set()         # все пулы спота, и вне кругов тоже
        self.pools_at = None
        self.snap, self.height = {}, 0
        self.seen = {}             # хэш → когда увидели
        self.known = {}            # хэш → разобранные вызовы
        self.raws = {}             # хэш → байты, только текущий мемпул
        self.last = ()             # мемпул прошлого шага: (высота, хэши)
        self.waiting = {}          # хэш обмена → расчёт, ждущий исхода
        self.done = {}             # хэш обмена → когда о нём записали

    def journal(self, kind, **data):
        rec = {"t": round(self.clock(), 3), "kind": kind, **data}
        log.info("%s %s", kind, json.dumps(data, ensure_ascii=False))
        if self.cfg.get("journal"):
            with open(self.cfg["journal"], "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _all(self, fn, items):
        items = list(items)
        with ThreadPoolExecutor(8) as ex:
            return dict(zip(items, ex.map(fn, items)))

    def _reserves(self, pool):
        i = self.node.smart(pool, {"info": {}})
        d = lambda x: x.get("native") or x.get("cw20")
        return [d(i["token1_denom"]), i["token1_reserve"],
                d(i["token2_denom"]), i["token2_reserve"]]

    def _fee(self, pool):
        return fee_parts(self.node.smart(pool, {"fee": {}}))

    def refresh_pools(self):
        """Пулы, через которые проходит хоть один круг. Остальные не нужны,
        и на каждом блоке их не читаем."""
        now = self.clock()
        if self.pools_at is not None and \
                now - self.pools_at < float(self.cfg["pool_refresh"]):
            return
        every = [a for c in self.cfg["pool_codes"] for a in self.node.contracts(c)]
        snap = self._all(self._reserves, every)
        depth = routes.liquidity(snap)
        floor = float(self.cfg["min_liquidity_axm"]) * 1e6
        snap = {p: v for p, v in snap.items() if depth[p] >= floor}
        used = {h.pool for r in routes.cycles(routes.edges(snap, {}),
                                              max_hops=int(self.cfg["max_hops"]))
                for h in r}
        fees = self._all(self._fee, used)
        for t in {t for p in used for t in (snap[p][0], snap[p][2])}:
            if t.startswith("axm1") and t not in self.names:
                try:
                    self.names[t] = self.node.smart(t, {"token_info": {}})["symbol"]
                except (NodeError, KeyError):
                    pass
        self.every = set(every)
        self.pools, self.fees, self.pools_at = sorted(used), fees, now
        self.height = 0            # перечитать резервы
        self.journal("pools", total=len(every), in_rounds=len(used))

    def refresh_reserves(self):
        """Резервы на начало нового блока. Если за время чтения вышел ещё
        блок, срез смешанный, и читаем снова."""
        h = self.node.height()
        if h == self.height:
            return
        for _ in range(3):
            snap = self._all(self._reserves, self.pools)
            after = self.node.height()
            if after == h:
                self.snap, self.height = snap, h
                return
            h = after
        raise NodeError("резервы не успевают за блоками")

    def step(self):
        self.refresh_pools()
        raws = self.node.mempool()
        now = self.clock()
        self.refresh_reserves()
        hashes = []
        for raw in raws:
            h = tx_hash(raw)
            hashes.append(h)
            self.seen.setdefault(h, now)
            if h not in self.known:
                self.known[h] = tx_calls(raw)
        self.raws = dict(zip(hashes, raws))
        state = (self.height, tuple(hashes))
        if state != self.last:
            self.last = state
            self.consider(hashes)
        self.outcomes()
        self.forget(set(hashes))

    def fill(self, hashes):
        """Дочитать пулы, которых нет в срезе, но которые трогает мемпул."""
        # Обмен может начаться в пуле вне кругов и закончиться в нашем
        # (pass_through_swap): такой пул дочитываем, до следующего блока.
        need = {c for h in hashes for _, c, _ in self.known[h]
                if c in self.every and c not in self.snap}
        if need:
            self.fees.update(self._all(self._fee, need - self.fees.keys()))
            self.snap = {**self.snap, **self._all(self._reserves, need)}

    def landed(self, w, hashes, codes, k):
        """Что ещё записать об исходе: обмен стоит в блоке на месте k."""
        return {}

    def consider(self, hashes):
        self.fill(hashes)
        inside = set(self.pools)
        snap, touched, trigger = self.snap, set(), None
        for h in hashes:
            snap, t = apply_calls(snap, self.fees, self.known[h])
            if t & inside:
                touched |= t & inside
                trigger = h
        if trigger is None or trigger in self.done:
            return
        o = find({p: snap[p] for p in self.pools}, self.fees, touched, self.cfg)
        if o is None:
            return
        now = self.clock()
        self.done[trigger] = now
        info = {"trigger": trigger, "height": self.height,
                "route": o.name(self.names), "amount": o.amount,
                "gross": o.gross, "net": o.net,
                "latency_ms": round((now - self.seen[trigger]) * 1000),
                "pending": len(hashes)}
        self.waiting[trigger] = {"at": now, "from": self.height + 1,
                                 "pools": {x.pool for x in o.route},
                                 "net": o.net}
        self.journal("would_send", **info)

    def outcomes(self):
        """Что стало с обменом: место в блоке и кто следующим тронул пулы
        нашего круга."""
        for trig, w in list(self.waiting.items()):
            while w["from"] <= self.height:
                txs, codes = self.node.block(w["from"])
                hs = [tx_hash(t) for t in txs]
                if trig not in hs:
                    w["from"] += 1
                    continue
                k = hs.index(trig)
                rival = None
                for j in range(k + 1, len(txs)):
                    calls = tx_calls(txs[j])
                    if codes[j] == 0 and self.touches(calls, w["pools"]):
                        first = self.seen.get(hs[j])
                        rival = {"tx": hs[j], "after": j - k,
                                 "sender": calls[0][0],
                                 "seen_before_us": first is not None and
                                 first <= w["at"]}
                        break
                self.journal("outcome", trigger=trig, height=w["from"],
                             position=k, trigger_ok=codes[k] == 0,
                             same_block_rival=rival, net=w["net"],
                             **self.landed(w, hs, codes, k))
                del self.waiting[trig]
                break
            else:
                if self.clock() - w["at"] > float(self.cfg["outcome_wait"]):
                    self.journal("outcome", trigger=trig, height=None,
                                 net=w["net"])
                    del self.waiting[trig]

    @staticmethod
    def touches(calls, pools):
        return any(c in pools or
                   (isinstance(m.get("pass_through_swap"), dict) and
                    m["pass_through_swap"].get("output_amm_address") in pools)
                   for _, c, m in calls)

    def forget(self, live):
        """Убрать из памяти транзакции, которых давно нет в мемпуле."""
        old = self.clock() - 600
        for h in [h for h, t in self.seen.items() if t < old and h not in live]:
            self.seen.pop(h)
            self.known.pop(h, None)
            self.done.pop(h, None)

    def run(self, once=False):
        while True:
            try:
                self.step()
            except NodeError as e:
                self.journal("error", text=str(e)[:300])
                time.sleep(2)
            if once:
                return
            time.sleep(float(self.cfg["poll"]))


def load_config(path):
    cfg = dict(DEFAULTS)
    with open(path, encoding="utf-8") as f:
        cfg.update(json.load(f))
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser(description="Круги по мемпулу, без сделок")
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    Watcher(load_config(a.config)).run(a.once)


if __name__ == "__main__":
    main()
