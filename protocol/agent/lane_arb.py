#!/usr/bin/env python3
"""Круги сразу за чужим обменом через узел своего валидатора.

Мемпул, резервы и расчёт — из `mempool_arb.py`. Отличие в том, куда встаёт
круг. Там он встал бы за всем, что уже ждёт в мемпуле. Узел валидатора с
дополнением `[backrun]` ставит нашу транзакцию сразу после названной чужой,
поэтому круг считается отдельно за каждым ожидающим обменом, а те, кто
стоит в мемпуле дальше (в том числе соперник), расчёту не мешают.

Куда уходит подписанный круг, задаёт `send_to`:

  * `lane` — только узлу валидатора (`POST /backrun`). Если ближайшие блоки
    собирает другой валидатор, круг пропадает без комиссии;
  * `mempool` — в общий мемпул, в блок любого валидатора. Место в блоке —
    в порядке прихода, поэтому круг считается за всем, что уже ждёт. Если
    соперник встанет раньше, круг откатится, а комиссия спишется;
  * оба сразу — одна и та же транзакция. Узел валидатора переставит её
    вплотную к обмену, два раза она пройти не может.

По умолчанию `dry_run: true`: ключ не читается, сделок нет.

    python3 lane_arb.py --config lane.json --check
    python3 lane_arb.py --config lane.json

Только стандартная библиотека Python 3.10+.
"""
import argparse
import base64
import json
import logging
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "daemon"))

import mempool_arb as mem  # noqa: E402
import tx  # noqa: E402  (protocol/daemon)
import wallet as wl  # noqa: E402  (protocol/daemon)

log = logging.getLogger("lane")

DEFAULTS = {
    **mem.DEFAULTS,
    "dry_run": True,
    "account": "",                 # адрес сейфа
    "key_file": "",                # рабочий ключ сейфа, hex
    "chain_id": "axiome-3",
    "gas_prices": "1.5uaxm",
    "start": "uaxm",
    "send_to": ["lane"],           # "lane", "mempool" или оба
    "lane_url": "http://127.0.0.1:26680",
    "lane_token_file": "",
    # Несколько узлов: [{"name", "url", "token_file"}, …] вместо двух строк выше.
    "lanes": [],
    # Порог прибыли для узлов валидаторов, uaxm. Круг, не попавший в их блок,
    # ничего не стоит, поэтому порог может быть ниже. Пусто — min_profit.
    "lane_min_profit": "",
    # Пауза перед отправкой в общий мемпул, с. Без неё наш круг порой доходит
    # до сборщика блока раньше самого обмена и откатывается (29.12, 2 из 4).
    "mempool_delay": 0,
    # После паузы пересчитать круг за всем, что пришло следом. Не окупается —
    # true: не отправлять, false: отправить и записать late_pays в журнал.
    "mempool_recheck": False,
    # За чьими сделками не вставать. Соперник шлёт по 20 копий одного круга,
    # проходит одна: круг за остальными откатится (29.12, 2 из 4).
    "skip_senders": ["axm1ngm4eajdmvadywz6sewqvccr62m6p47whrv0xx"],
    "lane_blocks": 2,              # на сколько блоков вперёд годен круг
    # Предел газа круга. Замер 23–24.12: 3 шага съедают 1,4–1,81 млн.
    "gas_limit_base": 300000,
    "gas_limit_per_hop": 650000,
    "min_wallet": "6000000",       # столько uaxm оставить другим ботам кошелька
    "max_sent_day": 200,           # кругов, отданных узлу, за сутки UTC
    "max_failed_day": 5,           # неудачных в блоке за сутки UTC
    "settle_wait": 900,            # с искать отданный круг в блоках
    # Тот же круг (те же пулы и стороны) не отдавать снова, пока прошлый
    # ждёт исхода, но не дольше route_gap с; сорвался в блоке — не отдавать
    # route_cooldown с. 29.12 три одинаковых круга за 17 с сожгли 10 AXM.
    "route_gap": 60,
    "route_cooldown": 900,
    "state": "lane-state.json",
    "journal": "lane-journal.jsonl",
}


class LaneError(Exception):
    pass


