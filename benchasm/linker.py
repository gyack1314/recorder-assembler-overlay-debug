"""链接、段放置与跳转编码松弛。

输入若干 ``ParsedFile`` 与一块目标板，输出可生成映像的 ``Layout``。

放置规则
========
* 带 ``window`` 的段是 overlay 备选段，全部从 window 区域起点放置，共享同一物理位置；
  每个备选段独立计算尺寸，各自必须装得下。
* ``data`` 段放入 data 区域，其余常驻段放入 code 区域。
* 板卡 pins 声明的标签（如 irq、data_table）是固定承诺：标签所在段的起点被反推为
  ``pin - 标签段内偏移``，重编不得迁移；同段多个 pin 必须自洽。
* 段起点满足板卡对齐；``pool align N`` 在段内补齐。

跳转松弛
========
所有 ``jmp`` 先按短编码（2 字节）布局，位移相对下一条指令；超出板卡 short 范围
就升级为长编码（4 字节）重新布局。升级单调发生，迭代必然收敛。长编码仍不可达、
或跨 overlay 互跳，属于硬约束错误。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .model import Board, TargetSpec
from .parser import Item, ParsedFile, Section


class LinkError(ValueError):
    """链接阶段硬错误（未定义符号、跨 overlay 跳转等）。"""


@dataclass
class ConstraintViolation:
    """一项把某段堵住的具体约束。"""

    code: str
    message: str
    section: Optional[str] = None
    overlay: Optional[str] = None
    region: Optional[str] = None
    limit: Optional[int] = None
    actual: Optional[int] = None

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message}
        for key in ("section", "overlay", "region", "limit", "actual"):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        return data


class LayoutError(ValueError):
    """放置失败：携带全部约束冲突，便于指出是哪项约束堵住了哪段。"""

    def __init__(self, violations: list[ConstraintViolation]):
        self.violations = violations
        summary = "；".join(v.message for v in violations)
        super().__init__(summary)


@dataclass
class Symbol:
    name: str
    file: str
    section: str
    overlay: Optional[str]
    item_index: int
    line: int
    exported: bool


@dataclass
class PlacedEntry:
    """布局后每个条目的绝对位置与编码信息。"""

    item: Item
    address: int
    size: int
    file: str
    line: int
    mnemonic: Optional[str] = None
    encoding: Optional[str] = None      # jmp 的 jmpShort/jmpLong
    target_symbol: Optional[str] = None
    target_address: Optional[int] = None
    displacement: Optional[int] = None
    value: Optional[int] = None         # mark/byte 的数值


@dataclass
class PlacedSection:
    name: str
    file: str
    overlay: Optional[str]
    region: str
    start: int
    size: int
    entries: list[PlacedEntry] = field(default_factory=list)
    labels: dict[str, int] = field(default_factory=dict)

    @property
    def end(self) -> int:
        return self.start + self.size


@dataclass
class Layout:
    board: Board
    spec: TargetSpec
    files: list[ParsedFile]
    sections: list[PlacedSection]
    symbols: dict[str, Symbol]
    jumps: list[PlacedEntry]
    entries: list[PlacedEntry]          # 全部指令/数据条目，按地址排序视图
    image_spans: dict[str, tuple[int, int]]   # 常驻各区域与各 overlay 的占用区间

    def section_of(self, name: str) -> Optional[PlacedSection]:
        for section in self.sections:
            if section.name == name:
                return section
        return None

    def address_of(self, symbol: str) -> int:
        return self._label_addresses[symbol]

    @property
    def label_addresses(self) -> dict[str, int]:
        return self._label_addresses

    def set_label_addresses(self, value: dict[str, int]) -> None:
        self._label_addresses = value


# ---------------------------------------------------------------------------
# 符号表
# ---------------------------------------------------------------------------

def build_symbol_table(files: list[ParsedFile]) -> dict[str, Symbol]:
    symbols: dict[str, Symbol] = {}
    for parsed in files:
        for section in parsed.sections:
            for label in section.labels:
                if label.name in symbols:
                    first = symbols[label.name]
                    raise LinkError(
                        f"符号 {label.name} 重复定义：{parsed.path}:{label.line} "
                        f"与 {first.file}:{first.line}"
                    )
                symbols[label.name] = Symbol(
                    name=label.name, file=parsed.path, section=section.name,
                    overlay=section.overlay, item_index=label.item_index,
                    line=label.line, exported=label.name in parsed.exports,
                )

    # 导入必须有对应的导出定义
    for parsed in files:
        for name in parsed.imports:
            if name not in symbols:
                raise LinkError(f"{parsed.path}: 导入的符号未定义：{name}")
            if not symbols[name].exported:
                raise LinkError(
                    f"{parsed.path}: 导入 {name}，但 {symbols[name].file} 未导出它"
                )
    return symbols


def resolve_reference(parsed: ParsedFile, name: str,
                      symbols: dict[str, Symbol]) -> Symbol:
    """按 文件别名 -> 全局符号表 的顺序解析引用。"""
    canonical = parsed.aliases.get(name, name)
    if canonical not in symbols:
        raise LinkError(f"{parsed.path}: 未定义的符号引用：{name}")
    return symbols[canonical]


# ---------------------------------------------------------------------------
# 段内偏移（依赖当前跳转编码状态）
# ---------------------------------------------------------------------------

def _section_kind(section: Section) -> str:
    if section.overlay is not None:
        return "window"
    if section.name == "data":
        return "data"
    return "code"


def _instr_size(spec: TargetSpec, item: Item, encodings: dict[int, str]) -> int:
    if item.mnemonic == "jmp":
        return spec.length(encodings[id(item)])
    return spec.length(item.mnemonic)


def compute_offsets(spec: TargetSpec, section: Section,
                    encodings: dict[int, str]) -> tuple[list[int], int, dict[str, int]]:
    """返回各条目段内偏移、段总尺寸、标签段内偏移。"""
    offsets: list[int] = []
    cursor = 0
    label_offsets: dict[str, int] = {}
    label_queue = [label for label in section.labels]
    label_queue.sort(key=lambda label: label.item_index)

    for index, item in enumerate(section.items):
        while label_queue and label_queue[0].item_index == index:
            label_offsets[label_queue.pop(0).name] = cursor
        offsets.append(cursor)
        if item.kind == "instr":
            cursor += _instr_size(spec, item, encodings)
        elif item.kind == "reserve":
            cursor += item.size_bytes
        elif item.kind == "byte":
            cursor += 1
        elif item.kind == "pool_align":
            pad = (-cursor) % (item.align or 1)
            cursor += pad
        else:  # pragma: no cover - 防御性分支
            raise LinkError(f"未知条目类型：{item.kind}")

    while label_queue:  # 标签挂在段尾（理论上解析器已避免）
        label_offsets[label_queue.pop(0).name] = cursor
    return offsets, cursor, label_offsets


# ---------------------------------------------------------------------------
# 放置
# ---------------------------------------------------------------------------

def _align_up(value: int, alignment: int) -> int:
    if alignment <= 1:
        return value
    return value + ((-value) % alignment)


def _place_region(spec: TargetSpec, board: Board, region_name: str,
                  candidates: list[tuple[ParsedFile, Section, list[int], int, dict]],
                  violations: list[ConstraintViolation]) -> list[PlacedSection]:
    """在一个常驻区域内顺序放置段，优先满足 pin 反推的固定起点。"""
    region = board.region_for_section(region_name)
    placed: list[PlacedSection] = []
    occupied: list[tuple[int, int]] = []

    # 1) 带 pin 的段：pin - 标签偏移 反推起点
    pinned: list[tuple[ParsedFile, Section, list[int], int, dict]] = []
    free: list[tuple[ParsedFile, Section, list[int], int, dict]] = []
    for bundle in candidates:
        parsed, section, offsets, size, label_offsets = bundle
        pin_labels = [name for name in label_offsets if name in board.pins]
        (pinned if pin_labels else free).append(bundle)
        forced: Optional[int] = None
        for name in pin_labels:
            want = board.pins[name] - label_offsets[name]
            if forced is None:
                forced = want
            elif forced != want:
                violations.append(ConstraintViolation(
                    "pin_conflict",
                    f"段 {section.name} 的多个固定地址承诺互相冲突",
                    section=section.name, region=region_name, actual=forced,
                ))
        if forced is not None:
            start = forced
            # 固定地址承诺优先于自由放置的对齐约束：pin 反推的起点直接接受。
            if not region.contains_span(start, size):
                violations.append(ConstraintViolation(
                    "region_overflow",
                    f"段 {section.name}（{size} 字节）按固定起点 {start} 超出 "
                    f"{region_name} 区域 {region.start}..{region.end}",
                    section=section.name, region=region_name,
                    limit=region.size, actual=start + size - region.start,
                ))
            elif any(not (start + size <= lo or start >= hi) for lo, hi in occupied):
                violations.append(ConstraintViolation(
                    "overlap",
                    f"段 {section.name} 固定起点 {start} 与已放置段重叠",
                    section=section.name, region=region_name, actual=start,
                ))
            else:
                occupied.append((start, start + size))
            placed.append(_make_placed(parsed, section, region_name, start,
                                       offsets, size, label_offsets))

    # 2) 其余段按源序寻找最早的空闲对齐位置
    cursor = region.start
    for parsed, section, offsets, size, label_offsets in free:
        start = _align_up(max(cursor, region.start), board.alignment)
        while any(not (start + size <= lo or start >= hi) for lo, hi in occupied):
            start = _align_up(next(hi for lo, hi in occupied if lo <= start < hi),
                              board.alignment)
        if not region.contains_span(start, size):
            violations.append(ConstraintViolation(
                "region_overflow",
                f"段 {section.name} 需要 {size} 字节，但 {region_name} 区域 "
                f"{region.start}..{region.end} 已无足够连续空间",
                section=section.name, region=region_name,
                limit=region.size, actual=size,
            ))
            # 仍给出一个贴尾的虚拟放置，保证后续诊断完整
            start = region.end - size
        occupied.append((start, start + size))
        cursor = start + size
        placed.append(_make_placed(parsed, section, region_name, start,
                                   offsets, size, label_offsets))
    return placed


def _make_placed(parsed: ParsedFile, section: Section, region_name: str, start: int,
                 offsets: list[int], size: int,
                 label_offsets: dict[str, int]) -> PlacedSection:
    entries = [
        PlacedEntry(item=item, address=start + offsets[index],
                    size=_entry_size(item), file=parsed.path, line=item.line,
                    mnemonic=item.mnemonic if item.kind == "instr" else None,
                    value=int(item.operand) if item.kind == "byte" else None)
        for index, item in enumerate(section.items)
    ]
    return PlacedSection(
        name=section.name, file=parsed.path, overlay=section.overlay,
        region=region_name, start=start, size=size, entries=entries,
        labels={name: start + offset for name, offset in label_offsets.items()},
    )


def _entry_size(item: Item) -> int:
    if item.kind == "reserve":
        return item.size_bytes
    if item.kind == "byte":
        return 1
    if item.kind == "pool_align":
        return 0
    return 0  # 指令尺寸在链接主流程中补齐


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def link(spec: TargetSpec, board_name: str,
         files: list[ParsedFile]) -> Layout:
    if board_name not in spec.boards:
        raise LinkError(f"未知目标板：{board_name}")
    board = spec.boards[board_name]
    symbols = build_symbol_table(files)

    # 预先解析全部引用并检查 overlay 隔离：不允许跳进尚未装载的备选页
    reference_targets: dict[int, Symbol] = {}
    for parsed in files:
        for section in parsed.sections:
            for item in section.items:
                if item.kind == "instr" and item.mnemonic in ("jmp", "loadConst"):
                    target = resolve_reference(parsed, item.operand, symbols)
                    reference_targets[id(item)] = target
                    if (item.mnemonic == "jmp" and section.overlay is not None
                            and target.overlay is not None
                            and target.overlay != section.overlay):
                        raise LinkError(
                            f"{parsed.path}:{item.line}: overlay 段 {section.overlay} "
                            f"不允许跳进尚未装载的备选段 {target.overlay}（符号 {target.name}）"
                        )

    # 跳转编码迭代：初始全部短编码，越界即升级
    encodings: dict[int, str] = {}
    for parsed in files:
        for section in parsed.sections:
            for item in section.items:
                if item.kind == "instr" and item.mnemonic == "jmp":
                    encodings[id(item)] = "jmpShort"

    jumps_by_item: dict[int, PlacedEntry] = {}
    for _ in range(len(encodings) + 2):
        layout = _layout_once(spec, board, files, encodings, symbols,
                              reference_targets)
        out_of_range = [entry for entry in layout.jumps
                        if entry.encoding == "jmpShort"
                        and not (board.short_range[0] <= entry.displacement
                                 <= board.short_range[1])]
        if not out_of_range:
            _check_long_reach(board, layout)
            return layout
        for entry in out_of_range:
            encodings[id(entry.item)] = "jmpLong"
    raise LayoutError([ConstraintViolation(
        "relaxation", "跳转松弛迭代未收敛", code="relaxation")])  # pragma: no cover


def _layout_once(spec: TargetSpec, board: Board, files: list[ParsedFile],
                 encodings: dict[int, str], symbols: dict[str, Symbol],
                 reference_targets: dict[int, Symbol]) -> Layout:
    violations: list[ConstraintViolation] = []

    # 计算每个段的偏移与尺寸
    offset_info: dict[str, tuple[ParsedFile, Section, list[int], int, dict]] = {}
    for parsed in files:
        for section in parsed.sections:
            offsets, size, label_offsets = compute_offsets(spec, section, encodings)
            offset_info[section.name] = (parsed, section, offsets, size, label_offsets)

    code_bundles, data_bundles, window_bundles = [], [], []
    for parsed in files:
        for section in parsed.sections:
            bundle = offset_info[section.name]
            kind = _section_kind(section)
            if kind == "code":
                code_bundles.append(bundle)
            elif kind == "data":
                data_bundles.append(bundle)
            else:
                window_bundles.append(bundle)

    placed: list[PlacedSection] = []
    placed.extend(_place_region(spec, board, "code", code_bundles, violations))
    placed.extend(_place_region(spec, board, "data", data_bundles, violations))

    # overlay 备选段共享 window 起点，各自独立判定容量
    window = board.region_for_section("window")
    for parsed, section, offsets, size, label_offsets in window_bundles:
        if window.start % board.alignment != 0:
            violations.append(ConstraintViolation(
                "alignment", f"window 起点 {window.start} 未对齐",
                section=section.name, region="window"))
        if size > window.size:
            violations.append(ConstraintViolation(
                "region_overflow",
                f"overlay 段 {section.name} 需要 {size} 字节，超过 window 区域 "
                f"{window.start}..{window.end} 的容量 {window.size} 字节",
                section=section.name, overlay=section.overlay, region="window",
                limit=window.size, actual=size,
            ))
        pin_labels = [name for name in label_offsets if name in board.pins]
        if pin_labels:
            violations.append(ConstraintViolation(
                "pin_in_overlay",
                f"固定地址标签 {', '.join(pin_labels)} 不能位于可切换的 overlay 段",
                section=section.name, overlay=section.overlay, region="window",
            ))
        placed.append(_make_placed(parsed, section, "window", window.start,
                                   offsets, size, label_offsets))

    label_addresses: dict[str, int] = {}
    for section in placed:
        for name, address in section.labels.items():
            label_addresses[name] = address

    # 补齐指令尺寸、跳转编码与位移
    all_entries: list[PlacedEntry] = []
    jumps: list[PlacedEntry] = []
    for section in placed:
        for entry in section.entries:
            item = entry.item
            if item.kind == "instr":
                entry.size = _instr_size(spec, item, encodings)
                if item.mnemonic == "jmp":
                    target = reference_targets[id(item)]
                    entry.encoding = encodings[id(item)]
                    entry.target_symbol = target.name
                    entry.target_address = label_addresses[target.name]
                    entry.displacement = entry.target_address - (entry.address + entry.size)
                    jumps.append(entry)
                elif item.mnemonic == "loadConst":
                    target = reference_targets[id(item)]
                    entry.target_symbol = target.name
                    entry.target_address = label_addresses[target.name]
                elif item.mnemonic == "mark":
                    entry.value = int(item.operand)
            all_entries.append(entry)

    # 固定承诺复核：pin 标签必须正好落在声明地址
    for name, pin in board.pins.items():
        if name in label_addresses and label_addresses[name] != pin:
            violations.append(ConstraintViolation(
                "pin_moved",
                f"固定入口/数据 {name} 被放置到 {label_addresses[name]}，"
                f"承诺地址为 {pin}，禁止迁移",
                section=symbols[name].section, actual=label_addresses[name],
                limit=pin,
            ))

    layout = Layout(board=board, spec=spec, files=files, sections=placed,
                    symbols=symbols, jumps=jumps, entries=all_entries,
                    image_spans={})
    layout.set_label_addresses(label_addresses)
    layout.image_spans = _image_spans(placed)

    if violations:
        raise LayoutError(violations)
    return layout


def _check_long_reach(board: Board, layout: Layout) -> None:
    lo = min(region.start for region in board.regions.values())
    hi = max(region.end for region in board.regions.values())
    violations = []
    for entry in layout.jumps:
        if entry.encoding != "jmpLong":
            continue
        if not (lo <= entry.target_address < hi):
            violations.append(ConstraintViolation(
                "jump_unreachable",
                f"{entry.file}:{entry.line}: 长跳转目标 {entry.target_symbol} "
                f"地址 {entry.target_address} 超出板卡可寻址范围 {lo}..{hi}",
                section=entry.item.section, overlay=entry.item.overlay,
                actual=entry.target_address, limit=hi,
            ))
    if violations:
        raise LayoutError(violations)


def _image_spans(placed: list[PlacedSection]) -> dict[str, tuple[int, int]]:
    spans: dict[str, tuple[int, int]] = {}
    for section in placed:
        key = section.overlay if section.overlay is not None else section.region
        lo, hi = spans.get(key, (section.start, section.end))
        spans[key] = (min(lo, section.start), max(hi, section.end))
    return spans
