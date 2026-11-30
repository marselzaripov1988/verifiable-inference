import hashlib
import unittest
from types import SimpleNamespace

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
        self.check()

    def test_binding_covers_identity_and_context(self):
        for change in ({"epoch": 2}, {"nonce": "a2" * 32}, {"chain_id": "axiome-2"},
                       {"account": sign._bech32("axm", bytes(reversed(range(32))))}):
            with self.subTest(change=change):
                self.assertNotEqual(self.data, tee.binding(context(**change), self.key))
        alternative = sign.pubkey((2).to_bytes(32, "big"))
        self.assertNotEqual(self.data, tee.binding(context(), alternative))

    def test_tampered_report_is_rejected(self):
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


if __name__ == "__main__":
    unittest.main()
