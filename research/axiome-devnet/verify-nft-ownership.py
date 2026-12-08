#!/usr/bin/env python3
"""Exercise NFT ownership against the isolated Axiome Docker fixture."""

import http.server
import json
import re
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "protocol" / "daemon"))
import serve_bundles
import sign

fixture = runpy.run_path(str(Path(__file__).with_name("verify-nft-ica.py")))
ax, key, tx, event_value, docker = (fixture[name] for name in ("ax", "key", "tx", "event_value", "docker"))


def fixture_key(name):
    result = subprocess.run(
        ["docker", "exec", "-i", "vi-ica-nft-a", "axmd", "keys", "export", name,
         "--unsafe", "--unarmored-hex", "--keyring-backend", "test", "--home", "/data/axm-a"],
        input="y\n", text=True, capture_output=True, timeout=15,
    )
    candidates = re.findall(r"(?im)^\s*([0-9a-f]{64})\s*$", result.stdout + "\n" + result.stderr)
    if result.returncode or len(candidates) != 1:
        raise RuntimeError(f"cannot load the synthetic fixture key for {name}")
    private = bytes.fromhex(candidates[0])
    assert sign.address(sign.pubkey(private)) == key("a", name)
    return private


def main():
    for attempt in range(20):
        try:
            status = ax("a", "status", stderr=subprocess.DEVNULL)
            break
        except subprocess.CalledProcessError:
            if attempt == 19:
                raise
            time.sleep(1)
    assert status["node_info"]["network"] == "axm-a"
    worker_name = "ownership-worker"
    keys = json.loads(docker("exec", "vi-ica-nft-a", "axmd", "keys", "list", "--output", "json",
                             "--home", "/data/axm-a", "--keyring-backend", "test"))
    if not any(row["name"] == worker_name for row in keys):
        docker("exec", "vi-ica-nft-a", "axmd", "keys", "add", worker_name,
               "--home", "/data/axm-a", "--keyring-backend", "test", stderr=subprocess.DEVNULL)
    worker = key("a", worker_name)
    former, successor = (key("a", name) for name in ("alice", "ann"))
    secrets = {name: fixture_key(name) for name in ("alice", "ann", worker_name)}
    tx("a", "alice", "bank", "send", former, worker, "1000000uaxm")
    upload = tx("a", "alice", "wasm", "store", "/tmp/agent_ica.wasm")
    code = event_value(upload, "store_code", "code_id")
    created = tx("a", "alice", "wasm", "instantiate", code,
                 json.dumps({"registry": former, "daily_limit": "11000"}),
                 "--label", "nft-ownership-read-test", "--no-admin", "--amount", "7000uaxm")
    account = event_value(created, "instantiate", "_contract_address")

    def execute(sender, msg, reject=None):
        return tx("a", sender, "wasm", "execute", account, json.dumps(msg), reject=reject)

    def smart(query):
        return ax("a", "q", "wasm", "contract-state", "smart", account, json.dumps(query))["data"]

    def balance(address):
        coins = ax("a", "q", "bank", "balances", address)["balances"]
        return next((int(coin["amount"]) for coin in coins if coin["denom"] == "uaxm"), 0)

    class FixtureChain:
        @staticmethod
        def load_job(rest, registry, number):
            assert number == 22
            return {"client": account, "state": "settled", "executor": worker,
                    "answered_at": int(time.time())}

        @staticmethod
        def query_smart(rest, contract, query):
            assert contract == account
            return smart(query)

    execute("alice", {"set_runtime": {"address": worker, "expires_at": int(time.time()) + 600}})
    access = sign.Access("docker", former, FixtureChain(), ttl=0, agent_accounts=[account])
    bundle = b'{"answer":"ownership fixture"}'
    with tempfile.TemporaryDirectory() as directory:
        Path(directory, "22.json").write_bytes(bundle)
        handler = serve_bundles.make_handler(directory, access, retain=3600, log=lambda _: None)
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_port}/22.json"

            def read(name):
                private = secrets[name]
                request = urllib.request.Request(url, headers=sign.headers_for(private, url))
                try:
                    with urllib.request.urlopen(request, timeout=10) as response:
                        payload = sign.open_sealed(private, response.read())
                        return response.status, payload
                except urllib.error.HTTPError as error:
                    return error.code, None

            try:
                assert read("alice") == (200, bundle)
                assert read(worker_name) == (200, bundle)
                assert read("ann")[0] == 403
                assert balance(account) == 7000
                execute("alice", {"transfer_nft": {"recipient": successor, "token_id": "1"}})
                state = smart({"account": {}})
                assert state["owner"] == successor and state["runtime"] is None
                assert state["ownership_epoch"] == 1 and balance(account) == 7000
                assert read("ann") == (200, bundle)
                assert read("alice")[0] == read(worker_name)[0] == 403
                withdraw = {"withdraw": {"amount": "100"}}
                execute("alice", withdraw, reject="owner required")
                execute(worker_name, withdraw, reject="owner required")
                before = balance(successor)
                execute("ann", withdraw)
                assert balance(account) == 6900 and balance(successor) == before + 100
            finally:
                server.shutdown()
    print("NFT transfer verified: same encrypted history, budget moved under new ownership, old access revoked.")


if __name__ == "__main__":
    main()
