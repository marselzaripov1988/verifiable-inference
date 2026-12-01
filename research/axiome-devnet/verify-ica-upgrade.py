"""Rehearse the ICA upgrade on a dedicated v2.2.1 Docker chain."""
import argparse
import json
from pathlib import Path
import subprocess
import time


OLD = "vi-ica-upgrade-release"
NEW = "vi-ica-upgrade-candidate"
NETWORK = "vi-ica-upgrade"
VOLUME = "vi_ica_upgrade_release_data"
HOME = "/data/axm-up"
CHAIN = "axm-up"
UPGRADE = "v2.3.0-ibc"


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, **kwargs).strip()


def ax(container, *args, **kwargs):
    return json.loads(docker("exec", container, "axmd", *args, "--home", HOME,
                             "--node", "tcp://localhost:26657", "-o", "json", **kwargs))


def height(container):
    status = json.loads(docker("exec", container, "axmd", "status",
                               "--node", "tcp://localhost:26657", stderr=subprocess.DEVNULL))
    assert status["node_info"]["network"] == CHAIN, status["node_info"]
    return int(status["sync_info"]["latest_block_height"])


def tx(container, sender, *args, reject=None):
    result = ax(container, "tx", *args, "--from", sender, "--keyring-backend", "test",
                "--chain-id", CHAIN, "--gas", "4000000", "-y")
    assert result["code"] == 0, result
    deadline = time.monotonic() + 30
    while True:
        try:
            confirmed = ax(container, "q", "tx", result["txhash"], stderr=subprocess.DEVNULL)
            break
        except subprocess.CalledProcessError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
    if reject is None:
        assert confirmed["code"] == 0, confirmed["raw_log"]
    else:
        assert confirmed["code"] != 0 and reject in confirmed["raw_log"], confirmed["raw_log"]
    print(f"{container} {args[:2]} height={confirmed['height']} hash={confirmed['txhash']}",
          flush=True)
    return confirmed


def event_value(tx_result, kind, field):
    return next(
        attr["value"]
        for event in tx_result["events"] if event["type"] == kind
        for attr in event["attributes"] if attr["key"] == field
    )


def address(name):
    return docker("exec", OLD, "axmd", "keys", "show", name,
                  "-a", "--home", HOME, "--keyring-backend", "test")


def smart(container, contract, query):
    return ax(container, "q", "wasm", "contract-state", "smart", contract,
              json.dumps(query))["data"]


