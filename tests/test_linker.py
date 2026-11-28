"""链接与布局测试：松弛、overlay 隔离、固定承诺、约束诊断。"""
import unittest

from benchasm.linker import (LayoutError, LinkError, build_symbol_table,
                             compute_offsets, link)
from benchasm.model import parse_spec
from benchasm.parser import parse_text

from tests.fixtures import SPEC_DICT, boot_file, page_file, revised_file

class RelaxationTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)

    def test_short_jump_stays_short_when_in_range(self):
        files = [boot_file(), page_file()]
        layout = link(self.spec, "wide", files)
        capture = layout.section_of("capture")
        # page.s 第 4 行 jmp finish，位移 7，恰在 wide short 范围 [-8,7]
        jump = next(e for e in capture.entries
                    if e.mnemonic == "jmp" and e.line == 4)
        self.assertEqual(jump.encoding, "jmpShort")
        self.assertEqual(jump.displacement, 7)
        self.assertEqual(jump.size, 2)

    def test_out_of_range_jump_relaxes_to_long(self):
        files = [boot_file(), page_file()]
        layout = link(self.spec, "wide", files)
        # begin -> start_capture：0 到 128，必须升级为 4 字节长跳
        fixed = layout.section_of("fixed")
        begin_jump = next(e for e in fixed.entries if e.line == 4)
        self.assertEqual(begin_jump.encoding, "jmpLong")
        self.assertEqual(begin_jump.size, 4)
        self.assertEqual(begin_jump.target_address, 128)
        # early -> common_return：window 回到常驻 code，短跳达不到，升级长跳
        early = next(e for e in layout.section_of("capture").entries
                     if e.mnemonic == "jmp" and e.line == 5)
        self.assertEqual(early.encoding, "jmpLong")

    def test_narrow_short_range_is_tighter(self):
        # narrow short 范围 [-4,3]：构造位移 3..7 的小程序，
        # wide 下保持短跳，narrow 下超出 3 即升级长跳。
        wide_spec = parse_spec(SPEC_DICT)
        # 一个 jmp 后接若干 nop，目标在短跳边界外：disp = 4 时 narrow 越界
        text = ("section capture window\n"
                "export start_capture\n"
                "start_capture: jmp target\n"
                "nop\nnop\nnop\nnop\n"
                "target: ret\n")
        small = parse_text("small.s", text)
        boot = parse_text(
            "boot.s",
            "section fixed\nexport irq, begin\nimport start_capture\n"
            "begin: jmp start_capture\nreserve 8\nirq: mark 9\nret\n"
            "section data\nexport data_table\ndata_table: byte 0\n")
        wide_layout = link(wide_spec, "wide", [boot, small])
        narrow_layout = link(wide_spec, "narrow", [boot, small])
        wide_jump = next(e for e in wide_layout.section_of("capture").entries
                         if e.mnemonic == "jmp")
        narrow_jump = next(e for e in narrow_layout.section_of("capture").entries
                           if e.mnemonic == "jmp")
        self.assertEqual(wide_jump.encoding, "jmpShort")
        self.assertEqual(narrow_jump.encoding, "jmpLong")


class PlacementTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)

    def test_pins_are_fixed_and_not_migrated(self):
        layout = link(self.spec, "wide", [boot_file(), page_file()])
        self.assertEqual(layout.address_of("irq"), 12)
        self.assertEqual(layout.address_of("data_table"), 192)
        # narrow 板用可装入的小程序验证同一组 pin 承诺仍固定
        small = parse_text(
            "small.s",
            "section capture window\nexport start_capture\nstart_capture: ret\n")
        boot = parse_text(
            "boot.s",
            "section fixed\nexport irq, begin\nimport start_capture\n"
            "begin: jmp start_capture\nreserve 8\nirq: mark 9\nret\n"
            "section data\nexport data_table\ndata_table: byte 0\n")
        narrow = link(self.spec, "narrow", [boot, small])
        self.assertEqual(narrow.address_of("irq"), 12)
        self.assertEqual(narrow.address_of("data_table"), 68)

    def test_overlay_sections_share_window_origin(self):
        layout = link(self.spec, "wide", [boot_file(), page_file()])
        capture = layout.section_of("capture")
        calibrate = layout.section_of("calibrate")
        self.assertEqual(capture.start, 128)
        self.assertEqual(calibrate.start, 128)
        self.assertEqual(capture.overlay, "capture")
        self.assertEqual(calibrate.overlay, "calibrate")

    def test_pool_alignment_pads_section(self):
        layout = link(self.spec, "wide", [boot_file(), page_file()])
        capture = layout.section_of("capture")
        # sample_period 标签必须 4 字节对齐
        self.assertEqual(capture.labels["sample_period"] % 4, 0)

    def test_offsets_grow_with_reserve(self):
        parsed = revised_file()
        section = parsed.section("capture")
        encodings = {id(item): "jmpShort" for item in section.items
                     if item.mnemonic == "jmp"}
        _, size, _ = compute_offsets(self.spec, section, encodings)
        base = parse_text("p.s", "section capture window\nstart_capture: jmp finish\n"
                                 "early: jmp common_return\nfinish: ret\n"
                                 "pool align 4\nsample_period: byte 11\n")
        _, base_size, _ = compute_offsets(
            self.spec, base.section("capture"),
            {id(i): "jmpShort" for i in base.section("capture").items
             if i.mnemonic == "jmp"})
        # 修订版把 3 个 nop 换成 reserve 14，段显著变长
        self.assertGreater(size, base_size)


class OverlayIsolationTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)

    def test_jump_between_alternate_overlays_is_rejected(self):
        attacker = parse_text(
            "bad.s",
            "section capture window\n"
            "import calibrate_end\n"
            "start: jmp calibrate_end\n"
            "ret\n")
        with self.assertRaises(LinkError) as ctx:
            link(self.spec, "wide", [boot_file(), attacker, page_file()])
        self.assertIn("overlay", str(ctx.exception))

    def test_undefined_reference_is_rejected(self):
        broken = parse_text("b.s", "section code\nx: jmp nowhere\n")
        with self.assertRaises(LinkError):
            link(self.spec, "wide", [broken])

    def test_import_without_export_is_rejected(self):
        provider = parse_text("p.s", "section code\nfoo: ret\n")
        consumer = parse_text("c.s", "section code\nimport foo\nbar: jmp foo\n")
        with self.assertRaises(LinkError):
            link(self.spec, "wide", [provider, consumer])


class ConstraintDiagnosisTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)

    def test_narrow_cannot_fit_revised_image_names_constraint(self):
        with self.assertRaises(LayoutError) as ctx:
            link(self.spec, "narrow", [boot_file(), revised_file()])
        codes = {v.code for v in ctx.exception.violations}
        self.assertIn("region_overflow", codes)
        overflow = [v for v in ctx.exception.violations
                    if v.code == "region_overflow"]
        # 必须指出是哪个 overlay 段被哪项容量约束堵住
        blocked = {v.section for v in overflow}
        self.assertTrue({"capture", "calibrate"} & blocked)
        for violation in overflow:
            self.assertEqual(violation.region, "window")
            self.assertIsNotNone(violation.limit)
            self.assertGreater(violation.actual, violation.limit)

    def test_wide_accepts_revised_image(self):
        layout = link(self.spec, "wide", [boot_file(), revised_file()])
        self.assertEqual(layout.address_of("irq"), 12)
        self.assertEqual(layout.address_of("data_table"), 192)

    def test_duplicate_symbol_definition_rejected(self):
        a = parse_text("a.s", "section code\nfoo: ret\n")
        b = parse_text("b.s", "section code\nfoo: nop\n")
        with self.assertRaises(LinkError):
            build_symbol_table([a, b])


if __name__ == "__main__":
    unittest.main()
