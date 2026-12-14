"""Resolve the agent name registry and redirect browsers over HTTPS."""
import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from urllib.parse import quote, urlsplit
from urllib.request import urlopen


LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PATH = re.compile(r"/[A-Za-z0-9/._~-]{0,511}")
# Имя: метка, или до трёх меток для доменной зоны (bot.agent.axm).
NAME = re.compile(LABEL.pattern + r"(?:\." + LABEL.pattern + r"){0,2}")
REQUEST = re.compile(r"/(n|v1/names)/([^/?#]+)")
MAX_RESPONSE = 16_384


def record_url(record):
    endpoint = record["endpoint"]
    host, path = endpoint["host"], endpoint["path"]
    labels = host.split(".")
    if (len(host) > 253 or len(labels) < 2
            or not any("a" <= letter <= "z" for letter in labels[-1])
            or not all(LABEL.fullmatch(label) for label in labels)):
        raise ValueError("invalid endpoint host")
    if not PATH.fullmatch(path) or path.startswith("//"):
        raise ValueError("invalid endpoint path")
    return f"https://{host}{path}"


def resolve(lcd, contract, name):
    message = json.dumps({"resolve": {"name": name}}, separators=(",", ":")).encode()
    query = quote(base64.b64encode(message).decode("ascii"), safe="")
    url = f"{lcd.rstrip('/')}/cosmwasm/wasm/v1/contract/{contract}/smart/{query}"
    with urlopen(url, timeout=5) as response:
        body = response.read(MAX_RESPONSE + 1)
    if len(body) > MAX_RESPONSE:
        raise ValueError("oversized registry response")
    record = json.loads(body)["data"]
    if record is None or record.get("endpoint") is None:
        return None
    owner = record["owner"]
    if not isinstance(owner, str) or not re.fullmatch(r"[a-z0-9]{1,128}", owner):
        raise ValueError("invalid owner")
    return {"name": name, "owner": owner, "url": record_url(record)}


def handler(lcd, contract):
    class ResolverHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.route()

        def do_HEAD(self):
            self.route()

        def route(self):
            match = REQUEST.fullmatch(self.path)
            if not match or len(match[2]) > 253 or not NAME.fullmatch(match[2]):
                return self.reply(404, {"error": "name not found"})
            try:
                record = resolve(lcd, contract, match[2])
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return self.reply(503, {"error": "registry unavailable"})
            if record is None:
                return self.reply(404, {"error": "name not found"})
            if match[1] == "n":
                return self.reply(302, location=record["url"])
            return self.reply(200, record)

        def reply(self, status, body=None, location=None):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(data)))
            if location is not None:
                self.send_header("Location", location)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.command != "HEAD" and data:
                self.wfile.write(data)

    return ResolverHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lcd", required=True, help="trusted read-only CosmWasm REST endpoint")
    parser.add_argument("--contract", required=True, help="name registry address")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    lcd = urlsplit(args.lcd)
    if lcd.scheme not in {"http", "https"} or not lcd.hostname or lcd.username is not None:
        parser.error("--lcd must be an HTTP(S) URL without credentials")
    if lcd.query or lcd.fragment:
        parser.error("--lcd must not contain a query or fragment")
    if not re.fullmatch(r"[a-z0-9]{1,128}", args.contract):
        parser.error("--contract must be a lowercase bech32 address")
    with ThreadingHTTPServer((args.bind, args.port), handler(args.lcd, args.contract)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
