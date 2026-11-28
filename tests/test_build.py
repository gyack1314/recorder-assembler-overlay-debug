"""构建清单与映像编码测试。"""
import unittest

from benchasm.build import OPCODES, build_manifest, encode_entry
from benchasm.linker import link
from benchasm.model import parse_spec

from tests.fixtures import SPEC_DICT, boot_file, page_file, revised_file


class EncodingTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)
        self.layout = link(self.spec, "wide", [boot_file(), page_file()])

    def test_encoded_instruction_matches_declared_width(self):
        for entry in self.layout.entries:
            if entry.item.kind != "instr":
                continue
            encoded = encode_entry(entry)
            self.assertEqual(len(encoded), entry.size,
                             f"{entry.mnemonic} 编码宽度与布局不一致")

    def test_long_jump_is_four_bytes_total(self):
        entry = next(e for e in self.layout.entries
                     if e.mnemonic == "jmp" and e.encoding == "jmpLong")
        encoded = encode_entry(entry)
        self.assertEqual(encoded[0], OPCODES["jmpLong"])
        self.assertEqual(len(encoded), 4)

    def test_negative_short_displacement_encodes_signed(self):
        entry = next(e for e in self.layout.entries
                     if e.mnemonic == "jmp" and e.encoding == "jmpLong"
                     and e.displacement < 0)
        encoded = encode_entry(entry)
        # 高位置 1 表示负位移
        self.assertTrue(encoded[1] & 0x80)

    def test_blob_round_trips_through_hex(self):
        result = build_manifest(self.spec, "wide",
                                [boot_file(), page_file()], layout=self.layout)
        for key, blob in result.manifest["blobs"].items():
            data = bytes.fromhex(blob["bytes"])
            self.assertEqual(len(data), blob["size"])


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)

    def test_manifest_records_pins_sections_and_line_table(self):
        result = build_manifest(self.spec, "wide", [boot_file(), page_file()])
        manifest = result.manifest
        self.assertEqual(manifest["board"], "wide")
        self.assertEqual(manifest["pins"]["irq"], 12)
        self.assertEqual(manifest["entry_symbol"], "begin")
        addresses = {name: meta["address"]
                     for name, meta in manifest["symbols"].items()}
        self.assertEqual(addresses["irq"], 12)
        self.assertEqual(addresses["data_table"], 192)
        # 每条指令都能回溯到源文件行
        lines = {(r["file"], r["line"]) for r in manifest["line_table"]
                 if r["kind"] == "instr"}
        self.assertIn(("src/page.s", 9), lines)
        self.assertIn(("src/boot.s", 6), lines)

    def test_manifest_contains_overlay_groups(self):
        manifest = build_manifest(
            self.spec, "wide", [boot_file(), page_file()]).manifest
        self.assertIn(["capture", "calibrate"], manifest["overlay_groups"])

    def test_revised_manifest_keeps_fixed_pins(self):
        manifest = build_manifest(
            self.spec, "wide", [boot_file(), revised_file()]).manifest
        self.assertEqual(manifest["symbols"]["irq"]["address"], 12)
        self.assertEqual(manifest["symbols"]["data_table"]["address"], 192)


if __name__ == "__main__":
    unittest.main()