class Lane:
    """Дополнение `[backrun]` узла валидатора."""

    def __init__(self, url, token, timeout=3):
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout

    def _call(self, path, body=None):
        req = urllib.request.Request(
            self.url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + self.token,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            text = e.read(300).decode(errors="replace")
            raise LaneError(f"узел отказал: {e.code} {text}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise LaneError(f"узел не ответил: {e}") from e

    def status(self):
        return self._call("/status")

    def put(self, target, raw, until):
        return self._call("/backrun", {
            "target": target, "tx": base64.b64encode(raw).decode(),
            "until_height": until})["tx"]


class Lanes:
    """Несколько узлов сразу. Круг один и тот же, номер у него один, поэтому
    в блок он попадёт не больше одного раза: у того узла, чей ход раньше."""

    def __init__(self, lanes):
        self.lanes = lanes                 # имя -> Lane
        self.failed = []                   # отказы последней отправки
        self.pool = ThreadPoolExecutor(len(lanes))

    def _all(self, call):
        jobs = {n: self.pool.submit(call, x) for n, x in self.lanes.items()}
        good, bad = {}, []
        for n, job in jobs.items():
            try:
                good[n] = job.result()
            except LaneError as e:
                bad.append(f"{n}: {e}")
        return good, bad

    def status(self):
        good, bad = self._all(lambda x: x.status())
        if bad:
            raise LaneError("; ".join(bad))
        return good

    def put(self, target, raw, until):
        good, self.failed = self._all(lambda x: x.put(target, raw, until))
        if not good:
            raise LaneError("; ".join(self.failed))
        return next(iter(good.values()))


class LaneBot(mem.Watcher):
    def __init__(self, cfg, node=None, lane=None, wallet=None, **kw):
        super().__init__(cfg, node, **kw)
        self.lane, self.wallet = lane, wallet
        self.price = Decimal(cfg["gas_prices"].removesuffix(cfg["start"]))
        self.safe_at, self.room = 0, 0     # высота чтения сейфа и лот
        self.coins = 0                     # на кошельке, для комиссий
        self.acc = None                    # (номер счёта, порядковый номер)
        self.day = self._load()

    # --- счёт за сутки ---

    def _today(self):
        d = int(self.clock()) // 86400
        if self.day["day"] != d:
            self.day = {"day": d, "sent": 0, "failed": 0,
                        "open": self.day["open"],
                        "routes": self.day.get("routes", {}),
                        "cool": self.day.get("cool", {})}
        return self.day

    def _load(self):
        try:
            with open(self.cfg["state"], encoding="utf-8") as f:
                d = json.load(f)
            return {**{k: int(d[k]) for k in ("day", "sent", "failed")},
                    "open": dict(d["open"]),
                    "routes": dict(d.get("routes") or {}),
                    "cool": dict(d.get("cool") or {})}
        except FileNotFoundError:
            # open: отданные круги без известного исхода → [с какого блока
            # искать, когда отдан]
            return {"day": 0, "sent": 0, "failed": 0, "open": {},
                    "routes": {}, "cool": {}}

    def _count(self, key):
        self._today()[key] += 1
        self._save()

    def _save(self):
        tmp = self.cfg["state"] + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.day, f)
        os.replace(tmp, self.cfg["state"])

    def step(self):
        super().step()
        self.settle()

    def settle(self):
        """Исход каждого отданного круга, в каком бы блоке и на каком месте
        он ни оказался. Откат — это списанная комиссия, то есть неудача."""
        changed = False
        for h, (since, at, *until) in list(self.day["open"].items()):
            while since <= self.height:
                txs, codes = self.node.block(since)
                hs = [mem.tx_hash(t) for t in txs]
                if h in hs:
                    ok = codes[hs.index(h)] == 0
                    del self.day["open"][h]
                    route = self.day.setdefault("routes", {}).pop(h, None)
                    if not ok and route:
                        self.day.setdefault("cool", {})[route] = \
                            self.clock() + float(self.cfg["route_cooldown"])
                    if not ok:
                        self._count("failed")
                    self.journal("settled", txhash=h, height=since, ok=ok)
                    changed = True
                    break
                since += 1
                self.day["open"][h] = [since, at, *until]
                changed = True
            else:
                # Узел валидатора забывает круг после последнего годного блока.
                if until and since > until[0] or \
                        self.clock() - at > float(self.cfg["settle_wait"]):
                    del self.day["open"][h]
                    self.day.setdefault("routes", {}).pop(h, None)
                    self.journal("settled", txhash=h, height=None, ok=None)
                    changed = True
        if changed:
            self._save()

    # --- пределы и газ ---

    def gas_limit(self, hops):
        return int(self.cfg["gas_limit_base"]) + \
            int(self.cfg["gas_limit_per_hop"]) * hops

    def refresh_safe(self):
        """Наибольший лот по пределам и балансу сейфа и номер счёта, раз в
        блок. Нет предела в сейфе — нет и кругов."""
        if self.safe_at == self.height:
            return
        start = self.cfg["start"]
        pol = self.node.smart(self.cfg["account"], {"trade_policy": {}})
        lim = dict(pol.get("limits") or []).get("native:" + start)
        room = 0
        if lim and set(self.cfg["pool_codes"]) <= set(pol.get("route_codes") or []):
            today = int(self.clock()) // 86400
            spent = int(lim["spent"]) if int(lim["day"]) == today else 0
            room = min(int(self.cfg["max_trade"]), int(lim["per_trade"]),
                       int(lim["daily"]) - spent,
                       self.node.balance(self.cfg["account"], start))
        if self.wallet:
            try:
                self.acc = self.wallet.account()
                self.coins = self.node.balance(self.wallet.address(), start)
            except tx.TxFailed as e:       # узел перезапускается: не падаем
                raise mem.NodeError(str(e)) from e
        self.room, self.safe_at = max(0, room), self.height

    # --- круг за каждым обменом ---

    def consider(self, hashes):
        self.fill(hashes)
        inside = set(self.pools)
        after, snap = [], self.snap        # [(обмен, срез после него, пулы)]
        for h in hashes:
            snap, t = mem.apply_calls(snap, self.fees, self.known[h])
            if t & inside:
                after.append((h, snap, t & inside))
        after = [a for a in after if a[0] not in self.done]
        if not after:
            return
        self.refresh_safe()
        if self.room <= 0:
            return
        own = self.wallet.address() if self.wallet else None
        cfg = {**self.cfg, "max_trade": self.room,
               "gas_base": int(self.cfg["gas_limit_base"] * self.price),
               "gas_per_hop": int(self.cfg["gas_limit_per_hop"] * self.price)}
        if "lane" in self.cfg["send_to"] and self.cfg["lane_min_profit"]:
            cfg["min_profit"] = min(int(self.cfg["lane_min_profit"]),
                                    int(self.cfg["min_profit"]))
        # Для общего мемпула круг выгоден, только если он выгоден и за всем,
        # что уже ждёт: перед соперником он там не встанет.
        end = {p: snap[p] for p in self.pools}
        best = None
        for h, s, touched in after:
            if any(c[0] == own or c[0] in self.cfg["skip_senders"]
                   for c in self.known[h]):
                continue                   # за своей сделкой и за соперником
            o = mem.find({p: s[p] for p in self.pools}, self.fees, touched, cfg)
            if o and (best is None or o.net > best[1].net):
                best = (h, o)
        for h, _, _ in after:
            self.done[h] = self.clock()
        if best is None:
            return
        busy = own and any(c[0] == own for h in hashes for c in self.known[h])
        self.offer(*best, busy, best[1].net >= int(self.cfg["min_profit"])
                   and self.still_pays(best[1], end))

    def still_pays(self, o, snap):
        """Тот же круг и лот на резервах после всего мемпула."""
        route = mem.routes.requote(o.route, snap, mem.share(self.fees))
        return route is not None and \
            mem.routes.at_size(route, o.amount, o.gas).net >= int(self.cfg["min_profit"])

    def late_pays(self, trigger, o):
        """Окупится ли круг за всем, что стоит в мемпуле сейчас. None — уже
        не узнать: обмен ушёл в блок или узел не ответил."""
        try:
            raws = self.node.mempool()
        except mem.NodeError:
            return None
        hashes = [mem.tx_hash(x) for x in raws]
        if trigger not in hashes:
            return None
        snap = self.snap
        for h, raw in zip(hashes, raws):
            self.seen.setdefault(h, self.clock())
            if h not in self.known:
                self.known[h] = mem.tx_calls(raw)
            snap, _ = mem.apply_calls(snap, self.fees, self.known[h])
        return self.still_pays(o, {p: snap[p] for p in self.pools})

    def offer(self, trigger, o, busy, pays_last):
        info = {"trigger": trigger, "height": self.height,
                "route": o.name(self.names), "amount": o.amount,
                "gross": o.gross, "fee": o.gas, "net": o.net}
        w = {"at": self.clock(), "from": self.height + 1, "net": o.net,
             "pools": {x.pool for x in o.route}, "own": None}
        day = self._today()
        key, now = o.key(), self.clock()
        day["cool"] = {k: t for k, t in day.setdefault("cool", {}).items()
                       if t > now}
        routes = day.setdefault("routes", {})
        # Круги, отданные только узлам, не мешают: в мемпуле их нет, номер у
        # них общий, и в блок попадёт не больше одного.
        common = {h: x for h, x in day["open"].items() if len(x) == 2}
        pending = len(common) + (len(common) < len(day["open"]))
        again = any(r == key and h in common and
                    now - common[h][1] < float(self.cfg["route_gap"])
                    for h, r in routes.items())
        ways = [x for x in self.cfg["send_to"] if x == "lane" or pays_last]
        why = "в общем мемпуле уже стоит соперник" if not ways else \
            "ждёт другая сделка кошелька" if busy else \
            "мало AXM на кошельке для комиссий" if self.wallet and \
            self.coins < o.gas + int(self.cfg["min_wallet"]) else \
            "предел кругов на сутки" if day["sent"] >= int(self.cfg["max_sent_day"]) else \
            "предел неудач на сутки" if day["failed"] + \
            pending >= int(self.cfg["max_failed_day"]) else \
            "этот круг недавно сорвался" if key in day["cool"] else \
            "этот же круг уже отдан, ждём исхода" if again else \
            self.node.refusal(self.raws[trigger])
        if why:
            self.journal("skip", why=why, **info)
            return
        if self.cfg["dry_run"]:
            self.journal("lane_dry", ways=ways, latency_ms=self.since(trigger), **info)
        else:
            raw = self.sign(o)
            until = self.height + int(self.cfg["lane_blocks"])
            # Записать до отправки: упавший бот не должен забыть о круге.
            day["open"][mem.tx_hash(raw)] = [self.height + 1, self.clock()] + \
                ([] if "mempool" in ways else [until])
            routes[mem.tx_hash(raw)] = key
            self._save()
            sent, errors = [], []
            # Сначала общая сеть: там место решает время прихода. С паузой
            # наоборот: узлы получают круг, пока мы ждём.
            delay = float(self.cfg["mempool_delay"])
            for way in sorted(ways, key=lambda x: (x == "lane") != (delay > 0)):
                if way == "mempool" and delay > 0:
                    time.sleep(delay)
                    info["late_pays"] = self.late_pays(trigger, o)
                    if info["late_pays"] is False and self.cfg["mempool_recheck"]:
                        errors.append("mempool: за паузу круг перехватили")
                        self.day["open"][mem.tx_hash(raw)][2:] = [until]
                        self._save()
                        continue
                try:
                    if way == "lane":
                        self.lane.put(trigger, raw, until)
                        errors += [x[:300] for x in
                                   getattr(self.lane, "failed", [])]
                    else:
                        self.wallet._broadcast(raw)
                    sent.append(way)
                except (LaneError, tx.TxFailed) as e:
                    errors.append(f"{way}: {e}"[:300])
            if errors:
                self.journal("send_failed", errors=errors, **info)
            if not sent:
                # Ответ мог потеряться уже после приёма: круг остаётся в open.
                return
            w["own"] = mem.tx_hash(raw)
            self._count("sent")
            self.journal("sent", txhash=w["own"], ways=sent,
                         latency_ms=self.since(trigger), **info)
        self.waiting[trigger] = w

    def since(self, trigger):
        return round((self.clock() - self.seen[trigger]) * 1000)

    def sign(self, o):
        """Подписанный круг. `min_return` на единицу больше входа: за чужим
        обменом круг стоит вплотную, а откат стоит той же комиссии."""
        number, sequence = self.acc
        msg = o.message(10000)
        return self.wallet._build({"trade": msg}, None, self.cfg["account"],
                                  sequence, self.gas_limit(len(o.route)), number)

    def landed(self, w, hashes, codes, k):
        if not w["own"]:
            return {}
        if w["own"] not in hashes:
            return {"own": None}
        j = hashes.index(w["own"])
        if j < k:                          # встал за другим обменом
            return {"own": None}
        return {"own": {"tx": w["own"], "after": j - k, "ok": codes[j] == 0}}


def with_sequence(raw, sequence):
    """Та же транзакция с другим порядковым номером, только для симуляции
    (подпись там не проверяется). None — если подписантов не один."""
    top = list(mem.fields(raw))
    info = list(mem.fields(next(v for n, v in top if n == 2)))
    if sum(n == 1 for n, _ in info) != 1:
        return None
    pack = lambda fs: b"".join(wl._uint(n, v) if isinstance(v, int) else
                               wl._msg(n, v) for n, v in fs)
    signer = [f for f in mem.fields(dict(info)[1]) if f[0] != 3]
    signer = pack(signer + [(3, sequence)])
    info = pack([(n, signer if n == 1 else v) for n, v in info])
    return pack([(n, info if n == 2 else v) for n, v in top])


def gas_wanted(raw):
    fee = dict(mem.fields(dict(mem.fields(raw))[2]))[2]
    return dict(mem.fields(fee)).get(2, 0)


class Node(mem.Node):
    def refusal(self, raw):
        """Почему чужая сделка не пройдёт, или пустая строка. Если она
        сорвётся (не хватило монет или газа), круг за ней тоже откатится,
        а комиссия спишется."""
        try:
            used = self.simulate(raw)
            limit = gas_wanted(raw)
        except mem.NodeError:
            raise
        except (ValueError, KeyError, StopIteration, TypeError) as e:
            return f"чужая сделка не пройдёт: {e}"[:300]
        if used > limit:
            return f"чужой сделке не хватит газа: {used} из {limit}"
        return ""

    def simulate(self, raw, retry=True):
        """Съеденный газ; отказ — ValueError с текстом цепочки."""
        req = urllib.request.Request(
            self.rest + "/cosmos/tx/v1beta1/simulate",
            data=json.dumps({"tx_bytes": base64.b64encode(raw).decode()}).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return int(json.load(r)["gas_info"]["gas_used"])
        except urllib.error.HTTPError as e:
            text = e.read(2000).decode(errors="replace")
        except (urllib.error.URLError, OSError) as e:
            raise mem.NodeError(f"симуляция: {e}") from e
        # Узел уже принял эту сделку в мемпул и ждёт следующий номер.
        m = re.search(r"sequence mismatch, expected (\d+)", text)
        again = with_sequence(raw, int(m.group(1))) if m and retry else None
        if again is None:
            raise ValueError(text[:250])
        return self.simulate(again, retry=False)

    def balance(self, address, denom):
        d = self._get(f"{self.rest}/cosmos/bank/v1beta1/balances/{address}"
                      f"/by_denom?denom={denom}")
        return int(d["balance"]["amount"])


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = {**DEFAULTS, **json.load(f)}
    ways = cfg["send_to"]
    if not ways or set(ways) - {"lane", "mempool"}:
        raise SystemExit(f"send_to: \"lane\", \"mempool\" или оба, а не {ways}")
    lanes = cfg["lanes"]
    if any(not x.get(k) for x in lanes for k in ("name", "url", "token_file")):
        raise SystemExit("lanes: у каждого узла нужны name, url и token_file")
    if any(len({x[k] for x in lanes}) < len(lanes) for k in ("name", "url")):
        raise SystemExit("lanes: имена и адреса узлов не должны повторяться")
    if lanes and cfg["lane_token_file"]:
        raise SystemExit("задайте или lanes, или lane_token_file")
    need = ["account"]
    if not cfg["dry_run"]:
        need += ["key_file"] + \
            ["lane_token_file"] * ("lane" in ways and not lanes)
    missing = [k for k in need if not cfg[k]]
    if missing:
        raise SystemExit("в настройках нет " + ", ".join(missing))
    return cfg


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def build(cfg):
    """Бот по настройкам. Без сделок ключ не читается."""
    lane = wallet = None
    if cfg["lane_token_file"]:
        lane = Lane(cfg["lane_url"], _read(cfg["lane_token_file"]))
    elif cfg["lanes"]:
        lane = Lanes({x["name"]: Lane(x["url"], _read(x["token_file"]))
                      for x in cfg["lanes"]})
    if not cfg["dry_run"]:
        wallet = wl.Wallet(cfg["account"], bytes.fromhex(_read(cfg["key_file"])),
                           rest=cfg["rest"], chain_id=cfg["chain_id"],
                           gas_prices=cfg["gas_prices"])
        wallet._check_chain()
    return LaneBot(cfg, Node(cfg["rpc"], cfg["rest"]), lane, wallet)


def check(bot):
    bot.height = bot.node.height()
    bot.refresh_safe()
    fee = lambda n: math.ceil(bot.gas_limit(n) * bot.price) / 1e6
    print(f"высота нашего узла {bot.height}")
    print(f"наибольший лот сейчас {bot.room / 1e6:g} AXM")
    print(f"комиссия круга: 3 шага {fee(3):g} AXM, 4 шага {fee(4):g} AXM")
    if bot.wallet:
        print(f"на кошельке для комиссий {bot.coins / 1e6:g} AXM")
    print("узел валидатора:", bot.lane.status() if bot.lane else "токен не задан")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Круги через узел валидатора")
    ap.add_argument("--config", required=True)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    cfg = load_config(a.config)
    bot = build(cfg)
    if a.check:
        return check(bot)
    log.info("сейф %s, %s", cfg["account"],
             "БЕЗ СДЕЛОК (dry_run)" if cfg["dry_run"] else "СДЕЛКИ ВКЛЮЧЕНЫ")
    bot.run(a.once)


if __name__ == "__main__":
    main()
