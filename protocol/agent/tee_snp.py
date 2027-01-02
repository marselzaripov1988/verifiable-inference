#!/usr/bin/env python3
"""Bind an Axiome runtime key to an AMD SEV-SNP attestation report."""

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import sign

DOMAIN = b"verifiable-inference/sev-snp/runtime/v1\x00"
REPORT_SIZE = 1184
SUPPORTED_REPORT_VERSIONS = (2, 3, 4, 5)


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
    tls_digest = getattr(args, "tls_cert_sha256", None)
    if tls_digest is not None:
        fixed_hex(tls_digest, 32, "TLS certificate fingerprint")
        payload["tls_cert_sha256"] = tls_digest
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha512(DOMAIN + canonical).digest()


def check_report(report, expected_data, measurement, tcb):
    if (len(report) != REPORT_SIZE
            or int.from_bytes(report[:4], "little") not in SUPPORTED_REPORT_VERSIONS):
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


def attest(args, *, reuse_key=False):
    if not Path("/dev/sev-guest").exists():
        raise ValueError("/dev/sev-guest is required")
    if args.key_file.resolve().is_relative_to(args.output.resolve()):
        raise ValueError("the private key must be outside the evidence directory")
    if args.key_file.exists() != reuse_key or args.output.exists():
        raise ValueError("unexpected key file or evidence directory state")
    if reuse_key:
        key = sign.load_key(args.key_file)
    else:
        while True:
            key = secrets.token_bytes(32)
            try:
                sign.pubkey(key)
                break
            except ValueError:
                continue
    pub = sign.pubkey(key)
    data = binding(args, pub)
    args.output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as temporary:
        request = Path(temporary) / "request.bin"
        request.write_bytes(data)
        subprocess.run(
            ["snpguest", "report", str(args.output / "report.bin"), str(request), "--vmpl", "0"],
            check=True, timeout=30,
        )
    if not reuse_key:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(args.key_file, flags, 0o600), "w", encoding="ascii") as file:
            file.write(key.hex() + "\n")
            file.flush()
            os.fsync(file.fileno())
        directory = os.open(args.key_file.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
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
        (base / "report.bin").write_bytes(report)
        ca_check = ["openssl", "verify", "-CAfile", str(base / "ark.pem")]
        leaf_check = [*ca_check, "-untrusted", str(base / "ask.pem")]
        if args.ask_crl is not None:
            subprocess.run([*ca_check, "-CRLfile", str(args.ask_crl), "-crl_check",
                            str(base / "ask.pem")], check=True, timeout=30, stdout=sys.stderr)
            # AMD's product CRL is signed by the ARK and covers the ASK.
            # In this mode, get the leaf for this report directly from AMD KDS.
            subprocess.run(["snpguest", "fetch", "vcek", "pem", str(base),
                            str(base / "report.bin")], check=True, timeout=30, stdout=sys.stderr)
        else:
            (base / "vcek.pem").write_bytes(args.vcek.read_bytes())
            leaf_check.extend(["-CRLfile", str(args.crl), "-crl_check"])
        subprocess.run([*leaf_check, str(base / "vcek.pem")], check=True, timeout=30,
                       stdout=sys.stderr)
        subprocess.run(["snpguest", "verify", "certs", str(base)], check=True,
                       timeout=30, stdout=sys.stderr)
        subprocess.run(["snpguest", "verify", "attestation", str(base),
                        str(base / "report.bin")], check=True, timeout=30,
                       stdout=sys.stderr)
    return sign.address(pub)


def check_evidence(evidence, fields):
    if not isinstance(evidence, dict) or set(evidence) != fields:
        raise ValueError("invalid runtime evidence response")
    if not isinstance(evidence["report"], str):
        raise ValueError("runtime report must be Base64 text")
    report = base64.b64decode(evidence["report"], validate=True)
    if len(report) != REPORT_SIZE:
        raise ValueError("invalid runtime report size")
    return report, fixed_hex(evidence["public_key"], 33, "public key")


def fetch_evidence(endpoint, client_cert, client_key, path="/attestation"):
    """Return the report, public key and certificate. None if there is no next one."""
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.path not in ("", "/")):
        raise ValueError("expected an HTTPS origin for the runtime")
    # This connection is only a bootstrap for public evidence. The report
    # authenticates the peer certificate captured on this exact connection.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.load_cert_chain(client_cert, client_key)
    conn = http.client.HTTPSConnection(url.hostname, url.port, context=context, timeout=10)
    try:
        conn.connect()
        cert = conn.sock.getpeercert(binary_form=True)
        conn.request("GET", path, headers={"Connection": "close"})
        response = conn.getresponse()
        if path != "/attestation" and response.status == 404:
            return None
        if response.status != 200:
            raise ValueError(f"runtime evidence endpoint returned HTTP {response.status}")
        payload = response.read(8193)
        if len(payload) > 8192:
            raise ValueError("runtime evidence response is too large")
    finally:
        conn.close()
    evidence = json.loads(payload)
    if path == "/attestation":
        return *check_evidence(evidence, {"report", "public_key"}), cert
    report, pub = check_evidence(evidence, {"report", "public_key", "certificate"})
    if not isinstance(evidence["certificate"], str):
        raise ValueError("the next certificate must be PEM text")
    # Converting to DER and back drops anything except this one certificate.
    return report, pub, ssl.PEM_cert_to_DER_cert(evidence["certificate"])


