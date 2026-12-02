"""Verify name updates while one of four test validators is offline."""
import json
import subprocess
import time


CHAIN = "axm-name-quorum"
NODES = [f"vi-name-q-v{i}" for i in range(1, 5)]
SIGNER = NODES[0]


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, **kwargs).strip()


def rpc(node, path):
    output = docker("exec", node, "curl", "-fsS", f"http://127.0.0.1:26657/{path}",
                    stderr=subprocess.PIPE)
    return json.loads(output)["result"]


def height(node):
    return int(rpc(node, "abci_info")["response"]["last_block_height"])


def wait_for(check, description, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except subprocess.CalledProcessError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"Timed out: {description}")


def ax(node, *args):
    index = node[-1]
    home = f"/data/{CHAIN}" if index == "1" else f"/data/v{index}"
    return json.loads(docker("exec", node, "axmd", *args, "--home", home,
                             "--node", "tcp://127.0.0.1:26657", "-o", "json",
                             stderr=subprocess.PIPE))


def tx(*args):
    pending = ax(SIGNER, "tx", *args, "--from", "alice", "--keyring-backend", "test",
                 "--chain-id", CHAIN, "--gas", "4000000", "-y")
    assert pending["code"] == 0, pending
    result = wait_for(lambda: ax(SIGNER, "q", "tx", pending["txhash"]), str(args[:2]))
    assert result["code"] == 0, result["raw_log"]
    return result


def event_value(tx_result, kind, field):
    return next(
        attr["value"]
        for event in tx_result["events"] if event["type"] == kind
        for attr in event["attributes"] if attr["key"] == field
    )


def read_name(node, contract, committed):
    return ax(node, "q", "wasm", "contract-state", "smart", contract,
              '{"resolve":{"name":"demo"}}', "--height", str(committed))["data"]


def main():
    wait_for(lambda: all(height(node) >= 2 for node in NODES), "initial consensus")
    statuses = [rpc(node, "status") for node in NODES]
    assert all(status["node_info"]["network"] == CHAIN for status in statuses)
    validators = {
        validator["address"]: int(validator["voting_power"])
        for validator in rpc(SIGNER, "validators")["validators"]
    }
    active = {status["validator_info"]["address"] for status in statuses[:3]}
    assert set(validators) == {status["validator_info"]["address"] for status in statuses}
    assert len(validators) == 4 and len(set(validators.values())) == 1, validators
    print(f"Four validators with voting power {next(iter(validators.values()))} each", flush=True)

    upload = tx("wasm", "store", "/tmp/name_service.wasm")
    code = event_value(upload, "store_code", "code_id")
    deployed = tx("wasm", "instantiate", code, "{}", "--label", "local-name-quorum", "--no-admin")
    contract = event_value(deployed, "instantiate", "_contract_address")
    endpoint = {"host": "agent.example.org", "path": "/v1"}
    registered = tx("wasm", "execute", contract, json.dumps({
        "register": {"name": "demo", "endpoint": endpoint},
    }))
    reference = read_name(SIGNER, contract, int(registered["height"]))
    assert reference["endpoint"] == endpoint

    stopped = []
    try:
        docker("stop", NODES[3])
        stopped.append(NODES[3])
        assert docker("inspect", "-f", "{{.State.Running}}", NODES[3]) == "false"
        changed = {**endpoint, "path": "/v2"}
        updated = tx("wasm", "execute", contract, json.dumps({
            "update": {"name": "demo", "endpoint": changed},
        }))
        committed = int(updated["height"])
        wait_for(lambda: all(height(node) >= committed + 1 for node in NODES[:3]),
                 "three active validators commit the update")
        proofs = [rpc(node, f"commit?height={committed}") for node in NODES[:3]]
        signatures = proofs[0]["signed_header"]["commit"]["signatures"]
        signers = {
            entry["validator_address"] for entry in signatures if entry["block_id_flag"] == 2
        }
        assert signers == active, signatures
        assert sum(validators[signer] for signer in signers) * 3 > sum(validators.values()) * 2
        expected = {**reference, "endpoint": changed}
        assert all(read_name(node, contract, committed) == expected for node in NODES[:3])
        blocks = [rpc(node, f"block?height={committed + 1}") for node in NODES[:3]]
        hashes = {(row["block_id"]["hash"], row["block"]["header"]["app_hash"]) for row in blocks}
        assert len(hashes) == 1, hashes
        print(f"Update {updated['txhash']} committed at {committed} with three signatures", flush=True)

        docker("stop", NODES[2])
        stopped.append(NODES[2])
        time.sleep(3)
        stalled = height(SIGNER)
        time.sleep(5)
        assert height(SIGNER) == stalled, "two of four validators advanced without quorum"
        print(f"Two of four validators stalled at height {stalled}", flush=True)
    finally:
        if stopped:
            docker("start", *stopped)

    wait_for(lambda: all(height(node) > stalled for node in NODES), "all validators recover")
    assert all(read_name(node, contract, committed) == expected for node in NODES)
    print("All four validators recovered and returned the committed name update.", flush=True)


if __name__ == "__main__":
    main()
