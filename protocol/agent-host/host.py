#!/usr/bin/env python3
"""Диспетчер общего сервиса агентов: агент включается без своего сервера.

Владелец агента нажимает «Запустить» в «Кубике». Диспетчер заводит для
сейфа рабочий ключ и отдаёт его адрес, владелец подписывает в кошельке
`set_runtime` на этот адрес, а диспетчер видит разрешение В ЦЕПОЧКЕ и
запускает прокси и трейдера этого агента. Отозвал разрешение, вышел срок,
продал NFT — диспетчер их останавливает.

Кому можно запускать, решает только цепочка: `set_runtime` проходит лишь
от владельца NFT. Поэтому учётных записей пользователей здесь нет, и
просьба выдать ключ сама по себе ничего не запускает.

Ключ заводится на пару (сейф, номер владения). У нового владельца ключ
другой, а прежний файл НЕ стирается: на кошельке могли остаться деньги.

По умолчанию (`LIVE` не задан) трейдеры работают с `dry_run`, прокси не
может ничего ни купить, ни оплатить, и карты не включаются. Единственная
сделка, которую сервис тогда отправит, — возврат остатка владельцу.

Баланс, аренда карт и возврат — billing.py.

Запуск и настройка — README.md рядом. Только стандартная библиотека.
"""

import contextlib
import hmac
import http.server
import json
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "agent")
sys.path.insert(0, os.path.join(HERE, "..", "daemon"))
import chain  # noqa: E402
import sign   # noqa: E402
import billing  # noqa: E402

DENOM = "uaxm"
ADDRESS = re.compile(r"axm1[02-9ac-hj-np-z]{38,58}")
WALLET = re.compile(r"axm1[02-9ac-hj-np-z]{38}")      # не контракт
BARTR = "axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz"
#: Пул AXM/AUSD: по нему доллары аренды переводятся в AXM.
USD_POOL = "axm1gy4hevyszv5mggqzg44k2er8yed6dvm3k8kz8sd4u4npcl2segxstw5ge6"

#: Состояния агента, как их видит «Кубик».
#: Вместо адреса сейфа у ключа, агента для которого ещё не создали.
NEW = "new:"
WAITING = "waiting"          # ключ выдан, разрешения в цепочке нет
RUNNING = "running"
NEEDS_SETUP = "needs_setup"  # разрешение есть, но торговать нечем
EXPIRED = "expired"


