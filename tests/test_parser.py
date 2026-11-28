"""解析器测试：标签、别名、段、导入导出、常量池与错误定位。"""
import unittest

from benchasm.parser import AsmError, parse_text


BOOT = """
section fixed
export irq, begin
import start_capture
begin: jmp start_capture
reserve 8
irq: mark 9
ret
section data
export data_table
data_table: byte 0
"""


class ParserTest(unittest.TestCase):
    def test_sections_labels_and_directives(self):
        parsed = parse_text("boot.s", BOOT)
        self.assertEqual([s.name for s in parsed.sections], ["fixed", "data"])
        fixed = parsed.section("fixed")
        self.assertEqual([label.name for label in fixed.labels], ["begin", "irq"])
        self.assertEqual(parsed.exports, {"irq", "begin", "data_table"})
        self.assertEqual(parsed.imports, {"start_capture"})
        kinds = [item.kind for item in fixed.items]
        self.assertIn("reserve", kinds)
        self.assertEqual(fixed.items[1].size_bytes, 8)

    def test_window_section_carries_overlay_name(self):
        text = "section capture window\nexport start_capture\nstart_capture: ret\n"
        parsed = parse_text("page.s", text)
        section = parsed.section("capture")
        self.assertEqual(section.overlay, "capture")

    def test_local_alias(self):
        text = ("alias home = finish\nsection code window\n"
                "home: nop\njmp home\n")
        parsed = parse_text("a.s", text)
        self.assertEqual(parsed.aliases, {"home": "finish"})
        jump = [item for item in parsed.sections[0].items
                if item.mnemonic == "jmp"][0]
        self.assertEqual(jump.operand, "home")

    def test_pool_alignment_item(self):
        text = "section data\nbyte 1\npool align 4\nbyte 2\n"
        parsed = parse_text("d.s", text)
        items = parsed.sections[0].items
        self.assertEqual([item.kind for item in items],
                         ["byte", "pool_align", "byte"])
        self.assertEqual(items[1].align, 4)

    def test_rejects_unknown_mnemonic_with_line(self):
        with self.assertRaises(AsmError) as ctx:
            parse_text("bad.s", "section code\nfrobnicate\n")
        self.assertEqual(ctx.exception.source, "bad.s")
        self.assertEqual(ctx.exception.line, 2)

    def test_rejects_duplicate_label(self):
        with self.assertRaises(AsmError):
            parse_text("bad.s", "section code\nfoo: nop\nfoo: ret\n")

    def test_instruction_before_section_is_rejected(self):
        with self.assertRaises(AsmError):
            parse_text("bad.s", "nop\n")


if __name__ == "__main__":
    unittest.main()
