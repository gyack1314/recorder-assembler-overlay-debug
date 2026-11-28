"""断点重绑定与源码回溯测试。"""
import unittest

from benchasm.build import build_manifest
from benchasm.debugmap import lookup_source, rebind_breakpoint
from benchasm.model import parse_spec
from benchasm.parser import parse_text

from tests.fixtures import (BOOT_TEXT, PAGE_TEXT, REVISED_TEXT, SPEC_DICT,
                            boot_file, page_file, revised_file)


def _same_path_revised():
    """把修订版内容标记为与基线同一路径，模拟同一源文件被修改后重编。"""
    return parse_text("src/page.s", REVISED_TEXT)


def _same_path_boot():
    from benchasm.parser import parse_text as _parse
    return _parse("src/boot.s", BOOT_TEXT)


class RebindTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)
        self.base = build_manifest(
            self.spec, "wide", [boot_file(), page_file()]).manifest
        self.changed = build_manifest(
            self.spec, "wide",
            [_same_path_boot(), _same_path_revised()]).manifest

    def test_same_action_survives_relaxation_and_pool_moves(self):
        # start_capture 的 jmp 在两版中都是第 4 行同一语义动作；
        # 修订版 reserve 扩大把后续地址推后，但动作身份与源位置不变。
        binding = rebind_breakpoint(self.base, self.changed,
                                    "src/page.s", 4)
        self.assertEqual(binding.status, "same")
        self.assertEqual(len(binding.locations), 1)
        self.assertEqual(binding.locations[0]["mnemonic"], "jmp")

    def test_relaxation_changes_address_but_keeps_binding(self):
        binding = rebind_breakpoint(self.base, self.changed,
                                    "src/page.s", 4)
        base_addr = next(r["address"] for r in self.base["line_table"]
                         if r["file"] == "src/page.s" and r["line"] == 4)
        new_addr = binding.locations[0]["address"]
        if base_addr != new_addr:
            self.assertIn(str(new_addr), binding.reason)

    def test_instruction_replaced_by_reserve_becomes_unbound(self):
        # page.s 第 8 行在基线是 nop；同路径修订后该行区域被 reserve 取代，无指令可命中
        binding = rebind_breakpoint(self.base, self.changed,
                                    "src/page.s", 8)
        self.assertEqual(binding.status, "unbound")
        self.assertEqual(binding.locations, [])

    def test_breakpoint_on_never_instruction_line_is_unbound(self):
        # 常量池数据行不是指令
        binding = rebind_breakpoint(self.base, self.changed,
                                    "src/page.s", 13)
        self.assertEqual(binding.status, "unbound")

    def test_multi_locations_across_modes(self):
        # 同一源文件第 2 行在常驻段与 overlay 段各有一条指令：
        # 重绑定应报告 multi，并给出两个活动模式的地址。
        source = (
            "section fixed\n"
            "export irq\n"          # 第 2 行（常驻）
            "irq: ret\n"
            "section capture window\n"
            "export start_capture\n"  # 第 5 行
            "start_capture: nop\n"
        )
        # 用两段都在同一行号放指令的定制源：通过两个文件共享路径无法实现，
        # 这里直接构造 line_table 具备 resident + overlay 同址语义的清单。
        manifest = {
            "line_table": [
                {"file": "x.s", "line": 2, "address": 10, "size": 1,
                 "section": "fixed", "overlay": None, "kind": "instr",
                 "mnemonic": "ret", "action": "fixed|ret#0"},
                {"file": "x.s", "line": 2, "address": 128, "size": 1,
                 "section": "capture", "overlay": "capture", "kind": "instr",
                 "mnemonic": "nop", "action": "capture|nop#0"},
            ]
        }
        binding = rebind_breakpoint(manifest, manifest, "x.s", 2)
        self.assertEqual(binding.status, "multi")
        self.assertEqual(len(binding.locations), 2)
        modes = {loc["mode"] for loc in binding.locations}
        self.assertEqual(modes, {"resident", "capture"})


class LookupTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)
        self.manifest = build_manifest(
            self.spec, "wide", [boot_file(), page_file()]).manifest

    def test_resident_code_resolves_under_any_mount(self):
        source = lookup_source(self.manifest, 12, "capture")
        self.assertEqual(source["file"], "src/boot.s")
        self.assertEqual(source["line"], 6)
        source2 = lookup_source(self.manifest, 12, "calibrate")
        self.assertEqual(source2["line"], 6)

    def test_same_window_pc_interpreted_by_current_mount(self):
        # window 起点 128 在两个备选段里指令不同
        capture = lookup_source(self.manifest, 128, "capture")
        calibrate = lookup_source(self.manifest, 128, "calibrate")
        self.assertEqual(capture["section"], "capture")
        self.assertEqual(calibrate["section"], "calibrate")
        self.assertNotEqual(capture["line"], calibrate["line"])

    def test_unmounted_overlay_instruction_not_visible(self):
        # 137 是 capture 段 loadConst 的精确指令地址，calibrate 挂载下不可见
        self.assertIsNone(lookup_source(self.manifest, 137, "calibrate"))
        # 同一物理地址在 capture 挂载下可见
        self.assertIsNotNone(lookup_source(self.manifest, 137, "capture"))

    def test_unknown_address_returns_none(self):
        self.assertIsNone(lookup_source(self.manifest, 250, "capture"))


if __name__ == "__main__":
    unittest.main()
