"""测试夹具：直接构造与 inputs 同构的解析结果，避免测试依赖工作目录。"""
from benchasm.parser import ParsedFile, parse_text


SPEC_DICT = {
    "instruction_bytes": {
        "nop": 1, "mark": 2, "jmpShort": 2, "jmpLong": 4,
        "ret": 1, "loadConst": 3,
    },
    "boards": {
        "wide": {
            "code": [0, 120], "window": [128, 163], "data": [192, 240],
            "short": [-8, 7], "alignment": 4,
        },
        "narrow": {
            "code": [0, 44], "window": [48, 65], "data": [68, 96],
            "short": [-4, 3], "alignment": 4,
        },
    },
    "overlay": {"page": ["capture", "calibrate"]},
    "pins": {
        "wide": {"irq": 12, "data_table": 192},
        "narrow": {"irq": 12, "data_table": 68},
    },
}


BOOT_TEXT = """section fixed
export irq, begin
import start_capture
begin: jmp start_capture
reserve 8
irq: mark 9
ret
section common
export common_return
common_return: ret
section data
export data_table
data_table: byte 0
"""

PAGE_TEXT = """section capture window
export start_capture
import common_return
start_capture: jmp finish
early: jmp common_return
nop
nop
nop
finish: loadConst sample_period
mark 1
ret
pool align 4
sample_period: byte 11
section calibrate window
export calibrate_end
adjust: mark 2
jmp calibrate_end
reserve 18
calibrate_end: ret
"""

REVISED_TEXT = """section capture window
export start_capture
import common_return
start_capture: jmp finish
early: jmp common_return
reserve 14
finish: loadConst sample_period
mark 1
ret
pool align 4
sample_period: byte 11
section calibrate window
export calibrate_end
adjust: mark 2
jmp calibrate_end
reserve 18
calibrate_end: ret
"""


def boot_file() -> ParsedFile:
    return parse_text("src/boot.s", BOOT_TEXT)


def page_file() -> ParsedFile:
    return parse_text("src/page.s", PAGE_TEXT)


def revised_file() -> ParsedFile:
    return parse_text("src/page-revised.s", REVISED_TEXT)
