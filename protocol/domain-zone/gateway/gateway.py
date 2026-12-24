#!/usr/bin/env python3
"""Web2-шлюз зоны .axm: https://spot.axm.<BASE> открывается в любом браузере.

Имя берётся из заголовка Host: `spot.axm.artery-testnet.online` → `spot.axm`,
`bot1.spot.axm.artery-testnet.online` → `bot1.spot.axm`. Записи читаются из
контракта зоны через LCD (`resolve`) и кешируются на --ttl секунд.

Что отдаётся, по порядку:
  1. текстовая запись `ipfs` (CID) — статика из IPFS через --ipfs-gateway,
     с этого же адреса;
  2. текстовая запись `redirect` (https://…) — 302 на этот адрес;
  3. `endpoint` — 302 на https://host/path из записи.
Чужие сайты по `endpoint` не проксируются, а перенаправляются: иначе они
отдавались бы с нашего домена и под нашим сертификатом.

Для Caddy с выпуском сертификатов по требованию есть GET /ask?domain=…:
200, только если имя действует и у него есть что отдать. Так сертификаты не
выпускаются на случайные поддомены.

Запуск:
  python gateway.py --lcd https://axm-lcd.trickle.pro \
      --contract axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2 \
      --base artery-testnet.online
"""

import argparse
import base64
import html
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
LABEL_RE = re.compile(LABEL)
PATH_RE = re.compile(r"/[A-Za-z0-9/._~-]{0,511}")
# CIDv0 (Qm…, base58) и CIDv1 в base32 (b…) — то, что отдают Kubo и шлюзы.
CID_RE = re.compile(r"Qm[1-9A-HJ-NP-Za-km-z]{44}|b[a-z2-7]{58,}")
MAX_RECORD = 16_384
MAX_IPFS = 32 * 1024 * 1024
IPFS_PASS = ("Content-Type", "Content-Length", "ETag", "Last-Modified", "Cache-Control")


def https_url(url):
    """Адрес из записи `redirect`: только https://домен/… без логина и порта."""
    u = urlsplit(url or "")
    host = (u.hostname or "").lower()
    labels = host.split(".")
    if (u.scheme != "https" or u.username or u.password or u.port
            or len(host) > 253 or len(labels) < 2
            or not all(LABEL_RE.fullmatch(x) for x in labels)
            or not any(c.isalpha() for c in labels[-1])
            or any(c in url for c in "\r\n\\ <>\"'")):
        return None
    return url


def endpoint_url(endpoint):
    if not isinstance(endpoint, dict):
        return None
    host, path = endpoint.get("host", ""), endpoint.get("path", "")
    if not PATH_RE.fullmatch(path or "") or path.startswith("//"):
        return None
    return https_url(f"https://{host}{path}")


def target(record):
    """Что отдавать по записи: ("ipfs", cid) / ("redirect", url) / None."""
    if not record:
        return None
    texts = record.get("texts") or {}
    cid = texts.get("ipfs", "")
    if CID_RE.fullmatch(cid):
        return ("ipfs", cid)
    url = https_url(texts.get("redirect", "")) or endpoint_url(record.get("endpoint"))
    return ("redirect", url) if url else None


class Registry:
    """Чтение `resolve` из контракта зоны с кешем на ttl секунд."""

    def __init__(self, lcd, contract, ttl=120, fetch=None):
        self.lcd, self.contract, self.ttl = lcd.rstrip("/"), contract, ttl
        self.fetch = fetch or self._fetch
        self.cache, self.lock = {}, threading.Lock()

    def _fetch(self, name):
        msg = json.dumps({"resolve": {"name": name}}, separators=(",", ":")).encode()
        q = quote(base64.b64encode(msg).decode(), safe="")
        url = f"{self.lcd}/cosmwasm/wasm/v1/contract/{self.contract}/smart/{q}"
        try:
            with urlopen(url, timeout=5) as r:
                body = r.read(MAX_RECORD + 1)
        except HTTPError as e:
            # Неверное имя контракт отвергает ошибкой: для шлюза это «нет имени».
            if 400 <= e.code < 600 and b"invalid name" in e.read(4096):
                return None
            raise
        if len(body) > MAX_RECORD:
            raise ValueError("слишком большой ответ реестра")
        return json.loads(body)["data"]

    def resolve(self, name):
        now = time.monotonic()
        with self.lock:
            hit = self.cache.get(name)
            if hit and now - hit[0] < self.ttl:
                return hit[1]
        record = self.fetch(name)
        with self.lock:
            if len(self.cache) > 10_000:
                self.cache.clear()
            self.cache[name] = (now, record)
        return record


