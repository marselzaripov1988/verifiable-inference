"""Деньги общего сервиса: баланс агента, аренда видеокарт, возврат остатка.

Баланс агента — это монеты на кошельке его рабочего ключа, а не запись в
нашей базе. Пополнение — обычный перевод AXM на этот адрес, остаток виден
всем в цепочке, деньги разных агентов не смешиваются. С него же прокси и
трейдер платят за вопросы модели и комиссии.

Аренду делят поровну агенты, ради сигнала которых включили карты. Перед
включением каждому считается предельная доля; больше неё с него не
возьмут, даже если аренда вышла дороже. Карты не включатся, пока долю не
покрывают и предел, который владелец ПОДПИСАЛ, и остаток на кошельке.

Предел подписан так: на каждый предел сервис выдаёт `set_runtime` со своим
`expires_at` и запоминает пару. Какой срок стоит в сейфе, тот предел и
действует. Поменять его, не имея кошелька владельца, нельзя.

Каждый перевод сначала записывается вместе с хешем подписанной сделки и
только потом отправляется, поэтому сбой не приводит к двойной оплате.
"""

import json
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "daemon"))
import chain   # noqa: E402
import tx      # noqa: E402
import wallet  # noqa: E402

DENOM = "uaxm"
UNIT = 1_000_000

#: Ждать, пока сделка найдётся по хешу, прежде чем считать её пропавшей:
#: LCD показывает новый номер счёта раньше, чем саму сделку.
LOST_AFTER = 300
REBROADCAST = 60


def group(caps, rent):
    """Кто вместе оплатит аренду `rent` поровну: (участники, доля).

    `caps` — {агент: сколько он готов и может отдать}. Берётся самая
    большая группа, где доля по силам каждому: чем больше участников, тем
    дешевле всем. Нет такой — ([], 0)."""
    order = sorted((s for s in caps if caps[s] > 0),
                   key=lambda s: (-caps[s], s))
    for n in range(len(order), 0, -1):
        share = math.ceil(rent / n)
        if caps[order[n - 1]] >= share:
            return sorted(order[:n]), share
    return [], 0


