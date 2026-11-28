"""合成板卡模拟器测试：执行、换页、中断映射安全与断点。"""
import unittest

from benchasm.build import build_manifest
from benchasm.model import parse_spec
from benchasm.simulator import Simulator, SimulatorError

from tests.fixtures import SPEC_DICT, boot_file, page_file, revised_file


class ExecutionTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)
        self.manifest = build_manifest(
            self.spec, "wide", [boot_file(), page_file()]).manifest
        self.sim = Simulator(self.manifest)

    def test_initial_mount_loads_first_overlay(self):
        self.assertEqual(self.sim.mounted_overlay, "capture")

    def test_long_jump_reaches_window(self):
        self.sim.mount_page("capture")
        event = self.sim.step()       # begin: jmp start_capture
        self.assertEqual(event.pc, 128)
        self.assertEqual(event.source["section"], "capture")

    def test_mount_swap_changes_window_bytes(self):
        self.sim.mount_page("capture")
        capture_opcode = self.sim.memory[128]
        self.sim.mount_page("calibrate")
        calibrate_opcode = self.sim.memory[128]
        self.assertNotEqual(capture_opcode, calibrate_opcode)

    def test_reserve_is_not_executable(self):
        # begin 跳到 window，但若 PC 被置入固定段保留区必须报错
        self.sim.pc = 4
        with self.assertRaises(SimulatorError):
            self.sim.step()

    def test_unknown_overlay_rejected(self):
        with self.assertRaises(SimulatorError):
            self.sim.mount_page("nonexistent")


class BreakpointTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)
        self.manifest = build_manifest(
            self.spec, "wide", [boot_file(), page_file()]).manifest

    def test_resume_stops_at_source_breakpoint(self):
        sim = Simulator(self.manifest)
        sim.mount_page("capture")
        point = sim.set_breakpoint("src/page.s", 9)
        self.assertEqual(point.binding.status, "same")
        events = sim.resume()
        self.assertEqual(events[-1].kind, "breakpoint_hit")
        self.assertEqual(sim.pc, 137)
        # 停下后单步放行该指令
        event = sim.step()
        self.assertEqual(event.kind, "loadConst")
        self.assertEqual(sim.pc, 140)

    def test_breakpoint_only_hits_in_matching_mount(self):
        sim = Simulator(self.manifest)
        sim.mount_page("calibrate")
        sim.set_breakpoint("src/page.s", 9)   # capture 专属地址
        # 在 calibrate 下该断点无活动地址，不会命中
        sim.pc = 128
        self.assertIsNone(sim._check_breakpoints())


class InterruptMappingTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)
        self.manifest = build_manifest(
            self.spec, "wide", [boot_file(), page_file()]).manifest

    def test_interrupt_entry_reachable_from_any_mount(self):
        sim = Simulator(self.manifest)
        for overlay in ("capture", "calibrate"):
            sim.mount_page(overlay)
            event = sim.interrupt("irq")
            self.assertEqual(event.pc, 12)
            # 共享入口位于常驻段
            self.assertIsNone(event.source["overlay"])
            sim.return_from_interrupt()

    def test_return_restores_pc_and_reloads_correct_page(self):
        sim = Simulator(self.manifest)
        sim.mount_page("capture")
        sim.pc = 140
        sim.interrupt("irq")
        sim.mount_page("calibrate")
        # 此时 window 物理区是 calibrate 的字节
        calibrate_hex = self.manifest["blobs"]["calibrate"]["bytes"][:4]
        self.assertEqual(sim.memory[128:130].hex(), calibrate_hex)
        event = sim.return_from_interrupt()
        self.assertTrue(event.detail["stale_mapping_detected"])
        self.assertEqual(sim.pc, 140)
        self.assertEqual(sim.mounted_overlay, "capture")
        # 物理 window 已重载 capture 页，140 处恢复为 mark 指令
        self.assertEqual(sim.memory[140], self.manifest["opcodes"]["mark"])

    def test_full_resume_across_interrupt_keeps_mapping(self):
        sim = Simulator(self.manifest)
        sim.mount_page("capture")
        sim.set_breakpoint("src/page.s", 9)
        sim.resume()                 # 停在 137
        sim.step()                   # loadConst -> 140
        sim.interrupt("irq")
        sim.mount_page("calibrate")
        events = sim.resume()         # irq mark/ret -> 返回 -> 继续到 halt
        kinds = [event.kind for event in events]
        self.assertIn("irq_return", kinds)
        # 返回后 mount 必须是中断前的 capture，而非 calibrate
        self.assertEqual(sim.mounted_overlay, "capture")
        self.assertTrue(sim.halted)


class RejectedImageTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)

    def test_narrow_revised_build_fails_before_simulation(self):
        from benchasm.linker import LayoutError
        with self.assertRaises(LayoutError):
            build_manifest(self.spec, "narrow",
                           [boot_file(), revised_file()])


if __name__ == "__main__":
    unittest.main()
