"""使 tests 成为可导入包，并把工作区根加入 sys.path。

``python3 -m unittest discover -s tests`` 时 sys.path[0] 是 tests 目录，
工作区根（benchasm 包与 inventory.py 所在处）需要显式加入。
"""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
