"""Rehearse the ICA upgrade with three equal-power Docker validators."""
import argparse
import json
from pathlib import Path
import subprocess
import time


CHAIN = "axm-ica-multi"
PLAN = "v2.3.0-ibc"
OLD = [f"vi-ica-quorum-old-{i}" for i in range(1, 4)]
NEW = [f"vi-ica-quorum-new-{i}" for i in range(1, 4)]
HOMES = [f"/data/{CHAIN}", "/data/v2", "/data/v3"]


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, **kwargs).strip()


def rpc(node, path):
    response = docker("exec", node, "curl", "-fsS", f"http://127.0.0.1:26657/{path}",
                      stderr=subprocess.DEVNULL)
    return json.loads(response)["result"]


def app_height(node):
    assert rpc(node, "status")["node_info"]["network"] == CHAIN
    return int(rpc(node, "abci_info")["response"]["last_block_height"])


def ax(node, *args):
    home = HOMES[int(node.rsplit("-", 1)[1]) - 1]
    return json.loads(docker("exec", node, "axmd", *args, "--home", home,
                             "--node", "tcp://127.0.0.1:26657", "-o", "json",
                             stderr=subprocess.PIPE))


def wait_for(check, description, timeout=100):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            result = check()
            if result:
                return result
        except subprocess.CalledProcessError:
            pass
        time.sleep(1)
    raise RuntimeError(f"Timed out: {description}")


def tx(*args, sender="alice"):
    pending = ax(OLD[0], "tx", *args, "--from", sender, "--chain-id", CHAIN,
                 "--keyring-backend", "test", "--gas", "4000000", "-y")
    assert pending["code"] == 0, pending
    confirmed = wait_for(lambda: ax(OLD[0], "q", "tx", pending["txhash"]), str(args[:2]))
    assert confirmed["code"] == 0, confirmed["raw_log"]
    return confirmed


def event_value(tx_result, kind, field):
    return next(
        attr["value"]
        for event in tx_result["events"] if event["type"] == kind
        for attr in event["attributes"] if attr["key"] == field
    )


def compare(node, contract, height):
    flags = ("--height", str(height))
    owner = ax(node, "q", "wasm", "contract-state", "smart", contract,
               '{"owner_of":{"token_id":"1"}}', *flags)["data"]
    balance = ax(node, "q", "bank", "balances", contract, *flags)["balances"]
    return owner, balance


def halted(node, home, height):
    info = json.loads(docker("exec", node, "cat", f"{home}/data/upgrade-info.json",
                             stderr=subprocess.DEVNULL))
    return info["name"] == PLAN and int(info["height"]) == height and app_height(node) == height - 1


def start_candidate(index, binary):
    docker("run", "-d", "--name", NEW[index], "--network", "vi-ica-quorum", "--network-alias",
           f"v{index + 1}", "--mount", "type=volume,source=vi_ica_quorum_data,target=/data",
           "--mount", f"type=bind,source={binary},target=/usr/local/bin/axmd,readonly",
           "-e", f"NODE_HOME={HOMES[index]}", "-e", f"NODE_INDEX={index + 1}", "--entrypoint",
           "sh", "axmd-v221:dev", "-ec",
           'peers=$(grep -v "@v$NODE_INDEX:" /data/ica-peers | paste -sd,); '
           'exec axmd start --home "$NODE_HOME" --minimum-gas-prices 0uaxm '
           '--p2p.persistent_peers "$peers" --rpc.laddr tcp://0.0.0.0:26657')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path, help="Linux axmd executable with ICA upgrade")
    binary = parser.parse_args().candidate.resolve(strict=True)
    wait_for(lambda: all(app_height(node) >= 2 for node in OLD), "initial consensus")
    powers = [row["voting_power"] for row in rpc(OLD[0], "validators")["validators"]]
    assert len(powers) == 3 and len(set(powers)) == 1, powers
    print(f"Old network: three validators with voting power {powers[0]} each", flush=True)

    alice = docker("exec", OLD[0], "axmd", "keys", "show", "alice", "-a", "--home",
                   HOMES[0], "--keyring-backend", "test")
    ann = docker("exec", OLD[0], "axmd", "keys", "show", "ann", "-a", "--home",
                 HOMES[0], "--keyring-backend", "test")
    upload = tx("wasm", "store", "/tmp/agent_legacy.wasm")
    instance = tx("wasm", "instantiate", event_value(upload, "store_code", "code_id"),
                  json.dumps({"registry": alice, "daily_limit": "12000"}),
                  "--label", "ica-quorum", "--no-admin", "--amount", "7000uaxm")
    contract = event_value(instance, "instantiate", "_contract_address")
    transfer = tx("wasm", "execute", contract, json.dumps({
        "transfer_nft": {"recipient": ann, "token_id": "1"},
    }))
    reference = ({"owner": ann, "approvals": []}, [{"denom": "uaxm", "amount": "7000"}])
    assert compare(OLD[0], contract, int(transfer["height"])) == reference

    scheduled = app_height(OLD[0]) + 12
    proposal = {"name": "Local three-validator ICA rehearsal", "messages": [{
        "@type": "/cosmos.upgrade.v1beta1.MsgSoftwareUpgrade",
        "authority": ax(OLD[0], "q", "upgrade", "authority")["address"],
        "plan": {"name": PLAN, "height": str(scheduled), "info": "isolated multi-validator rehearsal"},
    }]}
    docker("exec", "-i", OLD[0], "sh", "-ec", "cat > /tmp/ica-upgrade-proposal.json",
           input=json.dumps(proposal))
    submitted = tx("vote", "submit-proposal", "/tmp/ica-upgrade-proposal.json")
    print(f"Scheduled {PLAN} at {scheduled}, tx {submitted['txhash']}", flush=True)
    wait_for(lambda: all(halted(node, home, scheduled) for node, home in zip(OLD, HOMES)),
             "all validators halt at the upgrade height")
    docker("stop", *OLD)

    start_candidate(0, binary)
    start_candidate(1, binary)
    wait_for(lambda: all(app_height(node) >= scheduled for node in NEW[:2]), "two validators replay upgrade")
    time.sleep(7)
    assert all(app_height(node) == scheduled for node in NEW[:2]), "two of three advanced without quorum"
    print(f"Two upgraded validators replayed {scheduled} and did not commit another block", flush=True)

    start_candidate(2, binary)
    verified = scheduled + 3
    wait_for(lambda: all(app_height(node) >= verified for node in NEW), "post-upgrade consensus")
    hashes = []
    for node in NEW:
        assert int(ax(node, "q", "upgrade", "applied", PLAN)["height"]) == scheduled
        assert ax(node, "q", "interchain-accounts", "controller", "params")["controller_enabled"]
        assert ax(node, "q", "interchain-accounts", "host", "params") == {
            "host_enabled": False, "allow_messages": [],
        }
        assert compare(node, contract, verified) == reference
        block = rpc(node, f"block?height={verified}")
        hashes.append((block["block_id"]["hash"], block["block"]["header"]["app_hash"]))
    assert len(set(hashes)) == 1, hashes
    print(f"Verified height {verified}, block hash {hashes[0][0]}, app hash {hashes[0][1]}")


if __name__ == "__main__":
    main()
