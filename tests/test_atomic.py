"""原子落盘与失败隔离测试。"""
import json
from pathlib import Path
import tempfile
import unittest

from benchasm.build import build_manifest, write_manifest
from benchasm.linker import LayoutError
from benchasm.model import parse_spec

from tests.fixtures import SPEC_DICT, boot_file, page_file, revised_file


class AtomicWriteTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_spec(SPEC_DICT)

    def test_successful_build_writes_valid_manifest(self):
        result = build_manifest(self.spec, "wide", [boot_file(), page_file()])
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "nested" / "manifest.json"
            write_manifest(result, target)
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema"], "benchasm.build/1")
            self.assertEqual(loaded["board"], "wide")

    def test_failed_build_does_not_touch_existing_image(self):
        good = build_manifest(self.spec, "wide", [boot_file(), page_file()])
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "manifest.json"
            write_manifest(good, target)
            before = target.read_bytes()
            # 触发必然失败的构建：narrow 装不下修订映像
            with self.assertRaises(LayoutError):
                build_manifest(self.spec, "narrow",
                               [boot_file(), revised_file()])
            # 失败后旧清单字节不变，且没有遗留临时文件
            self.assertEqual(target.read_bytes(), before)
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_layout_error_carries_each_blocking_constraint(self):
        try:
            build_manifest(self.spec, "narrow",
                           [boot_file(), revised_file()])
        except LayoutError as error:
            self.assertTrue(error.violations)
            for violation in error.violations:
                self.assertTrue(violation.code)
                self.assertTrue(violation.message)
        else:  # pragma: no cover - 构建应当失败
            self.fail("narrow 修订映像应当被拒绝")


if __name__ == "__main__":
    unittest.main()
