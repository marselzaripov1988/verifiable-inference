#!/usr/bin/env python3
"""Attest a short-lived TLS identity and run the inference API over mutual TLS."""

import argparse
import base64
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import secrets
import re
import ssl
import subprocess
import time
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import proxy
import tee_snp


SETTING_NAMES = {
    "CONTRACT", "REST", "PROMPT_URI", "PRICE", "MAX_SPEND_DAY",
    "API_HOST", "API_PORT", "PROMPT_PORT", "WAIT_TIMEOUT", "OPEN_TIMEOUT",
    "GAS_PRICES", "MODE",
    "PRICE_BARTR", "MAX_SPEND_DAY_BARTR", "AUTO_BUY", "BUY_REQUESTS",
    "MAX_BUY_AXM_DAY", "BUY_SLIPPAGE_BPS", "GAS_RESERVE",
    "HISTORY_CLIENT_SHA256",
}


def load_settings(path):
    settings = {}
    for line in path.read_text(encoding="ascii").splitlines():
        name, separator, value = line.partition("=")
        if not separator or name not in SETTING_NAMES or name in settings or not value:
            raise ValueError(f"invalid or duplicate runtime setting: {name}")
        settings[name] = value
    for required in ("CONTRACT", "REST", "PROMPT_URI", "API_HOST", "MAX_SPEND_DAY"):
        if required not in settings:
            raise ValueError(f"missing runtime setting: {required}")
    ip = ipaddress.IPv4Address(settings["API_HOST"])
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError("API_HOST must be an IPv4 address assigned to the guest")
    for name in ("REST", "PROMPT_URI"):
        url = urlsplit(settings[name])
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment):
            raise ValueError(f"{name} must be a public HTTPS URL with no credentials, query, or fragment")
    if "HISTORY_CLIENT_SHA256" in settings:
        tee_snp.fixed_hex(settings["HISTORY_CLIENT_SHA256"], 32, "history client fingerprint")
    return settings


def create_certificate(bind_ip, cert, key):
    subprocess.run([
        "/usr/bin/openssl", "req", "-x509", "-newkey", "ed25519",
        "-keyout", str(key), "-out", str(cert), "-nodes", "-days", "7",
        "-subj", f"/CN={bind_ip}", "-addext", f"subjectAltName=IP:{bind_ip}",
        "-addext", "extendedKeyUsage=serverAuth",
    ], check=True, timeout=30)
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))).hexdigest()


class TLSServer(http.server.ThreadingHTTPServer):
    def __init__(self, address, handler, context):
        self.context = context
        super().__init__(address, handler)

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(10)
            secured = self.context.wrap_socket(request, server_side=True)
        except OSError:
            self.shutdown_request(request)
            return
        secured.settimeout(30)
        super().process_request_thread(secured, client_address)


def server_context(cert, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(cert, key)
    return context


def import_history(agent, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("expected 1 to 100 completed jobs")
    imported = []
    for row in rows:
        number, answer = row["job_id"], row["answer"]
        timestamp, txhash = row["created"], row["txhash"]
        if (type(number) is not int or not 0 < number < 2**63
                or not isinstance(answer, str) or not answer
                or type(timestamp) not in (int, float) or not 0 < timestamp <= agent.now()
                or not isinstance(txhash, str) or not re.fullmatch(r"[0-9A-Fa-f]{64}", txhash)):
            raise ValueError("invalid history entry")
        job = agent.chain.job_or_none(agent.cfg.rest, agent.cfg.contract, number)
        if (not job or job["client"] != agent.agent_account or job["state"] != "settled"
                or job["guilty"] is not False or agent.chain.text_hash(answer) != job["answer_hash"]):
            raise ValueError(f"job {number} does not match the confirmed result on-chain")
        imported.append((number, job["prompt_hash"], timestamp,
                         time.strftime("%Y-%m-%d", time.gmtime(timestamp)),
                         int(job["price"]) + int(job["fee_total"]), txhash,
                         job["executor"], answer))
    with agent.store.lock, agent.store.db:
        result = agent.store.db.executemany(
            "INSERT OR IGNORE INTO jobs(job_id,prompt_hash,created,day,total,txhash,"
            "executor,answer,state,done,guilty) VALUES(?,?,?,?,?,?,?,?,'settled',1,'0')", imported,
        )
        return result.rowcount


def make_server(agent, cert, key, owner_ca, evidence_dir, history_client=None):
    base = proxy.make_handler(agent, client_authenticated=True)

    class Handler(base):
        def do_POST(self):
            if self.path != "/owner/import-history" or history_client is None:
                return super().do_POST()
            peer = self.connection.getpeercert(binary_form=True)
            if not peer or not hmac.compare_digest(hashlib.sha256(peer).hexdigest(), history_client):
                return self._error(403, "history migration certificate required")
            try:
                count = import_history(agent, self._json()["jobs"])
            except (KeyError, TypeError, ValueError, proxy.BadRequest) as exc:
                return self._error(400, str(exc))
            except proxy.chain.ChainUnavailable:
                return self._error(503, "cannot verify jobs against the registry")
            return self._send(200, {"imported": count})

        def do_GET(self):
            if self.path == "/attestation":
                self._send(200, {
                    "report": base64.b64encode((evidence_dir / "report.bin").read_bytes()).decode("ascii"),
                    "public_key": (evidence_dir / "public_key.hex").read_text(encoding="ascii").strip(),
                })
                return
            super().do_GET()

    context = server_context(cert, key)
    context.load_verify_locations(cafile=owner_ca)
    context.verify_mode = ssl.CERT_REQUIRED
    return TLSServer((agent.cfg.api_host, agent.cfg.api_port), Handler, context)


def make_prompt_server(address, handler, *, context, health_path, account):
    body = json.dumps({"ok": True, "agent": account}).encode("ascii")

    class Handler(handler):
        def do_GET(self):
            if self.path != health_path:
                return super().do_GET()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return TLSServer(address, Handler, context)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--chain-id", default=os.environ.get("CHAIN_ID", "axiome-3"))
    parser.add_argument("--epoch", required=True, type=int)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--owner-ca", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()

    settings = load_settings(args.settings)
    os.umask(0o077)
    runtime = Path("/run/vi-agent")
    runtime.mkdir(mode=0o700)
    state = args.state_dir or runtime
    if args.state_dir and not state.is_mount():
        raise ValueError("persistent runtime state must be a mounted filesystem")
    cert, key = runtime / "server.pem", runtime / "server.key"
    args.key_file = state / "runtime.key"
    args.output = runtime / "evidence"
    args.tls_cert_sha256 = create_certificate(settings["API_HOST"], cert, key)
    if not args.key_file.exists() and (state / "agent.sqlite").exists():
        raise ValueError("runtime key missing from an existing agent database")
    tee_snp.attest(args, reuse_key=args.key_file.exists())

    os.environ.update(settings, CHAIN_ID=args.chain_id, AGENT_ACCOUNT=args.account,
                      SIGN_KEY=str(args.key_file), API_TOKEN=secrets.token_urlsafe(32),
                      SIGNER="python", DB=str(state / "agent.sqlite"),
                      PROMPTS_DIR=str(state / "prompts"))
    prompt_server = partial(
        make_prompt_server, context=server_context(cert, key), account=args.account,
        health_path=urlsplit(settings["PROMPT_URI"]).path.rstrip("/") + "/healthz",
    )
    proxy.main(lambda agent: make_server(agent, cert, key, args.owner_ca, args.output,
                                         settings.get("HISTORY_CLIENT_SHA256")),
               prompt_server_factory=prompt_server)


if __name__ == "__main__":
    main()