def snapshot(container, contract, holder):
    return {
        "wasm_contract": ax(container, "q", "wasm", "contract", contract),
        "account": smart(container, contract, {"account": {}}),
        "owner": smart(container, contract, {"owner_of": {"token_id": "1"}}),
        "treasury": ax(container, "q", "bank", "balances", contract)["balances"],
        "wallet": ax(container, "q", "bank", "balances", holder)["balances"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path, help="Linux axmd executable with ICA upgrade")
    args = parser.parse_args()
    candidate = args.candidate.resolve(strict=True)

    version = docker("exec", OLD, "axmd", "version")
    assert version == "v2.2.1", version
    height(OLD)
    former_owner, holder = address("alice"), address("ann")
    upload = tx(OLD, "alice", "wasm", "store", "/tmp/agent_legacy.wasm")
    code = event_value(upload, "store_code", "code_id")
    instance = tx(OLD, "alice", "wasm", "instantiate", code,
                  json.dumps({"registry": former_owner, "daily_limit": "12000"}),
                  "--label", "ica-upgrade-legacy", "--no-admin", "--amount", "7000uaxm")
    contract = event_value(instance, "instantiate", "_contract_address")
    tx(OLD, "alice", "wasm", "execute", contract, json.dumps({
        "transfer_nft": {"recipient": holder, "token_id": "1"},
    }))
    tx(OLD, "ann", "wasm", "execute", contract, json.dumps({
        "set_runtime": {"address": former_owner, "expires_at": int(time.time()) + 3600},
    }))
    before = snapshot(OLD, contract, holder)
    assert before["owner"]["owner"] == holder, before
    assert before["account"]["ownership_epoch"] == 1, before
    assert before["account"]["runtime"]["address"] == former_owner, before
    assert before["treasury"] == [{"denom": "uaxm", "amount": "7000"}], before
    print(f"Before upgrade: {json.dumps(before)}", flush=True)

    proposed_height = height(OLD) + 12
    authority = ax(OLD, "q", "upgrade", "authority")["address"]
    proposal = {"name": "Local IBC and ICA rehearsal", "messages": [{
        "@type": "/cosmos.upgrade.v1beta1.MsgSoftwareUpgrade",
        "authority": authority,
        "plan": {"name": UPGRADE, "height": str(proposed_height), "info": "isolated rehearsal"},
    }]}
    docker("exec", "-i", OLD, "sh", "-ec", "cat > /tmp/ica-upgrade-proposal.json",
           input=json.dumps(proposal))
    tx(OLD, "alice", "vote", "submit-proposal", "/tmp/ica-upgrade-proposal.json")
    plan = ax(OLD, "q", "upgrade", "plan")["plan"]
    assert plan["name"] == UPGRADE and int(plan["height"]) == proposed_height, plan

    run_upgrade(candidate, contract, holder, before, proposed_height)


def run_upgrade(candidate, contract, holder, before, proposed_height):
    # CometBFT stops consensus at the upgrade height, while RPC stays up.
    deadline = time.monotonic() + 100
    while True:
        try:
            upgrade_info = json.loads(docker("exec", OLD, "cat", f"{HOME}/data/upgrade-info.json",
                                             stderr=subprocess.DEVNULL))
            break
        except subprocess.CalledProcessError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
    assert upgrade_info["name"] == UPGRADE and int(upgrade_info["height"]) == proposed_height
    app_info = json.loads(docker("exec", OLD, "curl", "-fsS", "http://127.0.0.1:26657/abci_info"))
    assert int(app_info["result"]["response"]["last_block_height"]) == proposed_height - 1
    docker("stop", OLD)
    print(f"v2.2.1 halted for {UPGRADE} at height {proposed_height}", flush=True)

    docker("run", "-d", "--name", NEW, "--network", NETWORK, "--mount",
           f"type=volume,source={VOLUME},target=/data", "--mount",
           f"type=bind,source={candidate},target=/usr/local/bin/axmd,readonly",
           "--entrypoint", "axmd", "axmd-v221:dev", "start", "--home", HOME,
           "--minimum-gas-prices", "0uaxm")

    deadline = time.monotonic() + 45
    while True:
        try:
            current_height = height(NEW)
        except subprocess.CalledProcessError:
            current_height = -1
        if current_height > proposed_height:
            break
        if time.monotonic() >= deadline or docker("inspect", "-f", "{{.State.Status}}", NEW) != "running":
            raise RuntimeError(docker("logs", "--tail", "20", NEW, stderr=subprocess.STDOUT))
        time.sleep(1)

    verify_upgrade(contract, holder, before, proposed_height, current_height)


def verify_upgrade(contract, holder, before, proposed_height, current_height):
    applied = ax(NEW, "q", "upgrade", "applied", UPGRADE)
    assert int(applied["height"]) == proposed_height, applied
    assert snapshot(NEW, contract, holder) == before
    controller = ax(NEW, "q", "interchain-accounts", "controller", "params")
    host = ax(NEW, "q", "interchain-accounts", "host", "params")
    assert controller["controller_enabled"] is True, controller
    assert host["host_enabled"] is False and host["allow_messages"] == [], host
    connections = ax(NEW, "q", "ibc", "connection", "connections")
    assert [connection["id"] for connection in connections["connections"]] == [
        "connection-localhost",
    ], connections
    tx(NEW, "alice", "wasm", "execute", contract, '{"withdraw":{"amount":"1"}}',
       reject="owner required")
    tx(NEW, "ann", "wasm", "execute", contract, '{"withdraw":{"amount":"1"}}')
    treasury = ax(NEW, "q", "bank", "balances", contract)["balances"]
    assert treasury == [{"denom": "uaxm", "amount": "6999"}], treasury
    print(f"Upgrade applied at {proposed_height}, continued past {current_height}; "
          "NFT, contract and balances preserved; owner-only withdrawal passed.", flush=True)


if __name__ == "__main__":
    main()
