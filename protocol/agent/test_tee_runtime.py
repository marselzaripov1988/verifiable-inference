"""TLS renewal of the measured runtime over real sockets. Needs Linux and openssl."""

import argparse
import contextlib
import hashlib
import http.client
import http.server
import json
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tee_runtime as rt
import tee_snp as tee
import sign

ACCOUNT = sign._bech32("axm", bytes(range(32)))
DAY = 86400


def fake_snpguest(command, **options):
    """Stand in for the AMD device: a report that carries the requested data."""
    if command[0] != "snpguest":
        return REAL_RUN(command, **options)
    report = bytearray(tee.REPORT_SIZE)
    report[0:4] = (5).to_bytes(4, "little")
    report[0x50:0x90] = Path(command[3]).read_bytes()
    Path(command[2]).write_bytes(report)


REAL_RUN = subprocess.run
REAL_EXISTS = Path.exists


class FakeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._error(404, "not found")

    def _send(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status, text):
        self._send(status, {"error": text})

    def log_message(self, *_):
        pass


class TestRenewal(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(subprocess, "run", side_effect=fake_snpguest))
        stack.enter_context(patch.object(
            Path, "exists", lambda p: p == Path("/dev/sev-guest") or REAL_EXISTS(p)))
        # The client certificate acts as its own CA: only the TLS paths matter here.
        self.client = self.dir / "client.pem", self.dir / "client.key"
        REAL_RUN(["openssl", "req", "-x509", "-newkey", "ed25519", "-nodes", "-days", "2",
                  "-keyout", str(self.client[1]), "-out", str(self.client[0]),
                  "-subj", "/CN=owner"], check=True, capture_output=True)
        self.args = argparse.Namespace(
            account=ACCOUNT, chain_id="axiome-3", epoch=1, nonce="a1" * 32,
            key_file=self.dir / "runtime.key", owner_ca=self.client[0])
        self.clock = time.time()
        self.ids = rt.Identities(partial(rt.new_identity, self.args, "127.0.0.1", self.dir),
                                 now=lambda: self.clock)
        agent = SimpleNamespace(cfg=SimpleNamespace(api_host="127.0.0.1", api_port=0))
        with patch.object(rt.proxy, "make_handler", return_value=FakeHandler):
            self.api = self.serve(rt.make_server(agent, self.ids))
        self.prompts = self.serve(rt.make_prompt_server(
            ("127.0.0.1", 0), FakeHandler, identities=self.ids,
            health_path="/p/healthz", account=ACCOUNT))

    def serve(self, server):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def health(self, trusted):
        context = ssl.create_default_context(cadata=trusted)
        conn = http.client.HTTPSConnection("127.0.0.1", self.prompts.server_address[1],
                                           context=context, timeout=5)
        try:
            conn.request("GET", "/p/healthz")
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    def verify(self, name="proof", **changes):
        """verify-remote with everything but AMD's own signature check."""
        fields = {**vars(self.args), "output": self.dir / name, "tls_cert_sha256": None,
                  "endpoint": f"https://127.0.0.1:{self.api.server_address[1]}",
                  "client_cert": self.client[0], "client_key": self.client[1],
                  "include_next": True, **changes}

        def check(args):
            pub = bytes.fromhex((args.output / "public_key.hex").read_text().strip())
            tee.check_report((args.output / "report.bin").read_bytes(),
                             tee.binding(args, pub), bytes(48), bytes(8))
            return sign.address(pub)

        with patch.object(tee, "verify", side_effect=check):
            address = tee.verify_remote(argparse.Namespace(**fields))
        return address, (self.dir / name / "server.pem").read_text()

    def test_gateway_keeps_working_through_the_switch(self):
        first = self.ids.current
        address, pinned = self.verify("before")
        self.assertEqual(pinned.count("BEGIN CERTIFICATE"), 1)
        self.assertEqual(self.health(pinned)["tls_sha256"], [first.digest])

        self.clock = first.expires - rt.PREPARE_LEFT + 1
        self.ids.renew()
        following = self.ids.next
        self.assertEqual(self.health(pinned)["tls_sha256"], [first.digest, following.digest])
        address_both, both = self.verify("overlap")
        self.assertEqual(address_both, address)
        self.assertEqual(both.count("BEGIN CERTIFICATE"), 2)
        self.assertTrue(self.health(both)["ok"])

        self.clock = first.expires - rt.SWITCH_LEFT + 1
        following.expires = self.clock + rt.CERT_DAYS * DAY
        self.ids.renew()
        self.assertIs(self.ids.current, following)
        self.assertTrue(self.health(both)["ok"])
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.health(pinned)
        self.assertEqual(self.verify("after")[0], address)
        self.assertFalse(REAL_EXISTS(first.directory))

    def test_open_connection_reports_its_own_certificate(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        context.load_cert_chain(*self.client)
        old = self.ids.current
        conn = http.client.HTTPSConnection("127.0.0.1", self.api.server_address[1],
                                           context=context, timeout=5)
        self.addCleanup(conn.close)
        conn.connect()
        self.assertEqual(hashlib.sha256(conn.sock.getpeercert(True)).hexdigest(), old.digest)
        self.clock = old.expires - 1
        self.ids.renew()
        self.assertIsNot(self.ids.current, old)
        conn.request("GET", "/attestation")
        self.assertEqual(json.loads(conn.getresponse().read()), old.evidence)

    def test_nothing_happens_before_the_window(self):
        first = self.ids.current
        self.clock = first.expires - rt.PREPARE_LEFT - 60
        self.ids.renew()
        self.assertIs(self.ids.current, first)
        self.assertIsNone(self.ids.next)

    def test_failed_attestation_keeps_the_current_certificate(self):
        first, create = self.ids.current, self.ids.create
        self.clock = first.expires - rt.SWITCH_LEFT + 1
        calls = []

        def sleep(_):
            calls.append(1)
            if len(calls) == 2:
                self.assertIs(self.ids.current, first)
                self.ids.create = create
            if len(calls) == 3:
                raise KeyboardInterrupt

        def broken():
            raise subprocess.CalledProcessError(1, "snpguest")

        self.ids.create = broken
        with self.assertRaises(KeyboardInterrupt):
            self.ids.renew_forever(sleep)
        self.assertIsNot(self.ids.current, first)

    def test_failed_identity_leaves_no_private_key_behind(self):
        before = set(self.dir.iterdir())
        with patch.object(tee, "attest", side_effect=ValueError("no device")), \
             self.assertRaises(ValueError):
            self.ids.create()
        self.assertEqual(set(self.dir.iterdir()), before)

    def test_forged_next_certificate_is_rejected(self):
        self.clock = self.ids.current.expires - rt.PREPARE_LEFT + 1
        self.ids.renew()
        self.ids.next.certificate = self.client[0].read_text()
        with self.assertRaisesRegex(ValueError, "unexpected report data"):
            self.verify()
        self.assertFalse(REAL_EXISTS(self.dir / "proof"))

    def test_next_certificate_of_another_key_is_rejected(self):
        self.clock = self.ids.current.expires - rt.PREPARE_LEFT + 1
        self.ids.renew()
        self.ids.next.evidence["public_key"] = sign.pubkey((7).to_bytes(32, "big")).hex()
        with self.assertRaisesRegex(ValueError, "another runtime key"):
            self.verify()

    def test_report_for_another_chain_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unexpected report data"):
            self.verify(chain_id="axiome-1")

    def test_api_still_requires_the_owner_certificate(self):
        context = ssl.create_default_context(cadata=self.ids.current.certificate)
        conn = http.client.HTTPSConnection("127.0.0.1", self.api.server_address[1],
                                           context=context, timeout=5)
        self.addCleanup(conn.close)
        with self.assertRaises((ssl.SSLError, ConnectionError, http.client.RemoteDisconnected)):
            conn.request("GET", "/attestation")
            conn.getresponse()


if __name__ == "__main__":
    unittest.main()