def verify_evidence(args, report, pub, cert):
    """Check one report with the certificate digest it must be bound to."""
    with tempfile.TemporaryDirectory() as temporary:
        output = Path(temporary)
        (output / "report.bin").write_bytes(report)
        (output / "public_key.hex").write_text(pub.hex() + "\n", encoding="ascii")
        return verify(argparse.Namespace(**{
            **vars(args), "output": output,
            "tls_cert_sha256": hashlib.sha256(cert).hexdigest(),
        }))


def verify_remote(args):
    target = args.output
    if target.exists():
        raise ValueError("the verified evidence directory must be new")
    report, pub, cert = fetch_evidence(args.endpoint, args.client_cert, args.client_key)
    cert_digest = hashlib.sha256(cert).hexdigest()
    if args.tls_cert_sha256 is not None and not hmac.compare_digest(args.tls_cert_sha256, cert_digest):
        raise ValueError("runtime TLS certificate does not match the pinned fingerprint")
    runtime = verify_evidence(args, report, pub, cert)
    trusted = ssl.DER_cert_to_PEM_cert(cert)
    if getattr(args, "include_next", False):
        following = fetch_evidence(args.endpoint, args.client_cert, args.client_key,
                                   "/attestation/next")
        if following is not None:
            next_report, next_pub, next_cert = following
            if next_pub != pub:
                raise ValueError("the next certificate belongs to another runtime key")
            verify_evidence(args, next_report, next_pub, next_cert)
            trusted += ssl.DER_cert_to_PEM_cert(next_cert)
    target.mkdir(mode=0o700)
    (target / "report.bin").write_bytes(report)
    (target / "public_key.hex").write_text(pub.hex() + "\n", encoding="ascii")
    (target / "server.pem").write_text(trusted, encoding="ascii")
    return runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("attest", "verify", "verify-remote"):
        command = modes.add_parser(mode)
        command.add_argument("--account", required=True)
        command.add_argument("--chain-id", default=os.environ.get("CHAIN_ID", "axiome-3"))
        command.add_argument("--epoch", required=True, type=int)
        command.add_argument("--nonce", required=True)
        command.add_argument("--tls-cert-sha256", help="bind the SHA-256 of the server certificate in DER form")
        command.add_argument("--output", required=True, type=Path, help="public evidence directory")
        if mode == "attest":
            command.add_argument("--key-file", required=True, type=Path)
        else:
            command.add_argument("--measurement", required=True)
            command.add_argument("--tcb", required=True)
            command.add_argument("--ark-sha256", required=True)
            for cert in ("ark", "ask"):
                command.add_argument(f"--{cert}", required=True, type=Path)
            command.add_argument("--vcek", type=Path, help="VCEK file for use with --crl")
            revocation = command.add_mutually_exclusive_group(required=True)
            revocation.add_argument("--crl", type=Path, help="CRL issued by the VCEK signer")
            revocation.add_argument("--ask-crl", type=Path,
                                    help="AMD product CRL plus a fresh VCEK lookup from AMD KDS")
            if mode == "verify-remote":
                command.add_argument("--endpoint", required=True, help="HTTPS origin of the runtime")
                command.add_argument("--client-cert", required=True, type=Path)
                command.add_argument("--client-key", required=True, type=Path)
                command.add_argument("--include-next", action="store_true",
                                     help="also verify the prepared next certificate and add it "
                                          "to server.pem, so a gateway trusts both")
    args = parser.parse_args()
    if args.mode != "attest" and (args.vcek is None) != (args.crl is None):
        parser.error("--vcek is required with --crl and cannot be used with --ask-crl")
    try:
        if args.mode == "attest":
            attest(args)
        else:
            print((verify_remote if args.mode == "verify-remote" else verify)(args))
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Attestation failed: {exc}\n")


if __name__ == "__main__":
    main()
