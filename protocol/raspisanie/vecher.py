#!/usr/bin/env python3
"""Вечерние часы сети: три узла на RTX 4090 с 19:00 до 20:00 по Москве.

Запускается по расписанию на сервере (cron, см. vecher.cron):

    vecher.py up              поднять узлы: запустить остановленные машины
                              vast.ai или арендовать новые, отвезти ключ,
                              запустить start.sh и дождаться петли
    vecher.py down            дождаться, пока незакрытые задания закроются
                              (не дольше drain_min), стереть ключи с машин
                              и УНИЧТОЖИТЬ машины
    vecher.py down --no-drain то же без ожидания — страховка в 20:30
    vecher.py balance         сколько денег на vast.ai; мало — сказать
                              админам бота в Telegram (это же делает up)
    vecher.py status          что с машинами и залогами
    vecher.py stake           внести залог тем узлам, у которых его нет.
                              Подпись на каждый узел; вручную, не по cron

Только стандартная библиотека и CLI vastai. Ключи узлов лежат на сервере
(keys/nodeN.key, права 600) и уезжают на машину по stdin ssh — в
командной строке и в журнале их нет. При `down` ключ стирается с машины
ДО уничтожения машины.

Почему так, а не иначе:
- Уничтожение, а не остановка (с 16 ноября): за диск остановленной машины
  vast.ai берёт деньги круглые сутки. 12–15 ноября диски простаивавших
  машин стоили ≈ $9,4 — две трети того, что стоили сами карты. Новая
  аренда каждый вечер — плюс 5–10 минут на образ и модель, это дешевле.
- Залог не снимается: выключенный узел заданий не берёт, а брошенное
  задание контракт возвращает в очередь без наказания (release_job).
- Перед остановкой ждём незакрытые задания: исполнитель без проверяющих
  своё не получит, и заказчику вернут деньги только через час.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get("VECHER_HOME", "/opt/vecher"))
SSH_OPTS = [
    "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
    "-o", "LogLevel=ERROR", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=30",
]
LOOP_MARK = "===== 8. петля"

#: Пауза перед новым поиском, если vast.ai не нашёл предложений. 12 ноября
#: первый поиск вечера вернул пусто, а следующий через 4 с нашёл машину —
#: пустой ответ бывает мимолётным, сдаваться по нему нельзя.
RENT_RETRY_PAUSE = 30
_print_lock = threading.Lock()
_rent_lock = threading.Lock()


def log(name, msg):
    with _print_lock:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{name}] {msg}", flush=True)


# ---------------------------------------------------------------- настройки

#: Идентификатор сети. 9 декабря 2026 Axiome переходит с axiome-1 на
#: axiome-2 через экспорт состояния: в настройке это одно поле chain_id.
DEFAULT_CHAIN_ID = "axiome-3"


def chain_id(conf):
    return conf.get("chain_id") or DEFAULT_CHAIN_ID


def load_conf():
    conf = json.loads((HOME / "vecher.json").read_text(encoding="utf-8"))
    for k in ("contract", "image", "nodes", "offer_query"):
        if k not in conf:
            raise SystemExit(f"в vecher.json нет «{k}»")
    conf.setdefault("rest", "https://axm-lcd.trickle.pro")
    conf.setdefault("vastai", "vastai")
    conf.setdefault("max_dph", 0.6)
    conf.setdefault("disk", 60)
    conf.setdefault("start_wait_min", 6)
    conf.setdefault("rent_wait_min", 25)
    conf.setdefault("ready_wait_min", 25)
    conf.setdefault("drain_min", 10)
    conf.setdefault("rent_tries", 3)
    #: Ниже этой суммы на vast.ai — предупредить админов бота, $.
    conf.setdefault("balance_alert", 5.0)
    #: Сколько примерно стоит один вечер, $: для «хватит на N вечеров».
    conf.setdefault("evening_cost", 2.5)
    #: Файл окружения бота: оттуда TG_TOKEN и ADMINS для предупреждений.
    conf.setdefault("tg_env", "/opt/vi-bot/env")
    return conf


def load_state():
    p = HOME / "state.json"
    return json.loads(p.read_text()) if p.exists() else {}


_state_lock = threading.Lock()


def save_instance(name, inst_id, price=None):
    """Запомнить машину узла. `price` — из чего складывается её цена."""
    with _state_lock:
        st = load_state()
        if inst_id is None:
            st.pop(name, None)
        else:
            st[name] = {"instance": int(inst_id),
                        **({"price": price} if price else {})}
        tmp = HOME / "state.json.tmp"
        tmp.write_text(json.dumps(st, indent=1))
        tmp.replace(HOME / "state.json")


def key_hex(path):
    """Ключ из файла: только шестнадцатеричные знаки, ровно 64.

    Файлы сохранялись в Windows: BOM, CR, UTF-16 — всё это не hex и
    отбрасывается. Неверная длина — отказ, а не попытка угадать.
    """
    raw = Path(path).read_bytes().decode("latin-1").replace("\x00", "")
    # Файл ключа — строки «имя=значение»; ключ в строке privkey_hex=.
    # Файл из одной строки hex тоже принимается.
    m = re.search(r"^\W*privkey_hex=(.*)$", raw, re.M)
    h = re.sub(r"[^0-9a-fA-F]", "", m.group(1) if m else raw)
    if len(h) != 64:
        raise RuntimeError(f"{path}: после очистки {len(h)} знаков, нужно 64")
    return h


# ------------------------------------------------------------------ vast.ai

def vast(conf, *args, timeout=120):
    """Вызов CLI. Возвращает (код, вывод)."""
    r = subprocess.run(
        [conf["vastai"], *map(str, args)], capture_output=True, text=True,
        timeout=timeout, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    return r.returncode, (r.stdout + r.stderr).strip()


def vast_json(conf, *args):
    code, out = vast(conf, *args, "--raw")
    try:
        # После JSON утилита бывает дописывает предупреждение в stderr.
        return json.JSONDecoder().raw_decode(out)[0]
    except ValueError:
        raise RuntimeError(f"vastai {' '.join(map(str, args[:2]))}: {out[-300:]}")


def show(conf, inst_id):
    """Описание машины или None, если её больше нет."""
    code, out = vast(conf, "show", "instance", inst_id, "--raw")
    try:
        d = json.loads(out)
    except ValueError:
        return None
    if isinstance(d, dict) and d.get("id"):
        return d
    return None


def stale_image(inst, conf):
    """Образ машины, если он не тот, что в настройках, иначе None.

    Остановленная машина при запуске остаётся на образе, с которым её
    создали: сменить digest в настройках мало, прежние машины так и
    работали бы на старой сборке. Такую машину не запускают, а заменяют.
    """
    img = inst.get("image_uuid")
    if img and img != conf["image"]:
        return img
    return None


def host_port(inst, container_port):
    ports = inst.get("ports") or {}
    for m in ports.get(f"{container_port}/tcp") or []:
        if m.get("HostPort"):
            return int(m["HostPort"])
    return None


def addr(inst, relay=False):
    """(ip, порт ssh, порт связок) прямого доступа или None."""
    ip = (inst.get("public_ipaddr") or "").strip()
    p22, p8081 = host_port(inst, 22), host_port(inst, 8081)
    if relay:
        if ip and p22:
            return ip, p22, None
        if inst.get("ssh_host") and inst.get("ssh_port"):
            return inst["ssh_host"], int(inst["ssh_port"]), None
        return None
    if ip and p22 and p8081:
        return ip, p22, p8081
    return None


def wait_running(conf, name, inst_id, minutes):
    end = time.time() + minutes * 60
    last = None
    while time.time() < end:
        inst = show(conf, inst_id)
        if inst is None:
            log(name, f"машина {inst_id} исчезла")
            return None
        st = inst.get("actual_status")
        if st != last:
            log(name, f"машина {inst_id}: {st}")
            last = st
        if st == "running" and addr(inst, conf.get("relay_url")):
            return inst
        time.sleep(15)
    log(name, f"машина {inst_id} не запустилась за {minutes} мин")
    return None


def destroy(conf, name, inst_id):
    if conf.get("worker_lcd"):
        stop_worker_link(inst_id)
    code, out = vast(conf, "destroy", "instance", inst_id, "-y")
    log(name, f"уничтожена {inst_id}: {out[-120:]}")


def our_label():
    """Начало метки наших машин. В нём признак папки VECHER_HOME: на том
    же аккаунте vast.ai бывают узлы из другой папки с теми же именами."""
    home = hashlib.sha256(str(HOME.resolve()).encode()).hexdigest()[:8]
    return f"vi-node-{home}-"


def hide_keys(text):
    """Без длинных шестнадцатеричных строк: так выглядят ключи машин."""
    return re.sub(r"[0-9a-fA-F]{24,}", "<скрыто>", str(text))


#: Сколько гигабайт машина скачивает на запуске: образ и модель.
#: По счетам vast.ai 29.12.2026 — 14,5 ГБ на каждой из двух машин.
DOWNLOAD_GB = 14.5

#: Сколько часов обычно длится оплата машины: ради сравнения предложений.
RENT_HOURS = 0.5


def price_parts(offer, conf):
    """Цена машины по частям, как в счёте vast.ai: карта и диск в $/ч,
    скачивание — $ за весь запуск. `dph_total` предложения посчитан с
    диском 5 ГБ и без скачивания, а оно бывает дороже самой карты."""
    base = offer.get("dph_base")
    total = float(offer.get("dph_total") or 0)
    disk = float(offer.get("storage_cost") or 0) * float(conf["disk"]) / 720
    return {"gpu": float(base) if base is not None else total, "disk": disk,
            "download": float(offer.get("inet_down_cost") or 0)
            * float(conf.get("download_gb") or DOWNLOAD_GB)}


def price_for(parts, hours):
    return (parts["gpu"] + parts["disk"]) * hours + parts["download"]


def pick_offer(offers, conf, avoid_machines, avoid_offers):
    """Самое дешёвое предложение, считая весь запуск, а не только карту."""
    ok = [o for o in offers if o.get("dph_total", 99) <= conf["max_dph"]
          and o.get("machine_id") not in avoid_machines
          and o.get("id") not in avoid_offers]
    return min(ok, default=None, key=lambda o: price_for(
        price_parts(o, conf), RENT_HOURS))


def our_machines(conf, label=None):
    """Номера машин аккаунта с нашей меткой."""
    label = label or our_label()
    d = vast_json(conf, "show", "instances")
    if isinstance(d, dict):
        d = d.get("instances") or []
    return [int(i["id"]) for i in d
            if str(i.get("label") or "").startswith(label)]


def try_destroy(conf, name, inst_id):
    """Зависший vast.ai не должен ронять запуск узлов."""
    try:
        destroy(conf, name, inst_id)
    except Exception as e:  # noqa: BLE001
        log(name, f"машина {inst_id} не удалена: {type(e).__name__}")


def drop_failed(conf, name, label, inst_id=None):
    """vast.ai ответил отказом, но машину мог создать: 28.12.2026 так
    остались две, и за их диски сутки шли деньги. Ищем и по номеру из
    ответа, и по метке: ответа могло не быть совсем."""
    left = {int(inst_id)} if inst_id else set()
    for attempt in range(4):
        for i in left:
            try_destroy(conf, name, i)
        time.sleep(5)
        try:
            left = set(our_machines(conf, label)) | {
                i for i in left if show(conf, i) is not None}
        except Exception as e:  # noqa: BLE001 — в том числе таймаут
            log(name, f"список машин не прочитан: {type(e).__name__}")
            continue
        # Без номера машина может показаться в списке не сразу.
        if not left and (inst_id or attempt):
            return True
    who = ", ".join(map(str, sorted(left))) or "номер неизвестен"
    notify(conf, f"⚠️ После неудачной аренды на vast.ai могла остаться "
                 f"машина ({who}), удалить её не вышло. За диск идут деньги: "
                 "проверьте https://cloud.vast.ai/instances/")
    return False


def sweep(conf):
    """Перед новым запуском удалить свои машины, которых нет в записи."""
    known = {v.get("instance") for v in load_state().values()
             if isinstance(v, dict)}
    try:
        lost = [i for i in our_machines(conf) if i not in known]
    except Exception as e:  # noqa: BLE001 — запуску это не мешает
        log("уборка", f"список машин не прочитан: {type(e).__name__}")
        return
    for i in lost:
        try_destroy(conf, "уборка", i)


def rent(conf, name, avoid_machines, tried):
    with _rent_lock:
        offers = vast_json(conf, "search", "offers", conf["offer_query"],
                           "-o", "dph_total")
        o = pick_offer(offers, conf, avoid_machines, tried)
        if o is None:
            log(name, f"нет предложений 4090 не дороже ${conf['max_dph']}/ч")
            return None
        tried.add(o["id"])
        avoid_machines.add(o.get("machine_id"))
        parts = price_parts(o, conf)
        log(name, f"арендую предложение {o['id']}: ${o['dph_total']:.3f}/ч и "
                  f"${parts['download']:.2f} за скачивание, "
                  f"{o.get('geolocation', '?')}")
        label = f"{our_label()}{name}-{int(time.time())}"
        network = [] if conf.get("relay_url") else ["--direct", "--env", "-p 8081:8081"]
        try:
            # --cancel-unavail: не вышло запустить — вернуть отказ, а не
            # оставить остановленную машину с платным диском.
            d = vast_json(conf, "create", "instance", o["id"], "--image", conf["image"],
                          "--disk", conf["disk"], "--ssh", *network,
                          "--label", label, "--cancel-unavail",
                          "--onstart-cmd", "sleep infinity")
        except Exception as e:  # noqa: BLE001 — машина могла появиться
            d = {"error": f"{type(e).__name__}: {e}"}
    if not isinstance(d, dict):
        d = {"error": str(d)}
    if not d.get("success") or not d.get("new_contract"):
        # Весь ответ в журнал нельзя: в нём ключ машины.
        why = d.get("error") or d.get("msg") or "без причины"
        log(name, f"аренда не удалась: {hide_keys(why)[:200]}")
        drop_failed(conf, name, label, d.get("new_contract"))
        return None
    inst_id = int(d["new_contract"])
    save_instance(name, inst_id, parts)
    return inst_id


# ---------------------------------------------------------------------- ssh

def ssh(ip, port, cmd, stdin=None, timeout=120):
    r = subprocess.run(["ssh", *SSH_OPTS, "-p", str(port), f"root@{ip}", cmd],
                       input=stdin, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def wait_ssh(ip, port, minutes=5):
    end = time.time() + minutes * 60
    while time.time() < end:
        try:
            if ssh(ip, port, "true", timeout=30)[0] == 0:
                return True
        except subprocess.TimeoutExpired:
            pass
        time.sleep(10)
    return False


def worker_link_unit(inst_id):
    return f"vi-gpu-axiome-{int(inst_id)}.service"


def stop_worker_link(inst_id):
    subprocess.run(["systemctl", "stop", worker_link_unit(inst_id)],
                   capture_output=True, timeout=30, check=False)


def start_worker_link(inst_id, ip, port, chain_id=DEFAULT_CHAIN_ID):
    unit = worker_link_unit(inst_id)
    stop_worker_link(inst_id)
    forwarded = subprocess.run([
        "systemd-run", "--quiet", "--unit", unit, "--collect",
        "--property=Restart=always", "--property=RestartSec=3",
        "/usr/bin/ssh", *SSH_OPTS, "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveCountMax=3", "-NT",
        "-R", "127.0.0.1:31317:127.0.0.1:1317",
        "-R", "127.0.0.1:31657:127.0.0.1:26657", "-p", str(port), f"root@{ip}",
    ], capture_output=True, timeout=20, check=False)
    if forwarded.returncode:
        return False
    for _ in range(5):
        try:
            code, output = ssh(ip, port,
                               "curl -fsS --max-time 5 http://127.0.0.1:31317/cosmos/base/tendermint/v1beta1/node_info >/dev/null && "
                               "curl -fsS --max-time 5 http://127.0.0.1:31657/status", timeout=15)
            if code == 0:
                status = json.loads(output)["result"]
                if (status["node_info"]["network"] == chain_id
                        and status["sync_info"]["catching_up"] is False):
                    return True
        except (KeyError, ValueError, subprocess.TimeoutExpired):
            pass
        time.sleep(3)
    stop_worker_link(inst_id)
    return False


def launch_cmd(conf, endpoint):
    """Команда запуска на машине. Ключ приходит первой строкой stdin."""
    env = (f"CONTRACT={conf['contract']} ENDPOINT={shlex.quote(endpoint)} NODE_HOME=/root "
           f"VLLM_PORT=8000 BUNDLE_PORT=8081 PYTHONUNBUFFERED=1 "
           f"MAX_TOKENS={int(conf.get('max_tokens', 2048))} "
           f"CHAIN_ID={shlex.quote(chain_id(conf))}")
    if conf.get("gas_prices"):
        env += " GAS_PRICES=" + shlex.quote(conf["gas_prices"])
    if conf.get("relay_url"):
        env += " RELAY_URL=" + shlex.quote(conf["relay_url"])
    if conf.get("worker_lcd"):
        env += " REST=http://127.0.0.1:31317 RPC=http://127.0.0.1:31657"
    return ("read -r KEY_HEX; KEY_HEX=$(printf %s \"$KEY_HEX\" | tr -cd 0-9a-fA-F); "
            f"export KEY_HEX {env}; cd /root; "
            "nohup setsid /opt/node/start.sh > /root/node.log 2>&1 < /dev/null & "
            "echo запущено")


# Скобки в шаблоне — чтобы pgrep не нашёл собственную оболочку ssh:
# в её командной строке стоит «[l]oop.py», а это под шаблон не подходит.
RUNNING = "pgrep -f '[l]oop.py' >/dev/null && echo да || echo нет"
WIPE = ("for p in $(pgrep -f '[l]oop.py|[v]llm serve|[s]erve_bundles|opt/node/[s]tart'); "
        "do kill $p 2>/dev/null; done; sleep 2; "
        "rm -f /root/sign.key; "
        "axmd keys delete node --keyring-backend test -y >/dev/null 2>&1; "
        "test -e /root/sign.key && echo ключ-остался || echo ключ-стёрт")


def node_up(conf, node, avoid_machines, tried, results):
    name = node["name"]
    try:
        key = key_hex(node["key"])
    except Exception as e:
        log(name, f"ОТКАЗ: {e}")
        results[name] = False
        return
    inst = None
    inst_id = (load_state().get(name) or {}).get("instance")
    if inst_id:
        cur = show(conf, inst_id)
        if cur is not None and stale_image(cur, conf):
            log(name, f"машина {inst_id} на прежнем образе "
                      f"{stale_image(cur, conf)[-12:]} — заменяю")
            destroy(conf, name, inst_id)
            save_instance(name, None)
        elif cur is None:
            log(name, f"прежней машины {inst_id} нет")
            save_instance(name, None)
        else:
            if cur.get("actual_status") != "running":
                code, out = vast(conf, "start", "instance", inst_id)
                log(name, f"запускаю остановленную {inst_id}: {out[-120:]}")
            inst = wait_running(conf, name, inst_id, conf["start_wait_min"])
            if inst is None:
                destroy(conf, name, inst_id)
                save_instance(name, None)
            else:
                avoid_machines.add(inst.get("machine_id"))
    # Машина, к которой не пускает ssh, бесполезна весь вечер, а деньги
    # за неё идут: её уничтожают и берут другую в счёт тех же попыток.
    # Её хост уже в avoid_machines — второй раз его не предложат.
    tries = 0
    while True:
        while inst is None and tries < conf["rent_tries"]:
            tries += 1
            new_id = rent(conf, name, avoid_machines, tried)
            if new_id is None:
                time.sleep(RENT_RETRY_PAUSE)
                continue
            inst = wait_running(conf, name, new_id, conf["rent_wait_min"])
            if inst is None:
                destroy(conf, name, new_id)
                save_instance(name, None)
        if inst is None:
            log(name, "ОТКАЗ: машины нет")
            results[name] = False
            return
        ip, p22, p8081 = addr(inst, conf.get("relay_url"))
        if not wait_ssh(ip, p22):
            log(name, f"ssh {ip}:{p22} не пускает — уничтожаю и беру другую")
            destroy(conf, name, inst["id"])
            save_instance(name, None)
            inst = None
            continue

        endpoint = conf.get("relay_url") or f"http://{ip}:{p8081}"
        if conf.get("worker_lcd") and not start_worker_link(inst["id"], ip, p22, chain_id(conf)):
            log(name, "ОТКАЗ: узел Axiome недоступен через SSH-туннель")
            results[name] = False
            return
        if ssh(ip, p22, RUNNING)[1].endswith("да"):
            log(name, "петля уже работает — не трогаю")
            results[name] = True
            return
        if key is None:
            key = key_hex(node["key"])
        code, out = ssh(ip, p22, launch_cmd(conf, endpoint), stdin=key + "\n")
        key = None
        log(name, f"start.sh: {out[-80:]}; адрес доставки {endpoint}")
        why = launch_wait(conf, ip, p22)
        if why is None:
            log(name, "узел работает")
            results[name] = ensure_conformance(conf, name, ip, p22)
            return
        # Машина не завелась (vLLM не поднялся, проба не пройдена, нет
        # параметров из цепочки): держать её — платить за пустое. Ключ
        # стирается, машина уничтожается, её хост запоминается плохим на
        # BAD_DAYS дней, и в счёт тех же попыток берётся другая.
        log(name, f"ОТКАЗ на машине: {why[-300:]} — стираю ключ, уничтожаю "
                  f"и беру другую")
        try:
            ssh(ip, p22, WIPE, timeout=90)
        except subprocess.TimeoutExpired:
            log(name, "ssh не ответил — ключ на машине мог остаться")
        mark_bad(inst.get("machine_id"), why)
        avoid_machines.add(inst.get("machine_id"))
        destroy(conf, name, inst["id"])
        save_instance(name, None)
        inst = None
        if tries >= conf["rent_tries"]:
            log(name, "ОТКАЗ: попытки аренды кончились")
            results[name] = False
            return


def launch_wait(conf, ip, p22):
    """Ждать, пока петля на машине заработает. None — заработала, иначе
    причина отказа."""
    end = time.time() + conf["ready_wait_min"] * 60
    while time.time() < end:
        time.sleep(20)
        try:
            code, out = ssh(ip, p22,
                            f"grep -q '{LOOP_MARK}' /root/node.log && echo петля; "
                            "grep -m1 'ОТКАЗ' /root/node.log; "
                            "grep '^=====' /root/node.log | tail -1", timeout=60)
        except subprocess.TimeoutExpired:
            continue
        if "ОТКАЗ" in out:
            return out
        if out.startswith("петля"):
            return None
    return "петля не поднялась вовремя, см. /root/node.log на машине"


#: Сколько дней не брать хост, на котором узел не завёлся.
BAD_DAYS = 7


def bad_machines(now=None):
    """Хосты, на которых узел недавно не завёлся: {machine_id: до когда}."""
    p = HOME / "bad_machines.json"
    now = now or time.time()
    try:
        got = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return {int(k): v for k, v in got.items() if float(v.get("until", 0)) > now}


def mark_bad(machine_id, why, now=None):
    if machine_id is None:
        return
    now = now or time.time()
    with _state_lock:
        got = bad_machines(now)
        got[int(machine_id)] = {"until": now + BAD_DAYS * 86400,
                                "why": str(why)[-200:]}
        tmp = HOME / "bad_machines.json.tmp"
        tmp.write_text(json.dumps({str(k): v for k, v in got.items()},
                                  ensure_ascii=False, indent=1))
        tmp.replace(HOME / "bad_machines.json")


#: Сдать пробу, если в цепочке её нет или она к старой версии эталона.
#: start.sh пробу СЧИТАЕТ (/root/conf.json), но не сдаёт: сдача — сделка,
#: а при каждом запуске она не нужна. Петля в это время шлёт свои сделки,
#: отсюда повторы при несовпавшем номере последовательности.
CONF_SH = r"""set -u
C={contract}; N="--node {rpc}"
A=$(axmd keys show node -a --keyring-backend test)
need() {{ python3 - "$1" "$2" <<'PY'
import json, sys
e = json.loads(sys.argv[1])["data"]; c = json.loads(sys.argv[2])["data"]
p = e.get("conformance") or {{}}
print("да" if p.get("ref_version") != c["conformance_version"] else "нет")
PY
}}
for i in 1 2 3 4; do
  E=$(axmd q wasm contract-state smart $C "{{\"executor\":{{\"address\":\"$A\"}}}}" $N -o json)
  G=$(axmd q wasm contract-state smart $C '{{"config":{{}}}}' $N -o json)
  [ "$(need "$E" "$G")" = нет ] && {{ echo "проба в цепочке"; exit 0; }}
  [ -s /root/conf.json ] || {{ echo "ОТКАЗ: нет /root/conf.json"; exit 1; }}
  out=$(axmd tx wasm execute $C "$(cat /root/conf.json)" --from node --keyring-backend test $N --chain-id {chain_id} --gas auto --gas-adjustment 1.3 --gas-prices 0.0025uaxm -y -o json 2>&1 | grep '^{{')
  echo "попытка $i: $(echo "$out" | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["code"],d["txhash"][:10],d.get("raw_log","")[:120])' 2>/dev/null)"
  sleep 12
