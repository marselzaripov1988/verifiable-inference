#!/usr/bin/env python3
"""Шлюз зоны .axm на подставном реестре и подставном IPFS, через настоящий HTTP.

Запуск:  python protocol/domain-zone/gateway/test_gateway.py
"""
import http.client
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gateway  # noqa: E402

BASE = "artery-testnet.online"
CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
RECORDS = {
    "spot.axm": {"name": "spot.axm", "owner": "axm1o", "address": "axm1o",
                 "endpoint": {"host": "cubikrublikbot.ru", "path": "/spot/cabinet.html"},
                 "texts": {}, "expires": "1"},
    "bot1.spot.axm": {"endpoint": None, "texts": {"redirect": "https://t.me/cubik_bot"}},
    "site.axm": {"endpoint": {"host": "a.example.org", "path": "/"}, "texts": {"ipfs": CID}},
    "empty.axm": {"endpoint": None, "texts": {}},
    "evil.axm": {"endpoint": None, "texts": {"redirect": "javascript:alert(1)"}},
}
FAILS, calls = [], []


def ok(cond, what):
    print(("ок   " if cond else "ПРОВАЛ ") + what)
    if not cond:
        FAILS.append(what)


def fetch(name):
    calls.append(name)
    if name == "down.axm":
        raise OSError("lcd down")
    return RECORDS.get(name)


class Ipfs(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == f"/ipfs/{CID}/":
            body = b"<h1>ipfs site</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Set-Cookie", "x=1")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, *a):
        pass


def serve(h):
    s = ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def main():
    ok(gateway.name_from_host("spot.axm." + BASE, BASE) == "spot.axm", "имя из Host")
    ok(gateway.name_from_host("Bot1.Spot.axm." + BASE + ":443", BASE) == "bot1.spot.axm",
       "поддомен, регистр и порт в Host")
    for bad in ("axm." + BASE, "a.b.c.axm." + BASE, "spot.axm.evil.com", "xn--d1a.axm." + BASE,
                "-x.axm." + BASE, "spot.axm." + BASE + ".evil.com", ""):
        ok(gateway.name_from_host(bad, BASE) is None, f"чужой или неверный Host {bad!r}")

    ipfs = serve(Ipfs)
    reg = gateway.Registry("lcd", "zone", ttl=60, fetch=fetch)
    gw = serve(gateway.handler(reg, BASE, f"http://127.0.0.1:{ipfs.server_address[1]}"))

    def get(host, path="/"):
        c = http.client.HTTPConnection("127.0.0.1", gw.server_address[1], timeout=10)
        c.request("GET", path, headers={"Host": host})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()

    s, h, _ = get("spot.axm." + BASE)
    ok(s == 302 and h["Location"] == "https://cubikrublikbot.ru/spot/cabinet.html",
       "spot.axm → 302 на endpoint")
    s, h, _ = get("bot1.spot.axm." + BASE)
    ok(s == 302 and h["Location"] == "https://t.me/cubik_bot", "redirect из текстовой записи")
    s, h, b = get("site.axm." + BASE)
    ok(s == 200 and b == b"<h1>ipfs site</h1>" and "Set-Cookie" not in h,
       "ipfs важнее endpoint, отдаётся с этого адреса, без Set-Cookie")
    s, _, _ = get("site.axm." + BASE, "/nope")
    ok(s == 404, "нет файла в IPFS — 404")
    s, _, _ = get("site.axm." + BASE, "/../../etc/passwd")
    ok(s == 400, "выход из каталога CID отвергнут")
    for name in ("empty", "evil", "free"):
        s, _, _ = get(f"{name}.axm." + BASE)
        ok(s == 404, f"{name}.axm — 404 (нет адреса, javascript:, свободно)")
    s, _, _ = get("down.axm." + BASE)
    ok(s == 503, "LCD не ответил — 503")
    s, _, _ = get("spot.axm.evil.com")
    ok(s == 404, "чужой домен — 404")

    n = calls.count("spot.axm")
    get("spot.axm." + BASE)
    ok(calls.count("spot.axm") == n, "повтор берётся из кеша")

    for dom, want in (("spot.axm." + BASE, 200), ("bot1.spot.axm." + BASE, 200),
                      ("free.axm." + BASE, 404), ("empty.axm." + BASE, 404),
                      ("down.axm." + BASE, 404), ("evil.com", 404)):
        s, _, _ = get("x", f"/ask?domain={dom}")
        ok(s == want, f"/ask {dom} → {want}")

    gw.shutdown()
    ipfs.shutdown()
    if FAILS:
        print(f"\nпровалов: {len(FAILS)}")
        return 1
    print("\nшлюз ведёт себя как задумано")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
