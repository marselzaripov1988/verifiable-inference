"""Verify ownership and browser redirects on an isolated Axiome v2.2.1 node."""
import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time


NODE = "vi-name-v221"
CHAIN = "axm-a"
NETWORK = "vi-name-official"
RESOLVER = "vi-name-resolver"
GATEWAY = "vi-name-caddy"
GATEWAY_HOST = "names.agents.test"
AGENT_HOST = "agent.agents.test"


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, **kwargs).strip()


def ax(*args, **kwargs):
    return json.loads(docker("exec", NODE, "axmd", *args, "--home", f"/data/{CHAIN}",
                             "--node", f"tcp://{CHAIN}:26657", "-o", "json", **kwargs))


def tx(sender, *args, reject=None):
    pending = ax("tx", *args, "--from", sender, "--keyring-backend", "test",
                 "--chain-id", CHAIN, "--gas", "4000000", "-y")
    assert pending["code"] == 0, pending
    deadline = time.monotonic() + 30
    while True:
        try:
            result = ax("q", "tx", pending["txhash"], stderr=subprocess.DEVNULL)
            break
        except subprocess.CalledProcessError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
    if reject is None:
        assert result["code"] == 0, result["raw_log"]
    else:
        assert result["code"] != 0 and reject in result["raw_log"], result["raw_log"]
    print(f"{sender} {args[:2]} height={result['height']} hash={result['txhash']}", flush=True)
    return result


def event_value(tx_result, kind, field):
    return next(
        attr["value"]
        for event in tx_result["events"] if event["type"] == kind
        for attr in event["attributes"] if attr["key"] == field
    )


def key(name):
    return docker("exec", NODE, "axmd", "keys", "show", name, "-a",
                  "--home", f"/data/{CHAIN}", "--keyring-backend", "test")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wasm", type=Path, help="name_service.wasm built for wasm32-unknown-unknown")
    wasm = parser.parse_args().wasm.resolve(strict=True)
    sources = Path(__file__).resolve().parent
    version = docker("exec", NODE, "axmd", "version")
    assert version == "v2.2.1", version
    docker("cp", str(wasm), f"{NODE}:/tmp/name_service.wasm")
    upload = tx("alice", "wasm", "store", "/tmp/name_service.wasm")
    code = event_value(upload, "store_code", "code_id")
    init = tx("alice", "wasm", "instantiate", code, "{}", "--label", "local-name-service", "--no-admin")
    contract = event_value(init, "instantiate", "_contract_address")
    print(f"Registry {contract}", flush=True)
    docker("run", "-d", "--rm", "--name", RESOLVER, "--network", f"container:{NODE}", "--mount",
           f"type=bind,source={sources / 'resolver.py'},target=/resolver.py,readonly",
           "python:3.12-slim", "python", "/resolver.py", "--lcd", "http://127.0.0.1:1317",
           "--contract", contract, "--bind", "0.0.0.0", "--port", "18080")
    try:
        with TemporaryDirectory(prefix="vi-name-test-") as directory:
            fixture = Path(directory)
            (fixture / "Caddyfile").write_text(
                "import /gateway/Caddyfile\n"
                f"{AGENT_HOST} {{\n"
                "    tls internal\n"
                "    respond /vi-agent/v1 \"agent v1\" 200\n"
                "    respond /vi-agent/v2 \"agent v2\" 200\n"
                "}\n",
                encoding="utf-8",
            )
            gateway_site = (sources / "Caddyfile").read_text(encoding="utf-8")
            # Use a private test CA for the two fixture hostnames.
            site_header = "{$AGENT_HOST} {"
            (fixture / "gateway.Caddyfile").write_text(
                gateway_site.replace(site_header, site_header + "\n\ttls internal", 1),
                encoding="utf-8",
            )
            docker("run", "-d", "--rm", "--name", GATEWAY, "--network", NETWORK, "--mount",
                   f"type=bind,source={fixture / 'Caddyfile'},target=/etc/caddy/Caddyfile,readonly",
                   "--mount", f"type=bind,source={fixture / 'gateway.Caddyfile'},target=/gateway/Caddyfile,readonly",
                   "-e", f"AGENT_HOST={GATEWAY_HOST}", "-e", f"NAME_RESOLVER={CHAIN}:18080",
                   "-e", f"AGENT_API={CHAIN}:18080", "caddy:2.10.2-alpine")
            try:
                assert_lifecycle(fixture, contract)
            finally:
                subprocess.run(["docker", "stop", GATEWAY], stdout=subprocess.DEVNULL, check=True)
    finally:
        subprocess.run(["docker", "stop", RESOLVER], stdout=subprocess.DEVNULL, check=True)


def assert_lifecycle(fixture, contract):
    root = fixture / "root.crt"
    deadline = time.monotonic() + 15
    while not root.exists():
        try:
            docker("cp", f"{GATEWAY}:/data/caddy/pki/authorities/local/root.crt", str(root),
                   stderr=subprocess.DEVNULL)
        except subprocess.CalledProcessError:
            if time.monotonic() >= deadline:
                raise RuntimeError(docker("logs", GATEWAY, stderr=subprocess.STDOUT))
            time.sleep(0.5)
    address = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", GATEWAY)

    def request(path):
        script = """
import json, ssl, sys
from urllib.error import HTTPError
from urllib.request import urlopen
try:
    response = urlopen(sys.argv[1], context=ssl.create_default_context(cafile='/root.crt'), timeout=10)
except HTTPError as error:
    response = error
with response:
    print(json.dumps([response.status, response.url, response.read().decode(), response.headers['Cache-Control']]))
"""
        return json.loads(docker(
            "run", "--rm", "--network", NETWORK, "--add-host", f"{GATEWAY_HOST}:{address}",
            "--add-host", f"{AGENT_HOST}:{address}",
            "--mount", f"type=bind,source={root},target=/root.crt,readonly",
            "python:3.12-slim", "python", "-c", script, f"https://{GATEWAY_HOST}{path}",
        ))

    def execute(sender, action, details, reject=None):
        return tx(sender, "wasm", "execute", contract, json.dumps({action: details}), reject=reject)

    record_path = "/v1/names/demo"
    assert request(record_path)[0] == 404
    initial = {"name": "demo", "endpoint": {"host": AGENT_HOST, "path": "/vi-agent/v1"}}
    execute("alice", "register", initial)
    execute("ann", "register", initial, reject="name already registered")
    status, url, body, _ = request("/n/demo")
    assert (status, url, body) == (200, f"https://{AGENT_HOST}/vi-agent/v1", "agent v1")
    assert json.loads(request(record_path)[2])["owner"] == key("alice")

    recipient = key("ann")
    execute("alice", "transfer", {"name": "demo", "recipient": recipient})
    _, _, body, cache = request(record_path)
    assert json.loads(body) == {
        "name": "demo", "owner": recipient, "url": f"https://{AGENT_HOST}/vi-agent/v1",
    }
    assert cache == "no-store"
    changed = {"name": "demo", "endpoint": {"host": AGENT_HOST, "path": "/vi-agent/v2"}}
    execute("alice", "update", changed, reject="name owner required")
    execute("ann", "update", changed)
    status, url, body, _ = request("/n/demo")
    assert (status, url, body) == (200, f"https://{AGENT_HOST}/vi-agent/v2", "agent v2")
    print("Registry, HTTPS redirects and ownership transfer verified", flush=True)


if __name__ == "__main__":
    main()