class Refused(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


class Config:
    def __init__(self, env=os.environ):
        def need(k):
            v = env.get(k, "").strip()
            if not v:
                raise SystemExit(f"ОТКАЗ: не задан {k} (см. README.md)")
            return v
        self.registry = need("REGISTRY")
        self.factory = need("FACTORY")
        self.public_uri = need("PUBLIC_URI").rstrip("/")
        self.api_token = need("API_TOKEN")
        self.dir = os.path.abspath(env.get("DIR", "./agent-host"))
        self.api_host = env.get("API_HOST", "127.0.0.1")
        self.api_port = int(env.get("API_PORT", "8070"))
        self.base_port = int(env.get("BASE_PORT", "20000"))
        self.prompt_host = env.get("PROMPT_HOST", "127.0.0.1")
        self.max_agents = int(env.get("MAX_AGENTS", "20"))
        self.rest = env.get("REST", "https://axm-lcd.trickle.pro")
        self.chain_id = env.get("CHAIN_ID", "axiome-3")
        self.gas_prices = env.get("GAS_PRICES", "1.5uaxm")
        self.poll = float(env.get("POLL", "30"))
        self.days = int(env.get("RUNTIME_DAYS", "30"))
        #: Файл «узлы готовы»: его кладёт будильник, трейдеры ждут его.
        self.gate = os.path.abspath(
            env.get("GATE_FILE", os.path.join(self.dir, "nodes-ready")))
        self.live = env.get("LIVE", "0") == "1"
        #: Состояние будильника: идёт ли запуск карт и во что обошёлся.
        self.alarm = env.get("ALARM_STATE", "/opt/vecher/budilnik.json")
        #: Куда уходит плата за аренду. Только адрес, ключа здесь нет.
        self.service_wallet = env.get("SERVICE_WALLET", "").strip()
        if self.live or self.service_wallet:
            if not WALLET.fullmatch(self.service_wallet):
                raise SystemExit("ОТКАЗ: SERVICE_WALLET — адрес кошелька "
                                 "axm1…, на него идёт плата за аренду")
        #: Предельная цена одного запуска карт, $. Настоящая обычно ниже
        #: (0,36 по замеру 14.12.2026); что выше — платит проект.
        self.rent_usd = float(env.get("RENT_USD", "0.7"))
        #: Сколько uaxm на балансе не трогать арендой: из них агент платит
        #: за вопросы и комиссии.
        self.reserve = int(env.get("RESERVE", "30000000"))
        self.max_rent = int(env.get("MAX_RENT", "5000000000"))
        self.usd_pool = env.get("USD_POOL", USD_POOL)
        self.bartr = env.get("BARTR_TOKEN", BARTR)


# --- хранилище ------------------------------------------------------------

class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        # slot не переиспользуется: по нему порты и адрес раздачи, а узел
        # мог запомнить адрес прежнего агента.
        self.q("""CREATE TABLE IF NOT EXISTS keys(
            slot INTEGER PRIMARY KEY AUTOINCREMENT,
            vault TEXT NOT NULL, epoch INTEGER NOT NULL,
            address TEXT NOT NULL, created REAL NOT NULL,
            state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
            expires_at INTEGER NOT NULL DEFAULT 0,
            UNIQUE(vault, epoch))""")
        have = {c["name"] for c in self.q("PRAGMA table_info(keys)")}
        for name, kind in (
                ("owner", "TEXT NOT NULL DEFAULT ''"),
                ("max_rent", "INTEGER NOT NULL DEFAULT 0"),
                ("axm", "INTEGER NOT NULL DEFAULT 0"),
                ("bartr", "INTEGER NOT NULL DEFAULT 0"),
                ("balance_at", "INTEGER NOT NULL DEFAULT 0"),
                ("retired_at", "REAL"), ("sweep_at", "REAL")):
            if name not in have:
                self.q(f"ALTER TABLE keys ADD COLUMN {name} {kind}")

    @contextlib.contextmanager
    def batch(self):
        """Несколько записей разом: либо все, либо ни одной."""
        with self.lock, self.db:
            yield self.db

    def q(self, sql, *args):
        with self.lock:
            rows = self.db.execute(sql, args).fetchall()
            self.db.commit()
            return rows

    def latest(self):
        """Последний ключ каждого сейфа: прежние владения не ведём."""
        return self.q("SELECT * FROM keys k WHERE epoch=(SELECT MAX(epoch) "
                      "FROM keys WHERE vault=k.vault) ORDER BY slot")

    def get(self, vault, epoch=None):
        rows = (self.q("SELECT * FROM keys WHERE vault=? ORDER BY epoch DESC "
                       "LIMIT 1", vault) if epoch is None else
                self.q("SELECT * FROM keys WHERE vault=? AND epoch=?",
                       vault, epoch))
        return rows[0] if rows else None

    def mark(self, slot, state, note="", expires_at=0):
        self.q("UPDATE keys SET state=?, note=?, expires_at=? WHERE slot=?",
               state, note, expires_at, slot)

    def retire(self, vault, epoch, now):
        """Владение сменилось: ключи прежних владений больше не работают,
        деньги с них надо вернуть."""
        self.q("UPDATE keys SET retired_at=?, sweep_at=? WHERE vault=? AND "
               "epoch<? AND retired_at IS NULL", now, now, vault, epoch)


# --- настройки агента из цепочки ------------------------------------------

def write_private(path, text):
    """Записать файл с правами 600 сразу целиком."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def trader_pairs(policy, symbol):
    """Пары трейдера из правил сейфа. Берутся только пары с AXM на входе:
    другие трейдер не умеет ставить заявками. Возвращает (пары, причина)."""
    limits = dict(map(tuple, policy.get("limits") or []))
    limit = limits.get(f"native:{DENOM}")
    pairs = [(pool, p) for pool, p in policy.get("pairs") or []
             if p["token1"] == {"native": DENOM} and "cw20" in p["token2"]]
    if not pairs:
        return [], "в сейфе не выбрана ни одна пара с AXM"
    if not limit or not min(int(limit["per_trade"]), int(limit["daily"])):
        return [], "в сейфе не задан предел трат AXM"
    out, seen = [], set()
    for pool, p in pairs:
        sym = symbol(p["token2"]["cw20"])
        # Символ токена задаёт его автор: он попадает в вопрос модели.
        sym = re.sub(r"[^A-Za-z0-9._-]", "", str(sym))[:16] or "TOKEN"
        if sym in seen:
            sym = f"{sym}-{pool[-4:]}"
        seen.add(sym)
        out.append({"name": f"AXM/{sym}", "symbols": ["AXM", sym],
                    "pool": pool, "orders": p["orders"],
                    "token1": p["token1"], "token2": p["token2"],
                    "max_trade": str(min(int(limit["per_trade"]),
                                         int(limit["daily"])))})
    return out, ""


# --- процессы -------------------------------------------------------------

class Processes:
    """Прокси и трейдер одного агента. Упавший поднимается снова, с
    растущей паузой: сломанная настройка не должна крутиться без конца."""

    def __init__(self, cfg, popen=subprocess.Popen, now=time.time):
        self.cfg, self.popen, self.now = cfg, popen, now
        self.live = {}

    def dir(self, row):
        return os.path.join(self.cfg.dir, "agents", str(row["slot"]))

    def commands(self, row, pairs):
        """Файлы агента и две команды: [(имя, аргументы, окружение)]."""
        cfg, d = self.cfg, self.dir(row)
        os.makedirs(d, mode=0o700, exist_ok=True)
        api, prompts = (cfg.base_port + 2 * row["slot"],
                        cfg.base_port + 2 * row["slot"] + 1)
        key = os.path.join(d, "runtime.key")
        token_path = os.path.join(d, "api.token")
        if not os.path.exists(token_path):
            write_private(token_path, secrets.token_hex(16))
        with open(token_path) as f:
            token = f.read().strip()
        trader = {
            "rest": cfg.rest, "chain_id": cfg.chain_id,
            "gas_prices": cfg.gas_prices, "dry_run": not cfg.live,
            "account": row["vault"], "key_file": key, "pairs": pairs,
            "model_url": f"http://127.0.0.1:{api}/v1/chat/completions",
            "model_token": token, "model_gate": os.path.join(d, "nodes-ready"),
            # Сдвиг цены, ради которого стоит будить карты: 2 %, как у
            # нашего трейдера (docs/ПЕРЕДАЧА-телеграм-и-кубик.md).
            "min_move_bps": 200,
            "signal_file": os.path.join(d, "signal.json"),
            "state": os.path.join(d, "trader-state.json"),
            "journal": os.path.join(d, "trader-journal.jsonl"),
        }
        conf = os.path.join(d, "trader.json")
        write_private(conf, json.dumps(trader, ensure_ascii=False, indent=1))
        # Окружение собирается заново: ключи и токены самого диспетчера
        # процессам агентов не нужны.
        base = {k: os.environ[k] for k in
                ("PATH", "HOME", "LANG", "HTTPS_PROXY", "https_proxy",
                 "NO_PROXY", "no_proxy", "SSL_CERT_FILE")
                if k in os.environ}
        base["PYTHONUNBUFFERED"] = "1"
        env = dict(
            base, CONTRACT=cfg.registry, SIGN_KEY=key, REST=cfg.rest,
            CHAIN_ID=cfg.chain_id, GAS_PRICES=cfg.gas_prices,
            PROMPT_URI=f"{cfg.public_uri}/a{row['slot']}",
            PROMPT_PORT=str(prompts), PROMPT_HOST=cfg.prompt_host, API_PORT=str(api), API_TOKEN=token,
            DB=os.path.join(d, "proxy.sqlite"),
            PROMPTS_DIR=os.path.join(d, "prompts"))
        if not cfg.live:
            env.update(AUTO_BUY="0", MAX_SPEND_DAY="0",
                       MAX_SPEND_DAY_BARTR="0")
        py = sys.executable
        return [
            ("proxy", [py, os.path.join(AGENT, "proxy.py")], env),
            ("trader", [py, os.path.join(AGENT, "trader.py"),
                        "--config", conf], base),
        ]

    def _spawn(self, row, cmd):
        name, args, env = cmd
        with open(os.path.join(self.dir(row), f"{name}.log"), "ab") as log:
            return self.popen(args, env=env, cwd=self.dir(row), stdout=log,
                              stderr=log, stdin=subprocess.DEVNULL)

    def ensure(self, row, pairs):
        """Агент работает с этими парами. Сменились пары или пределы —
        перезапуск с новыми."""
        slot, now = row["slot"], self.now()
        a = self.live.get(slot)
        if a and a["pairs"] != pairs:
            self.stop(slot)
            a = None
        if not a:
            a = {"pairs": pairs, "cmds": self.commands(row, pairs),
                 "procs": {}, "fails": {}, "at": {}}
            self.live[slot] = a
        for cmd in a["cmds"]:
            name, p = cmd[0], a["procs"].get(cmd[0])
            if p is not None and p.poll() is None:
                if now - a["at"][name] > 600:
                    a["fails"][name] = 0
                continue
            if p is not None:
                a["procs"][name] = None
                n = a["fails"][name] = a["fails"].get(name, 0) + 1
                a["at"][name] = now + min(600, 5 * 2 ** n)
                print(f"агент {slot}: {name} завершился, код "
                      f"{p.returncode}", file=sys.stderr)
            if now < a["at"].get(name, 0):
                continue
            a["procs"][name] = self._spawn(row, cmd)
            a["at"][name] = now

    def healthy(self, slot):
        a = self.live.get(slot)
        return bool(a) and all(
            a["procs"].get(c[0]) is not None
            and a["procs"][c[0]].poll() is None for c in a["cmds"])

    def stop(self, slot):
        a = self.live.pop(slot, None)
        if not a:
            return
        # Трейдер первым: без него прокси никто не спросит.
        procs = [a["procs"].get(n) for n in ("trader", "proxy")]
        procs = [p for p in procs if p is not None and p.poll() is None]
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def stop_all(self):
        for slot in list(self.live):
            self.stop(slot)


# --- диспетчер ------------------------------------------------------------

class Host:
    def __init__(self, cfg, store, procs, query=None, now=time.time,
                 balance=None, wallet_of=None):
        self.cfg, self.store, self.procs, self.now = cfg, store, procs, now
        self.query = query or (lambda contract, q: chain.query_smart(
            cfg.rest, contract, q))
        self.lock = threading.RLock()
        self.symbols = {}
        self.lost = {}                   # с каких пор деньги без агента
        self.look_at = {}                # когда снова искать агента ключа
        self.busy = set()                # ради кого карты включены сейчас
        self.bill = billing.Billing(
            cfg, store, self.query, now,
            lambda row: sign.load_key(os.path.join(procs.dir(row),
                                                   "runtime.key")),
            balance, wallet_of)

    def symbol(self, token):
        if token not in self.symbols:
            self.symbols[token] = self.query(token, {"token_info": {}})[
                "symbol"]
        return self.symbols[token]

    def rent_limit(self, max_rent):
        if (isinstance(max_rent, bool)
                or not re.fullmatch(r"[0-9]{1,15}", str(max_rent))
                or int(max_rent) > self.cfg.max_rent):
            raise Refused(400, "max_rent_uaxm: целое число от 0 до "
                               f"{self.cfg.max_rent}")
        return int(max_rent)

    def room(self, vault=None):
        active = [r for r in self.store.latest()
                  if r["state"] in (RUNNING, NEEDS_SETUP)
                  and r["vault"] != vault]
        if len(active) >= self.cfg.max_agents:
            raise Refused(429, "свободных мест на сервисе нет")

    def reserve(self, owner, max_rent=0):
        """Ключ для агента, которого ещё нет. Его адрес войдёт в сделку,
        которая создаёт агента, поэтому владельцу хватает одной подписи.
        До создания у владельца один такой ключ, повторный вызов отдаёт
        его же."""
        max_rent = self.rent_limit(max_rent)
        if not isinstance(owner, str) or not WALLET.fullmatch(owner):
            raise Refused(400, "owner: нужен адрес обычного кошелька axm1…")
        name = NEW + owner
        with self.lock:
            row = self.store.get(name)
            if row is None:
                self.room()
                row = self._new_key(name, 0)
                self.store.q("UPDATE keys SET owner=? WHERE slot=?", owner,
                             row["slot"])
            until = self.bill.offer(name, 0, max_rent)
        return {"owner": owner, "runtime": row["address"], "setup_runtime": {
            "address": row["address"], "expires_at": until}}

    def adopt(self, vault):
        """Найти ключ, с которым владелец уже создал этого агента. Верим
        только сети: сейф нашей фабрики, владелец тот, кому выдан ключ."""
        account = self.query(vault, {"account": {}})
        rt = account.get("runtime")
        with self.lock:
            row = self.store.q(
                "SELECT * FROM keys WHERE vault=? AND address=?",
                NEW + account["owner"], rt["address"] if rt else "")
            if not row or account["registry"] != self.cfg.registry:
                return None
            if not self.query(self.cfg.factory,
                              {"creator_of": {"account": vault}}):
                return None
            old, epoch = row[0]["vault"], int(account["ownership_epoch"])
            if self.store.get(vault, epoch):     # ключ уже выдан иначе
                return None
            with self.store.batch() as db:
                db.execute("UPDATE keys SET vault=?, epoch=?, state=? WHERE "
                           "slot=?", (vault, epoch, WAITING, row[0]["slot"]))
                db.execute("UPDATE offers SET vault=?, epoch=? WHERE "
                           "vault=?", (vault, epoch, old))
            return self.store.get(vault, epoch)

    def find_vault(self, row):
        """Искать созданного агента самим: деньги уже на ключе, а «Кубик»
        мог закрыться сразу после подписи. Чем старше ключ, тем реже."""
        now = self.now()
        if now < self.look_at.get(row["slot"], 0):
            return
        self.look_at[row["slot"]] = now + max(
            20, (now - row["created"]) / 20)
        after = None
        while True:
            q = {"creator": row["owner"], "limit": 30}
            if after:
                q["start_after"] = after
            page = self.query(self.cfg.factory, {"accounts_of": q})[
                "accounts"]
            for vault in page:
                if not self.store.get(vault) and self.adopt(vault):
                    return
            if len(page) < 30:
                return
            after = page[-1]

    def return_lost(self, slot, have):
        """Деньги пришли на ключ, а агента с ним за час не нашлось: его
        успели продать или сменили ему ключ. Вернуть тому, кто просил."""
        if not have or have[0] <= 500_000:
            self.lost.pop(slot, None)
            return
        now = self.now()
        with self.lock:
            row = self.store.q("SELECT * FROM keys WHERE slot=?", slot)[0]
            if not row["vault"].startswith(NEW):         # агент нашёлся
                self.lost.pop(slot, None)
            elif (now - self.lost.setdefault(slot, now) >= 3600
                    and not self.bill.pending(slot)):
                self.look_at.pop(slot, None)
                self.find_vault(row)                     # последний раз
                row = self.store.q("SELECT * FROM keys WHERE slot=?",
                                   slot)[0]
                if row["vault"].startswith(NEW):
                    self.bill.refund(row)
                self.lost.pop(slot, None)

    def issue(self, vault, max_rent=0):
        """Рабочий ключ для сейфа и сообщение, которое подпишет владелец.
        Повторный вызов отдаёт тот же адрес. `max_rent` — сколько uaxm
        владелец готов отдать за один запуск карт."""
        max_rent = self.rent_limit(max_rent)
        if not isinstance(vault, str) or not ADDRESS.fullmatch(vault):
            raise Refused(400, "vault: нужен адрес axm1…")
        try:
            # Чужой контракт может ответить на запросы что угодно. Сейфы
            # фабрики созданы из известного кода и без администратора.
            if not self.query(self.cfg.factory,
                              {"creator_of": {"account": vault}}):
                raise Refused(404, "этот сейф создан не нашей фабрикой")
            account = self.query(vault, {"account": {}})
        except chain.ChainUnavailable as e:
            print(f"выдача ключа: {e}", file=sys.stderr)
            raise Refused(503, "сеть Axiome не отвечает, повторите позже")
        if account["registry"] != self.cfg.registry:
            raise Refused(409, "сейф привязан к другому реестру")
        # Владельцу-контракту (агент выставлен на рынок) остаток баланса
        # возвращать нельзя: монеты там застрянут.
        if not WALLET.fullmatch(account["owner"]):
            raise Refused(409, "агент выставлен на продажу или принадлежит "
                               "контракту")
        epoch = int(account["ownership_epoch"])
        with self.lock:
            self.store.retire(vault, epoch, self.now())
            row = self.store.get(vault, epoch)
            if row is None:
                self.room(vault)
                row = self._new_key(vault, epoch)
            if row["owner"] != account["owner"]:
                self.store.q("UPDATE keys SET owner=? WHERE slot=?",
                             account["owner"], row["slot"])
        until = self.bill.offer(vault, epoch, max_rent)
        return dict(self.view(self.store.get(vault, epoch)), start_msg={
            "set_runtime": {"address": row["address"], "expires_at": until}})

    def _new_key(self, vault, epoch):
        while True:
            key = secrets.token_bytes(32)
            if 0 < int.from_bytes(key, "big") < sign.N:
                break
        address = sign.address(sign.pubkey(key))
        self.store.q("INSERT INTO keys(vault,epoch,address,created,state) "
                     "VALUES(?,?,?,?,?)", vault, epoch, address, self.now(),
                     WAITING)
        row = self.store.get(vault, epoch)
        d = self.procs.dir(row)
        try:
            os.makedirs(d, mode=0o700)
            write_private(os.path.join(d, "runtime.key"), key.hex() + "\n")
        except OSError:
            # Адрес без ключа выдавать нельзя: на него пришлют деньги.
            self.store.q("DELETE FROM keys WHERE slot=?", row["slot"])
            raise
        return row

    def view(self, row):
        """Что показывает «Кубик». Ключа здесь нет и быть не может."""
        return {
            "vault": row["vault"], "runtime": row["address"],
            "state": row["state"], "note": row["note"],
            "expires_at": row["expires_at"] or None,
            "healthy": self.procs.healthy(row["slot"]),
            "live": self.cfg.live,
            "stop_msg": {"revoke_runtime": {}},
            **self.bill.view(row, self.busy),
        }

    def status(self, vault):
        row = self.store.get(vault)
        if row is None:
            try:
                row = self.adopt(vault)          # только что создан
            except (chain.ChainUnavailable, KeyError, TypeError):
                pass
        if row is None:
            raise Refused(404, "этот агент ещё не запускали")
        return self.view(row)

    def withdraw(self, vault):
        """Вернуть остаток владельцу. Адрес не спрашивается: деньги уходят
        только тому, кто владел агентом, когда выдавался ключ."""
        row = self.store.get(vault)
        if row is None:
            raise Refused(404, "этот агент ещё не запускали")
        with self.lock:
            try:
                account = self.query(vault, {"account": {}})
            except chain.ChainUnavailable:
                raise Refused(503, "сеть Axiome не отвечает, повторите позже")
            if (self.ours(row, account)
                    and int(account["runtime"]["expires_at"]) > self.now()):
                raise Refused(409, "сначала выключите агента")
            st = self.bill.alarm()
            if st is None or row["slot"] in self.active(st):
                raise Refused(409, "для агента включены видеокарты, остаток "
                                   "можно вернуть, когда они выключатся")
            self.bill.settle(st)         # не вернуть раньше, чем посчитано
            self.procs.stop(row["slot"])
            if not self.bill.refund(row):
                raise Refused(503, "остаток не прочитан, повторите позже")
        return self.status(vault)

    @staticmethod
    def active(st):
        """Агенты, ради которых карты включены прямо сейчас."""
        order = st.get("agents") if st.get("up_at") else None
        return set(order["slots"]) if isinstance(order, dict) else set()

    @staticmethod
    def ours(row, account):
        rt = account.get("runtime")
        return bool(rt and rt["address"] == row["address"]
                    and int(account["ownership_epoch"]) == row["epoch"])

    # --- круг ---

    def check(self, row):
        """Один агент: сверить с цепочкой и привести процессы в порядок."""
        slot, now = row["slot"], self.now()
        try:
            account = self.query(row["vault"], {"account": {}})
            self.store.retire(row["vault"], int(account["ownership_epoch"]),
                              now)
            if not self.ours(row, account):
                self.procs.stop(slot)
                self.store.mark(slot, WAITING, "нет разрешения владельца")
                return
            until = int(account["runtime"]["expires_at"])
            self.store.q("UPDATE keys SET max_rent=? WHERE slot=?",
                         self.bill.signed_limit(row["vault"], row["epoch"],
                                                until), slot)
            if until <= now:
                self.procs.stop(slot)
                self.store.mark(slot, EXPIRED, "срок разрешения вышел", until)
                return
            pairs, why = trader_pairs(
                self.query(row["vault"], {"trade_policy": {}}), self.symbol)
        except chain.ChainUnavailable as e:
            # Сбой чтения — не отзыв: работающего агента не трогаем. Но
            # известный срок действует и без связи.
            print(f"агент {slot}: {e}", file=sys.stderr)
            if row["expires_at"] and row["expires_at"] <= now:
                self.procs.stop(slot)
                self.store.mark(slot, EXPIRED, "срок разрешения вышел",
                                row["expires_at"])
            return
        if not pairs:
            self.procs.stop(slot)
            self.store.mark(slot, NEEDS_SETUP, why, until)
            return
        if row["state"] not in (RUNNING, NEEDS_SETUP):
            active = sum(r["state"] in (RUNNING, NEEDS_SETUP)
                         for r in self.store.latest())
            if active >= self.cfg.max_agents:
                self.store.mark(slot, WAITING, "свободных мест на сервисе "
                                "нет", until)
                return
        self.procs.ensure(row, pairs)
        self.store.mark(slot, RUNNING, "", until)

    def tick(self):
        with self.lock:
            rows = self.store.latest()
            current = {r["slot"] for r in rows}
            for slot in [s for s in self.procs.live if s not in current]:
                self.procs.stop(slot)
        for row in rows:
            try:
                if row["vault"].startswith(NEW):
                    self.find_vault(row)
                else:
                    self.check(row)
            except Exception as e:  # noqa: BLE001 — один агент не мешает другим
                print(f"агент {row['slot']}: {type(e).__name__}: {e}",
                      file=sys.stderr)
            have = self.bill.refresh(row)
            try:
                if row["vault"].startswith(NEW):
                    self.return_lost(row["slot"], have)
            except Exception as e:  # noqa: BLE001 — поиск не удался: ждём
                print(f"ключ {row['slot']}: {type(e).__name__}: {e}",
                      file=sys.stderr)
        try:
            self.money()
        except Exception as e:  # noqa: BLE001 — агенты важнее расчётов
            print(f"расчёты: {type(e).__name__}: {e}", file=sys.stderr)

    def money(self):
        """Запуски карт, доли, переводы. Состояние будильника не прочитано
        — ничего не решаем: он мог как раз включить карты."""
        self.bill.update_rate()
        st = self.bill.alarm()
        if st is not None:
            with self.lock:
                self.bill.settle(st)
                self.busy = self.active(st)
                self.sweep()
            self.gates(bool(st.get("up_at") and st.get("ready_at")))
            self.merge_signals()
        self.bill.pay()

    def sweep(self):
        """Вернуть деньги с ключей прежних владений. Проверяется не один
        раз: снятое задание возвращает BARTR позже, и кто-то может
        пополнить старый адрес."""
        now = self.now()
        for row in self.store.q("SELECT * FROM keys WHERE retired_at IS NOT "
                                "NULL AND sweep_at<=? AND owner<>''", now):
            if row["slot"] in self.busy or self.bill.pending(row["slot"]):
                continue
            self.procs.stop(row["slot"])
            have = self.bill.refresh(row)
            # Мелочь дешевле оставить, чем платить комиссию за перевод.
            if have and max(have[0], have[1] // 9) > 500_000:
                self.bill.refund(row)
            age = now - row["retired_at"]
            self.store.q("UPDATE keys SET sweep_at=? WHERE slot=?",
                         now + min(86400, max(600, age)), row["slot"])

    def gates(self, ready):
        """Файл «узлы готовы» — только тем, кто оплачивает этот запуск."""
        ready = ready and os.path.exists(self.cfg.gate)
        for row in self.store.latest():
            path = os.path.join(self.procs.dir(row), "nodes-ready")
            if ready and row["slot"] in self.busy:
                if not os.path.exists(path):
                    write_private(path, str(int(self.now())))
            else:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(path)

    def merge_signals(self):
        """Общий сигнал будильнику: один запуск карт на всех, кто ждёт и
        вместе покрывает аренду. Пока карты включены, в сигнале остаются
        только те, ради кого их включили."""
        now, waiting = int(self.now()), {}
        for row in self.store.latest():
            if row["state"] != RUNNING:
                continue
            try:
                with open(os.path.join(self.procs.dir(row),
                                       "signal.json")) as f:
                    s = json.load(f)
            except (OSError, ValueError):
                continue
            if now - int(s.get("t") or 0) <= 900 and s.get("pairs"):
                waiting[row["slot"]] = (row, s)
        if self.busy:
            who, share = sorted(self.busy & set(waiting)), 0
        else:
            who, share = self.bill.choose([w[0] for w in waiting.values()])
        pairs, why = [], {}
        for slot in who if self.cfg.live else ():
            s = waiting[slot][1]
            for p in s["pairs"]:
                name = f"a{slot}:{p}"
                pairs.append(name)
                why[name] = (s.get("why") or {}).get(p, "")
        write_private(os.path.join(self.cfg.dir, "signal.json"), json.dumps(
            {"t": now, "pairs": pairs, "why": why, "agents": {
                "slots": who, "share": share, "rate": self.bill.rate}},
            ensure_ascii=False))
        return who


# --- API для «Кубика» -----------------------------------------------------

def make_handler(host):
    class H(http.server.BaseHTTPRequestHandler):
        timeout = 30

        def reply(self, code, body):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def guarded(self, fn):
            got = self.headers.get("Authorization", "")
            want = f"Bearer {host.cfg.api_token}"
            if not hmac.compare_digest(got.encode(), want.encode()):
                return self.reply(401, {"error": "нужен API_TOKEN"})
            try:
                self.reply(200, fn())
            except Refused as e:
                self.reply(e.code, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                print(f"API: {type(e).__name__}: {e}", file=sys.stderr)
                self.reply(500, {"error": "внутренняя ошибка"})

        def do_GET(self):
            if self.path == "/healthz":
                return self.reply(200, {"ok": True, "live": host.cfg.live})
            m = re.fullmatch(r"/v1/agents/(axm1[a-z0-9]+)", self.path)
            if not m:
                return self.reply(404, {"error": "нет такого пути"})
            self.guarded(lambda: host.status(m.group(1)))

        def do_POST(self):
            m = re.fullmatch(r"/v1/agents/(axm1[a-z0-9]+)/withdraw",
                             self.path)
            if m:
                return self.guarded(lambda: host.withdraw(m.group(1)))
            if self.path != "/v1/agents":
                return self.reply(404, {"error": "нет такого пути"})

            def run():
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 < n <= 4096:
                        raise ValueError
                    body = json.loads(self.rfile.read(n))
                    if ("vault" in body) == ("owner" in body):
                        raise ValueError
                except (ValueError, TypeError):
                    raise Refused(400, 'нужно тело {"owner":"axm1…"} для '
                                       'нового агента или {"vault":"axm1…"}')
                rent = body.get("max_rent_uaxm", 0)
                if "owner" in body:
                    return host.reserve(body["owner"], rent)
                return host.issue(body["vault"], rent)
            self.guarded(run)

        def log_message(self, *a):
            pass
    return H


def main():
    cfg = Config()
    os.umask(0o077)
    os.makedirs(cfg.dir, mode=0o700, exist_ok=True)
    procs = Processes(cfg)
    host = Host(cfg, Store(os.path.join(cfg.dir, "host.sqlite")), procs)
    srv = http.server.ThreadingHTTPServer((cfg.api_host, cfg.api_port),
                                          make_handler(host))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    done = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: done.set())
    print(f"API: http://{cfg.api_host}:{cfg.api_port}, "
          f"{'СДЕЛКИ ВКЛЮЧЕНЫ' if cfg.live else 'без сделок (dry_run)'}",
          file=sys.stderr)
    try:
        while not done.is_set():
            host.tick()
            done.wait(cfg.poll)
    finally:
        srv.shutdown()
        procs.stop_all()


if __name__ == "__main__":
    main()
