import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tee_snp as tee
import sign


def context(**values):
    fields = {
        "chain_id": "axiome-1",
        "account": sign._bech32("axm", bytes(range(32))),
        "epoch": 1,
        "nonce": "a1" * 32,
    }
    fields.update(values)
    return SimpleNamespace(**fields)


class TestBinding(unittest.TestCase):
    def setUp(self):
        self.key = sign.pubkey((1).to_bytes(32, "big"))
        self.data = tee.binding(context(), self.key)
        self.measurement = hashlib.sha384(b"approved image").digest()
        self.tcb = bytes(range(8))
        self.report = bytearray(tee.REPORT_SIZE)
        self.report[0:4] = (2).to_bytes(4, "little")
        self.report[0x50:0x90] = self.data
        self.report[0x90:0xC0] = self.measurement
        self.report[0x180:0x188] = self.tcb

    def check(self, report=None):
        tee.check_report(self.report if report is None else report,
                         self.data, self.measurement, self.tcb)

    def test_valid_fields(self):
        for version in (2, 3, 4, 5):
            with self.subTest(version=version):
                self.report[0] = version
                self.check()

    def test_tls_certificate_is_bound_when_supplied(self):
        bound = tee.binding(context(tls_cert_sha256="ab" * 32), self.key)
        self.assertNotEqual(bound, self.data)
        self.assertNotEqual(bound, tee.binding(context(tls_cert_sha256="ac" * 32), self.key))
        with self.assertRaisesRegex(ValueError, "TLS certificate fingerprint"):
            tee.binding(context(tls_cert_sha256="ab"), self.key)

    def test_binding_covers_identity_and_context(self):
        for change in ({"epoch": 2}, {"nonce": "a2" * 32}, {"chain_id": "axiome-2"},
                       {"account": sign._bech32("axm", bytes(reversed(range(32))))}):
            with self.subTest(change=change):
                self.assertNotEqual(self.data, tee.binding(context(**change), self.key))
        alternative = sign.pubkey((2).to_bytes(32, "big"))
        self.assertNotEqual(self.data, tee.binding(context(), alternative))

    def test_tampered_report_is_rejected(self):
        self.report[0] = 5
        for offset in (0x50, 0x90, 0x180):
            modified = self.report[:]
            modified[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "unexpected"):
                self.check(modified)

    def test_debug_migration_and_wrong_vmpl_are_rejected(self):
        for bit in (18, 19):
            modified = self.report[:]
            modified[0x08:0x10] = (1 << bit).to_bytes(8, "little")
            with self.subTest(bit=bit), self.assertRaisesRegex(ValueError, "debug or migration"):
                self.check(modified)
        modified = self.report[:]
        modified[0x30] = 1
        with self.assertRaisesRegex(ValueError, "VMPL"):
            self.check(modified)

    def test_unsupported_report_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "format"):
            self.check(self.report[:-1])
        self.report[0] = 1
        with self.assertRaisesRegex(ValueError, "format"):
            self.check()


class TestRuntimeRestart(unittest.TestCase):
    def test_existing_signer_is_bound_to_the_new_certificate(self):
        reports = []

        def fake_report(command, **_):
            reports.append(Path(command[3]).read_bytes())
            Path(command[2]).write_bytes(b"mock AMD report")

        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(tee.subprocess, "run", side_effect=fake_report):
            state = Path(temporary)
            key = state / "runtime.key"
            first = context(key_file=key, output=state / "first", tls_cert_sha256="ab" * 32)
            second = context(key_file=key, output=state / "second", tls_cert_sha256="ac" * 32)
            real_exists = Path.exists
            with patch.object(Path, "exists", lambda path: path == Path("/dev/sev-guest") or real_exists(path)):
                tee.attest(first)
                original = key.read_bytes()
                tee.attest(second, reuse_key=True)
            self.assertEqual(key.read_bytes(), original)
            self.assertEqual((first.output / "public_key.hex").read_bytes(),
                             (second.output / "public_key.hex").read_bytes())
            self.assertNotEqual(reports[0], reports[1])
            public = bytes.fromhex((first.output / "public_key.hex").read_text().strip())
            challenge = hashlib.sha256(b"restart signing check").digest()
            self.assertTrue(sign.verify_digest(public, challenge,
                                               sign.sign_digest(sign.load_key(key), challenge)))


if __name__ == "__main__":
    unittest.main()
