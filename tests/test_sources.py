"""核对资料清点与运行入口。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from inventory import check_sources


ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"


class SourceTest(unittest.TestCase):
    def test_manifest_covers_all_sources(self):
        listed = set(check_sources(INPUTS))
        files = {p.relative_to(INPUTS).as_posix() for p in INPUTS.rglob("*") if p.is_file()}
        self.assertEqual(listed, files - {"manifest.json"})

    def test_inventory_command(self):
        result = subprocess.run([sys.executable, str(ROOT / "inventory.py"), str(INPUTS)],
                                capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertEqual(result.stdout.splitlines(), list(check_sources(INPUTS)))

    def test_rejects_changed_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "manifest.json").write_text(json.dumps({"files": {"source": "0" * 64}}), encoding="utf-8")
            (root / "source").write_text("changed", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "source"):
                list(check_sources(root))
