#!/usr/bin/env python3
"""Renew the current runtime grant with a local NFT owner key."""

import argparse
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import chain
import sign
import wallet


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--owner-key-file", type=Path, required=True)
    parser.add_argument("--rest", required=True)
    parser.add_argument("--chain-id", required=True)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")

    account = chain.query_smart(args.rest, args.account, {"account": {}})
    runtime = account["runtime"]
    if not runtime:
        parser.exit(1, "The account has no runtime to renew.\n")

    hrp = args.account.split("1", 1)[0]
    raw = args.owner_key_file.read_text(encoding="utf-8-sig")
    candidates = set(re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", raw))
    owner_keys = []
    for candidate in candidates:
        key = bytes.fromhex(candidate)
        try:
            address = sign.address(sign.pubkey(key), hrp)
        except ValueError:
            continue
        if address == account["owner"]:
            owner_keys.append(key)
    if len(owner_keys) != 1:
        parser.exit(1, "The key file must match the current NFT owner.\n")

    now = int(time.time())
    expires = now + args.days * 86400
    print("Runtime:", runtime["address"])
    print("Current expiry:", datetime.fromtimestamp(runtime["expires_at"], timezone.utc).isoformat())
    if args.check or runtime["expires_at"] >= expires - 3600:
        return
    sender = wallet.Wallet(
        args.account, owner_keys[0], rest=args.rest, chain_id=args.chain_id, hrp=hrp,
    )
    receipt = sender.send({
        "set_runtime": {"address": runtime["address"], "expires_at": expires},
    })
    print("Confirmed transaction:", receipt["txhash"])
    print("New expiry:", datetime.fromtimestamp(expires, timezone.utc).isoformat())


if __name__ == "__main__":
    main()
