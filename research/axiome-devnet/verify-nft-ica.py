"""Verify token ownership and a bounded ICA transfer on a fresh isolated stand."""
import json
import subprocess
import time


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, **kwargs).strip()


def ax(chain, *args, **kwargs):
    return json.loads(docker(
        "exec", f"vi-ica-nft-{chain}", "axmd", *args, "--home", f"/data/axm-{chain}",
        "--node", f"tcp://axm-{chain}:26657", "-o", "json", **kwargs,
    ))


def key(chain, name):
    return docker(
        "exec", f"vi-ica-nft-{chain}", "axmd", "keys", "show", name,
        "-a", "--home", f"/data/axm-{chain}", "--keyring-backend", "test",
    )


def tx(chain, sender, *args, reject=None):
    pending = ax(
        chain, "tx", *args, "--from", sender, "--keyring-backend", "test",
        "--chain-id", f"axm-{chain}", "--gas", "4000000", "-y",
    )
    assert pending["code"] == 0, pending
    deadline = time.monotonic() + 30
    while True:
        try:
            committed = ax(chain, "q", "tx", pending["txhash"], stderr=subprocess.DEVNULL)
            break
        except subprocess.CalledProcessError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
    if reject is None:
        assert committed["code"] == 0, committed["raw_log"]
    else:
        assert committed["code"] != 0 and reject in committed["raw_log"], committed["raw_log"]
    print(f"{sender} {args[:2]} height={committed['height']} hash={committed['txhash']}", flush=True)
    return committed


def event_value(tx_result, kind, field):
    return next(
        attr["value"]
        for event in tx_result["events"] if event["type"] == kind
        for attr in event["attributes"] if attr["key"] == field
    )


def hermes(*args):
    return docker("exec", "vi-ica-nft-r", "hermes", "--config", "/fixture/hermes.toml", *args,
                  stderr=subprocess.STDOUT)


def balance(address):
    coins = ax("b", "q", "bank", "balances", address)["balances"]
    return next((int(coin["amount"]) for coin in coins if coin["denom"] == "uaxm"), 0)


def main():
    former_owner = key("a", "alice")
    new_owner = key("a", "ann")
    recipient = key("b", "ann")
    # This account is generated inside the local fixture. No key material leaves Docker.
    docker("exec", "vi-ica-nft-a", "axmd", "keys", "add", "worker",
           "--home", "/data/axm-a", "--keyring-backend", "test", stderr=subprocess.DEVNULL)
    worker = key("a", "worker")
    tx("a", "alice", "bank", "send", "alice", worker, "1000000uaxm")

    upload = tx("a", "alice", "wasm", "store", "/tmp/agent_ica.wasm")
    code = event_value(upload, "store_code", "code_id")
    init = tx("a", "alice", "wasm", "instantiate", code,
              json.dumps({"registry": former_owner, "daily_limit": "0"}),
              "--label", "ica-agent-local", "--no-admin", "--amount", "7000uaxm")
    contract = event_value(init, "instantiate", "_contract_address")
    print(f"Agent contract {contract}", flush=True)

    def execute(sender, msg, reject=None):
        return tx("a", sender, "wasm", "execute", contract, json.dumps(msg), reject=reject)

    execute("alice", {"ica": {"register": {"connection_id": "connection-0"}}})
    controller_port = f"icacontroller-{contract}"
    channel = "channel-0"
    handshake = (
        ("chan-open-try", "axm-b", "axm-a", "icahost", controller_port, ()),
        ("chan-open-ack", "axm-a", "axm-b", controller_port, "icahost", ("--dst-channel", channel)),
        ("chan-open-confirm", "axm-b", "axm-a", "icahost", controller_port, ("--dst-channel", channel)),
    )
    for action, destination, source, dst_port, src_port, flags in handshake:
        result = hermes("tx", action, "--dst-chain", destination, "--src-chain", source,
                        "--dst-connection", "connection-0", "--dst-port", dst_port,
                        "--src-port", src_port, "--src-channel", channel, *flags)
        assert "SUCCESS" in result, result
    remote = ax("a", "q", "interchain-accounts", "controller", "interchain-account",
                contract, "connection-0")["address"]
    print(f"Remote account {remote}", flush=True)
    tx("b", "alice", "bank", "send", "alice", remote, "10000uaxm")

    policy = {"ica": {"configure": {
        "connection_id": "connection-0", "remote_account": remote,
        "recipient": recipient, "daily_limit": "2000",
    }}}
    execute("alice", policy)
    now = time.time()
    execute("alice", {"set_runtime": {"address": worker, "expires_at": int(now) + 3600}})

    def send(amount):
        return {"ica": {"send": {"amount": str(amount)}}}

    def relay(seq):
        result = hermes("clear", "packets", "--chain", "axm-a", "--port", controller_port,
                        "--channel", channel, "--packet-sequences", str(seq))
        assert "WriteAcknowledgement" in result and "AcknowledgePacket" in result, result

    before = balance(recipient)
    execute("worker", send(1200))
    execute("worker", send(801), reject="ICA daily limit exceeded")
    relay(1)
    assert (balance(remote), balance(recipient)) == (8800, before + 1200)

    execute("alice", {"transfer_nft": {"recipient": new_owner, "token_id": "1"}})
    ownership = ax("a", "q", "wasm", "contract-state", "smart", contract,
                   json.dumps({"owner_of": {"token_id": "1"}}))
    assert ownership["data"]["owner"] == new_owner, ownership
    execute("alice", send(1), reject="active runtime or owner required")
    execute("worker", send(1), reject="active runtime or owner required")
    execute("alice", policy, reject="owner required")
    execute("ann", policy)
    execute("ann", send(801), reject="ICA daily limit exceeded")
    execute("ann", send(800))
    relay(2)
    assert (balance(remote), balance(recipient)) == (8000, before + 2000)
    assert ax("a", "q", "bank", "balances", contract)["balances"] == [
        {"denom": "uaxm", "amount": "7000"},
    ]
    print("Verified NFT transfer, runtime revocation, stable ICA and the shared daily limit.")


if __name__ == "__main__":
    main()
