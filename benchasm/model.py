"""目标板能力模型。

目标资料（``targets/boards.json``）声明：

* 每条指令的字节长度；``jmpShort`` 与 ``jmpLong`` 是同一条 ``jmp`` 源指令的两种编码；
* 每块板的 code / window / data 三个可放段区域（左闭右开字节区间）；
* 短跳转相对下一条指令的可达位移范围；
* 段起始对齐（以字节计）；
* overlay：window 中可共享同一物理位置的备选段组；
* 各板单独声明的保留地址（引脚承诺，如中断入口与数据表）。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json
from typing import Any, Mapping


@dataclass(frozen=True)
class Region:
    """左闭右开的字节地址区间。"""

    name: str
    start: int
    end: int

    @property
    def size(self) -> int:
        return self.end - self.start

    def contains(self, address: int) -> bool:
        return self.start <= address < self.end

    def contains_span(self, start: int, size: int) -> bool:
        return self.start <= start and start + size <= self.end

    def as_pair(self) -> list[int]:
        return [self.start, self.end]


@dataclass(frozen=True)
class Board:
    """一块具体控制板的布局能力。"""

    name: str
    regions: Mapping[str, Region]
    short_range: tuple[int, int]
    alignment: int
    pins: Mapping[str, int]
    overlay_groups: tuple[tuple[str, ...], ...]

    def region_for_section(self, section_kind: str) -> Region:
        if section_kind not in self.regions:
            raise KeyError(f"板 {self.name} 没有区域：{section_kind}")
        return self.regions[section_kind]

    def overlay_of(self, overlay: str | None) -> tuple[str, ...] | None:
        if overlay is None:
            return None
        for group in self.overlay_groups:
            if overlay in group:
                return group
        return None

    def pin_address(self, label: str) -> int | None:
        return self.pins.get(label)


@dataclass(frozen=True)
class TargetSpec:
    """整份目标资料：指令长度表与全部板卡。"""

    instruction_bytes: Mapping[str, int]
    boards: Mapping[str, Board]

    def length(self, mnemonic: str) -> int:
        return self.instruction_bytes[mnemonic]

    @property
    def short_size(self) -> int:
        return self.instruction_bytes["jmpShort"]

    @property
    def long_size(self) -> int:
        return self.instruction_bytes["jmpLong"]


def load_spec(path: str | Path) -> TargetSpec:
    """从 JSON 资料读取目标规格。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_spec(raw)


def parse_spec(raw: Mapping[str, Any]) -> TargetSpec:
    instruction_bytes: dict[str, int] = dict(raw["instruction_bytes"])
    for required in ("jmpShort", "jmpLong"):
        if required not in instruction_bytes:
            raise ValueError(f"目标资料缺少指令长度：{required}")

    overlay_cfg = raw.get("overlay", {})
    overlay_groups = tuple(tuple(group) for group in overlay_cfg.values())
    pins_all = raw.get("pins", {})

    boards: dict[str, Board] = {}
    for name, cfg in raw["boards"].items():
        regions = {
            region_name: Region(region_name, int(pair[0]), int(pair[1]))
            for region_name, pair in cfg.items()
            if region_name in ("code", "window", "data")
        }
        for required_region in ("code", "window", "data"):
            if required_region not in regions:
                raise ValueError(f"板 {name} 缺少区域：{required_region}")
        short_lo, short_hi = cfg["short"]
        boards[name] = Board(
            name=name,
            regions=regions,
            short_range=(int(short_lo), int(short_hi)),
            alignment=int(cfg["alignment"]),
            pins={key: int(value) for key, value in pins_all.get(name, {}).items()},
            overlay_groups=overlay_groups,
        )

    return TargetSpec(instruction_bytes=instruction_bytes, boards=boards)