done
# Сделка последней попытки может войти в блок позже: 12 ноября узел
# получил «ОТКАЗ», а проба в цепочке была. Перед отказом смотрим ещё раз.
for i in 1 2 3; do
  sleep 10
  E=$(axmd q wasm contract-state smart $C "{{\"executor\":{{\"address\":\"$A\"}}}}" $N -o json)
  G=$(axmd q wasm contract-state smart $C '{{"config":{{}}}}' $N -o json)
  [ "$(need "$E" "$G")" = нет ] && {{ echo "проба в цепочке"; exit 0; }}
done
echo "ОТКАЗ: проба не сдана"; exit 1
"""


def ensure_conformance(conf, name, ip, p22):
    rpc = ("http://127.0.0.1:31657" if conf.get("worker_lcd")
           else conf.get("rpc", "https://api-chain.axiomechain.org"))
    sh = CONF_SH.format(contract=conf["contract"],
                        rpc=rpc, chain_id=shlex.quote(chain_id(conf)))
    try:
        code, out = ssh(ip, p22, "bash -s", stdin=sh, timeout=240)
    except subprocess.TimeoutExpired:
        log(name, "ОТКАЗ: сдача пробы не ответила")
        return False
    if code != 0:
        # Попытки сдачи видны только здесь: без них отказ не разобрать.
        for line in out.splitlines()[-6:-1]:
            log(name, line)
    log(name, out.splitlines()[-1] if out else f"проба: код {code}")
    return code == 0


# ------------------------------------------------------------------ деньги

def tg_conf(conf):
    """TG_TOKEN и ADMINS из файла окружения бота; (None, []) — если нет."""
    try:
        env = dict(line.split("=", 1) for line in
                   Path(conf["tg_env"]).read_text(encoding="utf-8").splitlines()
                   if "=" in line and not line.lstrip().startswith("#"))
    except OSError:
        return None, []
    token = env.get("TG_TOKEN", "").strip() or None
    return token, [int(x) for x in re.findall(r"-?\d+", env.get("ADMINS", ""))]


def notify(conf, text):
    """Сообщение админам бота. Не вышло — только запись в журнал."""
    token, chats = tg_conf(conf)
    if not token or not chats:
        log("telegram", "некому сказать: нет TG_TOKEN или ADMINS")
        return False
    sent = 0
    for chat in chats:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage", data=data),
                timeout=20).read()
            sent += 1
        except Exception as e:
            log("telegram", f"не отправлено в {chat}: {type(e).__name__}")
    return sent > 0


def money_left(conf):
    """Сколько можно тратить, $. Долг (отрицательный balance) вычитается."""
    u = vast_json(conf, "show", "user")
    credit = float(u.get("credit") or 0)
    balance = float(u.get("balance") or 0)
    return credit + min(balance, 0.0)


def check_balance(conf):
    """Деньги на vast.ai: записать и, если мало, сказать админам.

    Возвращает остаток или None, если vast.ai не ответил.
    """
    try:
        left = money_left(conf)
    except Exception as e:
        log("баланс", f"не прочитан: {e}")
        return None
    nights = int(max(left, 0) // conf["evening_cost"])
    log("баланс", f"${left:.2f} — примерно на {nights} вечер(а/ов)")
    if left < conf["balance_alert"]:
        notify(conf, f"⚠️ На vast.ai осталось ${left:.2f} — "
                     + ("узлы сеть не поднимет. " if left <= 0 else
                        f"хватит примерно на {nights} вечер(а/ов) "
                        f"(вечер ≈ ${conf['evening_cost']:.1f}). ")
                     + "Пополнить: https://cloud.vast.ai/billing/")
    return left


def cmd_balance(conf):
    left = check_balance(conf)
    return 0 if left is not None and left >= conf["balance_alert"] else 1


def cmd_up(conf):
    sweep(conf)
    left = check_balance(conf)
    if left is not None and left <= 0:
        log("итог", "денег на vast.ai нет — узлы не поднимаю")
        return 1
    # Хосты, на которых узел недавно не завёлся, не берём несколько дней:
    # самые дешёвые предложения часто и есть такие (медленная загрузка
    # модели, сбой пробы), и без памяти их брали бы снова каждый вечер.
    avoid, tried, results = set(bad_machines()), set(), {}
    if avoid:
        log("аренда", f"не беру хосты {sorted(avoid)}: недавно не завелись")
    threads = [threading.Thread(target=node_up, args=(conf, n, avoid, tried, results))
               for n in conf["nodes"]]
    for t in threads:
        t.start()
        time.sleep(3)  # аренда под замком, но вывод так читается легче
    for t in threads:
        t.join()
    ok = sum(results.values())
    try:
        need = int(smart(conf, {"config": {}})["checks_required"]) + 1
    except Exception:
        need = 3
    log("итог", f"работает {ok} из {len(conf['nodes'])}"
                + ("" if ok >= need else
                   f" — меньше {need}: ответы закроются, только если "
                   f"подключены чужие узлы"))
    return 0 if ok == len(conf["nodes"]) else 1


# ------------------------------------------------------------------ цепочка

def smart(conf, query):
    q = base64.b64encode(json.dumps(query).encode()).decode()
    url = f"{conf['rest'].rstrip('/')}/cosmwasm/wasm/v1/contract/{conf['contract']}/smart/{q}"
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.loads(r.read())["data"]


def unfinished(jobs):
    """Номера заданий, которые остановка оставила бы незакрытыми.

    Взятое, но без ответа, и отвеченное, но не оплаченное. Открытое не
    в счёт: его никто не взял, оно дождётся следующего вечера.
    """
    out = []
    for rec in jobs:
        j = rec.get("job") or {}
        st = str(j.get("state", "")).lower()
        if st == "claimed" or (st == "answered" and not j.get("paid")):
            out.append(rec.get("job_id"))
    return out


def recent_jobs(conf, n=30):
    nxt = int(smart(conf, {"next_job": {}})["next_job"])
    q = {"jobs": {"limit": n}}
    if nxt - n - 1 > 0:
        q["jobs"]["start_after"] = nxt - n - 1
    return smart(conf, q)["jobs"]


def drain(conf):
    end = time.time() + conf["drain_min"] * 60
    while True:
        try:
            left = unfinished(recent_jobs(conf))
        except Exception as e:
            log("сток", f"цепочка не ответила: {e}")
            left = ["?"]
        if not left:
            log("сток", "незакрытых заданий нет")
            return
        if time.time() > end:
            log("сток", f"не дождались: {left}. Взятые вернутся в очередь через "
                        "10 мин, неоплаченные — заказчику через час")
            return
        log("сток", f"ждём закрытия: {left}")
        time.sleep(20)


def node_down(conf, node):
    name = node["name"]
    inst_id = (load_state().get(name) or {}).get("instance")
    if not inst_id:
        log(name, "машины в записи нет")
        return
    inst = show(conf, inst_id)
    if inst is None:
        if conf.get("worker_lcd"):
            stop_worker_link(inst_id)
        log(name, f"машины {inst_id} уже нет")
        save_instance(name, None)
        return
    if inst.get("actual_status") == "running" and addr(inst, conf.get("relay_url")):
        ip, p22, _ = addr(inst, conf.get("relay_url"))
        try:
            code, out = ssh(ip, p22, WIPE, timeout=90)
            log(name, out[-40:] or f"ssh код {code}")
        except subprocess.TimeoutExpired:
            log(name, "ssh не ответил — ключ на машине мог остаться")
    destroy(conf, name, inst_id)
    save_instance(name, None)


def cmd_down(conf, no_drain):
    if not no_drain:
        drain(conf)
    threads = [threading.Thread(target=node_down, args=(conf, n)) for n in conf["nodes"]]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return 0


def cmd_status(conf):
    st = load_state()
    for n in conf["nodes"]:
        inst_id = (st.get(n["name"]) or {}).get("instance")
        inst = show(conf, inst_id) if inst_id else None
        if inst is None:
            print(f"{n['name']}: машины нет")
            continue
        a = addr(inst, conf.get("relay_url"))
        print(f"{n['name']}: {inst_id} {inst.get('actual_status')} "
              f"${inst.get('dph_total', 0):.3f}/ч {a[0] + ':' + str(a[1]) if a else ''}")
    try:
        left = unfinished(recent_jobs(conf))
        print("незакрытые задания:", left or "нет")
    except Exception as e:
        print("цепочка не ответила:", e)
    return 0


STAKE_SH = r"""set -eu
T={contract}
B={bartr}
N="--node {rpc}"; K="--keyring-backend test --home /root/.axmd"
A=$(axmd keys show node -a $K)
S=$(axmd q wasm contract-state smart $T "{{\"executor\":{{\"address\":\"$A\"}}}}" $N -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["data"]["stake"])')
if [ "$S" -ge {amount} ]; then echo "$A залог уже $S"; exit 0; fi
HOOK=$(printf '{{"deposit_stake":{{}}}}' | base64 -w0)
h=$(axmd tx wasm execute $B "{{\"send\":{{\"contract\":\"$T\",\"amount\":\"{amount}\",\"msg\":\"$HOOK\"}}}}" --from node $K $N --chain-id {chain_id} --gas auto --gas-adjustment 1.3 --gas-prices 0.0025uaxm -y -o json 2>&1 | grep '^{{' | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["txhash"])')
for i in $(seq 1 30); do R=$(axmd q tx $h $N -o json 2>/dev/null) && break; sleep 3; done
echo "$R" | python3 -c 'import json,sys;d=json.load(sys.stdin);print("код",d["code"],d.get("raw_log","")[:150])'
axmd q wasm contract-state smart $T "{{\"executor\":{{\"address\":\"$A\"}}}}" $N -o json | python3 -c 'import json,sys;d=json.load(sys.stdin)["data"];print(d["status"],"залог",d["stake"])'
"""


def cmd_stake(conf):
    st = load_state()
    sh = STAKE_SH.format(contract=conf["contract"], bartr=conf["bartr"],
                         rpc=conf.get("rpc", "https://api-chain.axiomechain.org"),
                         amount=int(conf.get("stake", 300000)),
                         chain_id=shlex.quote(chain_id(conf)))
    for n in conf["nodes"]:
        inst_id = (st.get(n["name"]) or {}).get("instance")
        inst = show(conf, inst_id) if inst_id else None
        if not inst or not addr(inst, conf.get("relay_url")):
            log(n["name"], "машина не запущена — сначала up")
            continue
        ip, p22, _ = addr(inst, conf.get("relay_url"))
        code, out = ssh(ip, p22, "bash -s", stdin=sh, timeout=240)
        log(n["name"], out[-300:])
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("what", choices=("up", "down", "status", "stake", "balance"))
    p.add_argument("--no-drain", action="store_true")
    a = p.parse_args(argv)
    conf = load_conf()
    log("vecher", a.what + (" --no-drain" if a.no_drain else ""))
    if a.what == "up":
        return cmd_up(conf)
    if a.what == "down":
        return cmd_down(conf, a.no_drain)
    if a.what == "stake":
        return cmd_stake(conf)
    if a.what == "balance":
        return cmd_balance(conf)
    return cmd_status(conf)


if __name__ == "__main__":
    sys.exit(main())
