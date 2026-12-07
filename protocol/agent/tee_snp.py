#!/usr/bin/env python3
"""Bind an Axiome runtime key to an AMD SEV-SNP attestation report."""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import sign

DOMAIN = b"verifiable-inference/sev-snp/runtime/v1\x00"
REPORT_SIZE = 1184


def fixed_hex(value, size, field):
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{2 * size}}}", value):
        raise ValueError(f"{field} must be {size} bytes in lowercase hex")
    return bytes.fromhex(value)


def binding(args, public_key):
    fixed_hex(args.nonce, 32, "nonce")
    sign._decompress(public_key)
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", args.chain_id):
        raise ValueError("invalid chain ID")
    if not re.fullmatch(r"axm1[023456789acdefghjklmnpqrstuvwxyz]{58}", args.account):
        raise ValueError("expected the Axiome contract account")
    if not 0 <= args.epoch < 2**64:
        raise ValueError("invalid ownership epoch")
    payload = {
        "account": args.account,
        "chain_id": args.chain_id,
        "epoch": args.epoch,
        "nonce": args.nonce,
        "public_key": public_key.hex(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha512(DOMAIN + canonical).digest()


def check_report(report, expected_data, measurement, tcb):
    if len(report) != REPORT_SIZE or int.from_bytes(report[:4], "little") not in (2, 3):
        raise ValueError("unsupported SNP report format")
    policy = int.from_bytes(report[0x08:0x10], "little")
    if policy & ((1 << 19) | (1 << 18)):
        raise ValueError("guest permits debug or migration agent access")
    if int.from_bytes(report[0x30:0x34], "little") != 0:
        raise ValueError("expected a VMPL 0 report")
    for name, actual, expected in (
        ("report data", report[0x50:0x90], expected_data),
        ("measurement", report[0x90:0xC0], measurement),
        ("reported TCB", report[0x180:0x188], tcb),
    ):
        if not hmac.compare_digest(actual, expected):
            raise ValueError(f"unexpected {name}")


def attest(args):
    if not Path("/dev/sev-guest").exists():
        raise ValueError("/dev/sev-guest is required")
    if args.key_file.resolve().is_relative_to(args.output.resolve()):
        raise ValueError("the private key must be outside the evidence directory")
    if args.key_file.exists() or args.output.exists():
        raise ValueError("key file and evidence directory must be new")
    while True:
        key = secrets.token_bytes(32)
        try:
            pub = sign.pubkey(key)
            break
        except ValueError:
            continue
    data = binding(args, pub)
    args.output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as temporary:
        request = Path(temporary) / "request.bin"
        request.write_bytes(data)
        subprocess.run(
            ["snpguest", "report", str(args.output / "report.bin"), str(request), "--vmpl", "0"],
            check=True, timeout=30,
        )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(args.key_file, flags, 0o600), "w", encoding="ascii") as file:
        file.write(key.hex() + "\n")
    (args.output / "public_key.hex").write_text(pub.hex() + "\n", encoding="ascii")
    print(sign.address(pub))


def verify(args):
    pub = fixed_hex((args.output / "public_key.hex").read_text(encoding="ascii").strip(),
                    33, "public key")
    report = (args.output / "report.bin").read_bytes()
    data = binding(args, pub)
    measurement = fixed_hex(args.measurement, 48, "measurement")
    tcb = fixed_hex(args.tcb, 8, "reported TCB")
    check_report(report, data, measurement, tcb)
    ark = args.ark.read_bytes()
    if not hmac.compare_digest(hashlib.sha256(ark).digest(),
                               fixed_hex(args.ark_sha256, 32, "ARK fingerprint")):
        raise ValueError("AMD root certificate does not match the pinned hash")

    # Use exactly the three selected certificates and the report already checked.
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        (base / "ark.pem").write_bytes(ark)
        (base / "ask.pem").write_bytes(args.ask.read_bytes())
        (base / "vcek.pem").write_bytes(args.vcek.read_bytes())
        (base / "report.bin").write_bytes(report)
        subprocess.run(["openssl", "verify", "-CAfile", str(base / "ark.pem"),
                        "-untrusted", str(base / "ask.pem"), "-CRLfile", str(args.crl),
                        "-crl_check", str(base / "vcek.pem")], check=True, timeout=30,
                       stdout=sys.stderr)
        subprocess.run(["snpguest", "verify", "certs", str(base)], check=True,
                       timeout=30, stdout=sys.stderr)
        subprocess.run(["snpguest", "verify", "attestation", str(base),
                        str(base / "report.bin")], check=True, timeout=30,
                       stdout=sys.stderr)
    print(sign.address(pub))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("attest", "verify"):
        command = modes.add_parser(mode)
        command.add_argument("--account", required=True)
        command.add_argument("--chain-id", default=os.environ.get("CHAIN_ID", "axiome-1"))
        command.add_argument("--epoch", required=True, type=int)
        command.add_argument("--nonce", required=True)
        command.add_argument("--output", required=True, type=Path, help="public evidence directory")
        if mode == "attest":
            command.add_argument("--key-file", required=True, type=Path)
        else:
            command.add_argument("--measurement", required=True)
            command.add_argument("--tcb", required=True)
            command.add_argument("--ark-sha256", required=True)
            for cert in ("ark", "ask", "vcek", "crl"):
                command.add_argument(f"--{cert}", required=True, type=Path)
    args = parser.parse_args()
    try:
        (attest if args.mode == "attest" else verify)(args)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Attestation failed: {exc}\n")


if __name__ == "__main__":
    main()