class Billing:
    def __init__(self, cfg, store, query, now, key_of, balance=None,
                 wallet_of=None):
        self.cfg, self.store, self.query, self.now = cfg, store, query, now
        self.balance = balance or (lambda a: chain.balance(cfg.rest, a,
                                                           DENOM))
        self.wallet_of = wallet_of or (lambda row: wallet.Wallet(
            cfg.registry, key_of(row), rest=cfg.rest, chain_id=cfg.chain_id,
            gas_prices=cfg.gas_prices))
        self.rate = None                 # uaxm за доллар
        self.plan = {"agents": [], "share": 0}
        q = store.q
        q("""CREATE TABLE IF NOT EXISTS offers(
            vault TEXT, epoch INTEGER, expires_at INTEGER,
            max_rent INTEGER NOT NULL, PRIMARY KEY(vault,epoch,expires_at))""")
        q("""CREATE TABLE IF NOT EXISTS launches(
            up_at INTEGER PRIMARY KEY, ready_at INTEGER, down_at INTEGER,
            usd REAL, rent INTEGER NOT NULL)""")
        q("""CREATE TABLE IF NOT EXISTS shares(
            up_at INTEGER, slot INTEGER, quote INTEGER NOT NULL,
            due INTEGER NOT NULL, agents INTEGER NOT NULL,
            PRIMARY KEY(up_at,slot))""")
        q("""CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, slot INTEGER NOT NULL,
            kind TEXT NOT NULL, up_at INTEGER, recipient TEXT NOT NULL,
            token TEXT, amount INTEGER NOT NULL, created REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'new', paid INTEGER NOT NULL DEFAULT 0,
            txhash TEXT, raw BLOB, seq INTEGER, sent_at REAL,
            tries INTEGER NOT NULL DEFAULT 0,
            next_at REAL NOT NULL DEFAULT 0)""")

    # --- предел, подписанный владельцем -----------------------------------

    def offer(self, vault, epoch, max_rent):
        """Срок для `set_runtime`, который означает этот предел."""
        now = int(self.now())
        self.store.q("DELETE FROM offers WHERE expires_at<?", now)
        until = now + self.cfg.days * 86400
        with self.store.lock:
            while True:
                r = self.store.q(
                    "SELECT max_rent FROM offers WHERE vault=? AND epoch=? "
                    "AND expires_at=?", vault, epoch, until)
                if not r:
                    self.store.q("INSERT INTO offers VALUES(?,?,?,?)", vault,
                                 epoch, until, max_rent)
                if not r or r[0]["max_rent"] == max_rent:
                    return until
                until += 1

    def signed_limit(self, vault, epoch, expires_at):
        r = self.store.q("SELECT max_rent FROM offers WHERE vault=? AND "
                         "epoch=? AND expires_at=?", vault, epoch, expires_at)
        return r[0]["max_rent"] if r else 0

    # --- остатки ----------------------------------------------------------

    def refresh(self, row):
        """Остатки кошелька в базу. Сбой чтения оставляет прежние."""
        try:
            axm = int(self.balance(row["address"]))
            bartr = int(self.query(self.cfg.bartr, {
                "balance": {"address": row["address"]}})["balance"])
        except Exception as e:  # noqa: BLE001 — остаток подождёт
            print(f"агент {row['slot']}: остаток не прочитан: {e}",
                  file=sys.stderr)
            return None
        self.store.q("UPDATE keys SET axm=?, bartr=?, balance_at=? "
                     "WHERE slot=?", axm, bartr, int(self.now()), row["slot"])
        return axm, bartr

    def update_rate(self):
        """uaxm за доллар по пулу AXM/AUSD. Не прочитан — None: без курса
        долю не назвать, и карты не включаются."""
        try:
            probe = 1000 * UNIT
            out = int(self.query(self.cfg.usd_pool, {
                "token1_for_token2_price": {"token1_amount": str(probe)}})
                ["token2_amount"])
            self.rate = probe * UNIT // out if out > 0 else None
        except Exception as e:  # noqa: BLE001
            print(f"курс AXM не прочитан: {e}", file=sys.stderr)
            self.rate = None

    def rent(self):
        """Аренда одного запуска в uaxm, с запасом. None — нет курса."""
        return math.ceil(self.cfg.rent_usd * self.rate) if self.rate else None

    def cap(self, row):
        """Сколько агент готов и может отдать за запуск."""
        if row["balance_at"] < self.now() - 900 or self.pending(row["slot"]):
            return 0
        return max(0, min(row["max_rent"], row["axm"] - self.cfg.reserve))

    def choose(self, rows):
        """Кого из ждущих агентов обслужит следующий запуск."""
        rent = self.rent()
        who, share = (group({r["slot"]: self.cap(r) for r in rows}, rent)
                      if rent else ([], 0))
        self.plan = {"agents": who, "share": share}
        return who, share

    # --- запуски из журнала будильника ------------------------------------

    def alarm(self):
        """Состояние будильника (budilnik.json). None — не прочитано."""
        try:
            with open(self.cfg.alarm) as f:
                st = json.load(f)
            return st if isinstance(st, dict) else None
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            print(f"состояние будильника не прочитано: {e}", file=sys.stderr)
            return None

    def settle(self, st):
        """Законченные запуски → доли к списанию. Один запуск учитывается
        один раз: ключ — время его начала."""
        for rec in (st or {}).get("launches") or []:
            try:
                self._settle(rec)
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                print(f"кривая запись о запуске {rec}: "
                      f"{type(e).__name__}: {e}", file=sys.stderr)

    def _settle(self, rec):
        order = rec.get("agents")
        if not isinstance(order, dict) or not order.get("slots"):
            return                   # включали не ради агентов сервиса
        up, slots, quote = (int(rec["up_at"]), order["slots"],
                            int(order["share"]))
        if self.store.q("SELECT 1 FROM launches WHERE up_at=?", up):
            return
        due = 0
        if rec.get("ready_at"):
            due = quote
            if rec.get("usd") is not None:
                real = math.ceil(rec["usd"] * int(order["rate"])
                                 / len(slots))
                due = min(quote, real)
        with self.store.batch() as db:
            db.execute("INSERT INTO launches VALUES(?,?,?,?,?)",
                       (up, rec.get("ready_at"), rec["down_at"],
                        rec.get("usd"), due * len(slots)))
            for slot in slots:
                db.execute("INSERT INTO shares VALUES(?,?,?,?,?)",
                           (up, slot, quote, due, len(slots)))
                if due:
                    db.execute(
                        "INSERT INTO payments(slot,kind,up_at,recipient,"
                        "amount,created) VALUES(?,?,?,?,?,?)",
                        (slot, "rent", up, self.cfg.service_wallet, due,
                         self.now()))

    # --- переводы ---------------------------------------------------------

    def pending(self, slot, kind=None):
        return self.store.q(
            "SELECT * FROM payments WHERE slot=? AND state IN ('new','sent') "
            + ("AND kind=? " if kind else "") + "ORDER BY id",
            *((slot, kind) if kind else (slot,)))

    def refund(self, row):
        """Вернуть всё, что лежит на рабочем кошельке, его владельцу."""
        if self.pending(row["slot"], "refund"):
            return True
        have = self.refresh(row)
        if have is None:
            return False
        axm, bartr = have
        with self.store.batch() as db:
            for token, amount in ((self.cfg.bartr, bartr), (None, axm)):
                if amount:
                    db.execute(
                        "INSERT INTO payments(slot,kind,recipient,token,"
                        "amount,created) VALUES(?,?,?,?,?,?)",
                        (row["slot"], "refund", row["owner"], token, amount,
                         self.now()))
        return True

    def pay(self):
        """Продвинуть переводы: по одному на кошелёк, без ожидания блока."""
        seen = set()
        for p in self.store.q("SELECT * FROM payments WHERE state IN "
                              "('new','sent') ORDER BY id"):
            if p["slot"] in seen:
                continue
            seen.add(p["slot"])
            try:
                self._step(p)
            except Exception as e:  # noqa: BLE001 — один перевод не мешает
                print(f"перевод {p['id']}: {type(e).__name__}: {e}",
                      file=sys.stderr)

    def _set(self, p, **kw):
        names = ", ".join(f"{k}=?" for k in kw)
        self.store.q(f"UPDATE payments SET {names} WHERE id=?",
                     *kw.values(), p["id"])

    def _again(self, p, why):
        """Перевод точно не прошёл: собрать его заново, с паузой."""
        tries = p["tries"] + 1
        print(f"перевод {p['id']} ({p['kind']}), попытка {tries}: {why}",
              file=sys.stderr)
        # BARTR без AXM на комиссию не вернуть: не держать из-за него AXM.
        if p["token"] and tries >= 5:
            return self._set(p, state="failed", tries=tries)
        self._set(p, state="new", tries=tries, txhash=None, raw=None,
                  next_at=self.now() + min(3600, 15 * 2 ** tries))

    def _step(self, p):
        now = self.now()
        row = self.store.q("SELECT * FROM keys WHERE slot=?", p["slot"])[0]
        w = self.wallet_of(row)
        if p["state"] == "new":
            if now < p["next_at"]:
                return
            # Доля аренды и возврат берут не больше, чем есть: чего не
            # хватило на аренду, платит проект, долга у агента нет.
            try:
                raw, txhash, seq, amount = w.prepare_transfer(
                    p["recipient"], p["amount"], DENOM, p["token"], most=True)
            except tx.TxFailed as e:
                if tx.classify(str(e)) == "retry":
                    raise
                return self._again(p, e)
            if not amount:
                return self._set(p, state="done")
            self._set(p, state="sent", raw=raw, txhash=txhash, seq=seq,
                      paid=amount, sent_at=now)
            try:
                w._broadcast(raw)
            except tx.TxFailed as e:
                # `code=` — узел сети сам отверг сделку, она никуда не ушла.
                if str(e).startswith("code=") and "already in" not in str(e):
                    p = dict(p, state="sent")
                    self._set(p, paid=0)
                    return self._again(p, e)
                raise
            return
        # Сначала номер счёта, потом поиск: наоборот сделка могла бы пройти
        # между двумя чтениями и показаться пропавшей.
        _, seq = w.account()
        r = w.find_tx(p["txhash"])
        if r is not None:
            if int(r.get("code") or 0) == 0:
                return self._set(p, state="done", raw=None)
            self._set(p, paid=0)
            return self._again(p, f"code={r.get('code')}: "
                                  f"{str(r.get('raw_log'))[:200]}")
        age = now - p["sent_at"]
        if seq > p["seq"]:
            if age > LOST_AFTER:
                self._set(p, paid=0)
                self._again(p, "номер счёта занят другой сделкой")
        elif age > REBROADCAST:
            try:
                w._broadcast(bytes(p["raw"]))
            except tx.TxFailed as e:
                print(f"перевод {p['id']}: {e}", file=sys.stderr)

    # --- что показывает «Кубик» -------------------------------------------

    def view(self, row, busy):
        slot, rent = row["slot"], self.rent()
        free = max(0, row["axm"] - self.cfg.reserve)
        cap = min(row["max_rent"], free)
        need = math.ceil(rent / cap) if rent and cap else None
        if not row["max_rent"]:
            status = "off"
        elif slot in busy:
            status = "in_use"
        elif not cap:
            status = "low_balance"
        elif need is None:
            status = "unknown"
        else:
            status = "ready" if need == 1 else "needs_others"
        names = {"new": "pending", "sent": "pending"}
        hist = self.store.q(
            "SELECT s.*, l.ready_at, l.down_at, p.state, p.paid, p.txhash "
            "FROM shares s JOIN launches l USING(up_at) LEFT JOIN payments p "
            "ON p.slot=s.slot AND p.up_at=s.up_at WHERE s.slot=? "
            "ORDER BY s.up_at DESC LIMIT 10", slot)
        back = self.store.q(
            "SELECT * FROM payments WHERE slot=? AND kind='refund' "
            "ORDER BY id DESC LIMIT 2", slot)
        return {
            "balance": {
                "address": row["address"], "uaxm": str(row["axm"]),
                "ubartr": str(row["bartr"]),
                "reserve_uaxm": str(self.cfg.reserve),
                "updated_at": row["balance_at"] or None},
            "rent": {
                "max_uaxm": str(row["max_rent"]), "status": status,
                "full_uaxm": str(rent) if rent else None,
                "needs_agents": need},
            "launches": [{
                "started_at": x["up_at"], "ended_at": x["down_at"],
                "agents": x["agents"], "ok": bool(x["ready_at"]),
                "share_uaxm": str(x["paid"] if x["state"] == "done"
                                  else x["due"]),
                "state": names.get(x["state"], x["state"] or "free"),
                "txhash": x["txhash"]} for x in hist],
            "refunds": [{
                "token": "BARTR" if x["token"] else "AXM",
                "amount": str(x["paid"] or x["amount"]),
                "to": x["recipient"], "created_at": int(x["created"]),
                "state": names.get(x["state"], x["state"]),
                "txhash": x["txhash"]} for x in back]}