def name_from_host(host, base, zone="axm"):
    """`bot1.spot.axm.<base>` → `bot1.spot.axm`; чужой хост → None."""
    host = (host or "").split(":")[0].strip().lower().rstrip(".")
    suffix = f".{zone}.{base}"
    if not host.endswith(suffix):
        return None
    labels = host[:-len(suffix)].split(".")
    if not 1 <= len(labels) <= 2 or not all(LABEL_RE.fullmatch(x) for x in labels):
        return None
    if any(x[2:4] == "--" for x in labels):
        return None
    return ".".join(labels) + "." + zone


PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title><body style="font:16px/1.5 system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px">
<h1 style="font-size:22px">{title}</h1><p>{text}</p></body>"""


def handler(registry, base, ipfs_gateway, zone="axm"):
    class Gateway(BaseHTTPRequestHandler):
        server_version = "axm-gateway"
        sys_version = ""

        def do_GET(self):
            self.route()

        def do_HEAD(self):
            self.route()

        def route(self):
            path = self.path.split("?", 1)[0]
            if path == "/ask":
                return self.ask()
            name = name_from_host(self.headers.get("Host"), base, zone)
            if name is None:
                return self.page(404, "Нет такого адреса",
                                 f"Имена зоны .{zone} открываются по адресам вида "
                                 f"имя.{zone}.{html.escape(base)}.")
            try:
                t = target(registry.resolve(name))
            except Exception:  # noqa: BLE001 — любой сбой чтения = реестр недоступен
                return self.page(503, "Реестр недоступен", "Попробуйте через минуту.")
            if t is None:
                return self.page(404, f"{html.escape(name)} не настроено",
                                 "Имя свободно, истекло или у него нет адреса сайта.")
            if t[0] == "redirect":
                return self.reply(302, location=t[1])
            return self.ipfs(t[1], path)

        def ask(self):
            q = dict(p.split("=", 1) for p in self.path.split("?", 1)[-1].split("&") if "=" in p)
            name = name_from_host(q.get("domain"), base, zone)
            try:
                ok = name is not None and target(registry.resolve(name)) is not None
            except Exception:  # noqa: BLE001
                ok = False
            self.reply(200 if ok else 404)

        def ipfs(self, cid, path):
            if ".." in path or not PATH_RE.fullmatch(path):
                return self.page(400, "Неверный путь", "")
            url = f"{ipfs_gateway.rstrip('/')}/ipfs/{cid}{path}"
            try:
                with urlopen(Request(url, method=self.command), timeout=20) as r:
                    data = r.read(MAX_IPFS + 1) if self.command == "GET" else b""
                    if len(data) > MAX_IPFS:
                        return self.page(502, "Файл слишком большой", "")
                    headers = {k: r.headers[k] for k in IPFS_PASS if r.headers.get(k)}
                    return self.reply(r.status, data, headers=headers)
            except HTTPError as e:
                return self.page(404 if e.code == 404 else 502,
                                 "Нет такого файла" if e.code == 404 else "IPFS не ответил", "")
            except OSError:
                return self.page(502, "IPFS не ответил", "Попробуйте через минуту.")

        def page(self, status, title, text):
            body = PAGE.format(title=title, text=text).encode()
            self.reply(status, body, headers={"Content-Type": "text/html; charset=utf-8"})

        def reply(self, status, body=b"", location=None, headers=None):
            self.send_response(status)
            for k, v in (headers or {}).items():
                if k != "Content-Length":
                    self.send_header(k, v)
            if location:
                self.send_header("Location", location)
                self.send_header("Cache-Control", "public, max-age=60")
            elif "Cache-Control" not in (headers or {}):
                self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    return Gateway


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lcd", required=True)
    ap.add_argument("--contract", required=True, help="адрес контракта зоны")
    ap.add_argument("--base", required=True, help="домен шлюза, например artery-testnet.online")
    ap.add_argument("--zone", default="axm")
    ap.add_argument("--ipfs-gateway", default="http://127.0.0.1:8080",
                    help="шлюз IPFS: локальный Kubo или публичный")
    ap.add_argument("--ttl", type=int, default=120, help="кеш записей, секунд")
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    a = ap.parse_args()
    if not re.fullmatch(r"[a-z0-9]{1,128}", a.contract):
        ap.error("--contract: адрес bech32 строчными")
    if not all(LABEL_RE.fullmatch(x) for x in a.base.split(".")):
        ap.error("--base: доменное имя")
    registry = Registry(a.lcd, a.contract, a.ttl)
    with ThreadingHTTPServer((a.bind, a.port), handler(registry, a.base, a.ipfs_gateway, a.zone)) as srv:
        print(f"шлюз *.{a.zone}.{a.base} → http://{a.bind}:{a.port}", flush=True)
        srv.serve_forever()


if __name__ == "__main__":
    main()
