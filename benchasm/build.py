"""构建编排：映像编码、构建清单与原子落盘。

映像编码（合成板卡模拟器使用的字节码，资料未规定操作码，这里在清单中完整声明）：

========== ============================================================
nop        0x00（1 字节）
ret        0x01（1 字节）
mark N     0x02 + 1 字节立即数（2 字节）
jmpShort d 0x10 + 1 字节有符号位移，位移相对下一条指令（2 字节）
jmpLong d  0x11 + 3 字节有符号位移（大端 24 位，总长 4 字节，与目标规格一致）
loadConst  0x20 + 2 字节绝对地址（3 字节）
========== ============================================================

``reserve`` 与池对齐填充均为零字节；``byte`` 写入原始数值。
构建成功才会原子替换清单文件，约束失败的更新不会触碰已交付的旧映像。
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from typing import Optional

from .linker import Layout, LayoutError, PlacedEntry, PlacedSection
from .model import TargetSpec
from .parser import ParsedFile, parse_file


OPCODES = {
    "nop": 0x00,
    "ret": 0x01,
    "mark": 0x02,
    "jmpShort": 0x10,
    "jmpLong": 0x11,
    "loadConst": 0x20,
}


@dataclass
class BuildResult:
    manifest: dict
    blobs: dict[str, bytes]          # span key（code/data/overlay 名）-> 映像字节
    manifest_path: Optional[Path] = None


def _signed(value: int, bits: int) -> int:
    mask = (1 << bits) - 1
    value &= mask
    if value >= 1 << (bits - 1):
        value -= 1 << bits
    return value


def encode_entry(entry: PlacedEntry) -> bytes:
    item = entry.item
    if item.kind == "byte":
        return bytes([entry.value & 0xFF])
    if item.kind == "reserve":
        return b"\x00" * entry.size
    if item.kind == "pool_align":
        return b""

    mnemonic = entry.mnemonic
    if mnemonic == "nop":
        return bytes([OPCODES["nop"]])
    if mnemonic == "ret":
        return bytes([OPCODES["ret"]])
    if mnemonic == "mark":
        return bytes([OPCODES["mark"], entry.value & 0xFF])
    if mnemonic == "loadConst":
        if not (0 <= entry.target_address <= 0xFFFF):
            raise LayoutError([])  # pragma: no cover - 由可达性检查先行拦截
        return bytes([OPCODES["loadConst"],
                      (entry.target_address >> 8) & 0xFF,
                      entry.target_address & 0xFF])
    if mnemonic == "jmp":
        if entry.encoding == "jmpShort":
            return bytes([OPCODES["jmpShort"], _signed(entry.displacement, 8) & 0xFF])
        # 总长 4 字节：1 字节操作码 + 3 字节有符号位移（24 位）
        return bytes([OPCODES["jmpLong"]]) + \
            int(_signed(entry.displacement, 24)).to_bytes(3, "big", signed=True)
    raise ValueError(f"无法编码的条目：{mnemonic}")  # pragma: no cover


def _build_blobs(layout: Layout) -> dict[str, bytes]:
    blobs: dict[str, bytes] = {}
    grouped: dict[str, list[PlacedSection]] = {}
    for section in layout.sections:
        key = section.overlay if section.overlay is not None else section.region
        grouped.setdefault(key, []).append(section)

    for key, sections in grouped.items():
        lo = min(section.start for section in sections)
        hi = max(section.end for section in sections)
        buffer = bytearray(hi - lo)
        for section in sections:
            for entry in section.entries:
                offset = entry.address - lo
                encoded = encode_entry(entry)
                # 按编码实际长度写入；reserve/池对齐的零填充已由 bytearray 预置
                if encoded:
                    buffer[offset:offset + len(encoded)] = encoded
        blobs[key] = bytes(buffer)
    return blobs


def _action_id(layout: Layout, entry: PlacedEntry) -> str:
    """同一语义动作的稳定身份：段 + 助记符 + 操作数 + 段内序号。

    重编后布局变化（如短跳升级长跳、池移动）不改变动作身份，
    从而断点可以判断"仍是同一动作"还是"已无法命中"。
    """
    item = entry.item
    if item.mnemonic == "jmp":
        operand = f"jmp:{entry.target_symbol}"
    elif item.mnemonic == "loadConst":
        operand = f"const:{entry.target_symbol}"
    elif item.mnemonic == "mark":
        operand = f"mark:{entry.value}"
    else:
        operand = item.mnemonic
    return f"{item.section}|{operand}"


def _line_table(layout: Layout) -> list[dict]:
    # 先在每个段内按源顺序给同身份动作编号
    seen: dict[str, int] = {}
    records: list[dict] = []
    ordered = sorted(layout.entries, key=lambda e: (e.file, e.line, e.address))
    for entry in ordered:
        if entry.item.kind == "pool_align":
            continue
        base = _action_id(layout, entry)
        ordinal = seen.get(base, 0)
        seen[base] = ordinal + 1
        action = f"{base}#{ordinal}"
        record = {
            "file": entry.file,
            "line": entry.line,
            "address": entry.address,
            "size": entry.size,
            "section": entry.item.section,
            "overlay": entry.item.overlay,
            "kind": entry.item.kind,
            "action": action,
        }
        if entry.mnemonic is not None:
            record["mnemonic"] = entry.mnemonic
        if entry.encoding is not None:
            record["encoding"] = entry.encoding
            record["displacement"] = entry.displacement
        if entry.target_symbol is not None:
            record["target"] = entry.target_symbol
            record["target_address"] = entry.target_address
        if entry.value is not None:
            record["value"] = entry.value
        records.append(record)
    return records


def build_manifest(spec: TargetSpec, board_name: str,
                   files: list[ParsedFile], sources_root: Path | None = None,
                   layout: Optional[Layout] = None) -> BuildResult:
    from .linker import link
    if layout is None:
        layout = link(spec, board_name, files)

    blobs = _build_blobs(layout)
    source_records = []
    for parsed in files:
        source_records.append({
            "path": parsed.path,
            "sha256": sha256(parsed.text.encode("utf-8")).hexdigest(),
        })

    section_records = []
    for section in layout.sections:
        section_records.append({
            "name": section.name,
            "file": section.file,
            "region": section.region,
            "overlay": section.overlay,
            "start": section.start,
            "end": section.end,
            "size": section.size,
            "labels": dict(sorted(section.labels.items())),
        })

    jump_records = [
        {
            "file": entry.file,
            "line": entry.line,
            "address": entry.address,
            "encoding": entry.encoding,
            "target": entry.target_symbol,
            "target_address": entry.target_address,
            "displacement": entry.displacement,
            "short_range": list(layout.board.short_range),
        }
        for entry in sorted(layout.jumps, key=lambda e: e.address)
    ]

    blob_records = {}
    for key, data in blobs.items():
        span = layout.image_spans[key]
        blob_records[key] = {
            "base": span[0],
            "size": len(data),
            "sha256": sha256(data).hexdigest(),
            "bytes": data.hex(),
        }

    board = layout.board
    entry_symbol = "begin" if "begin" in layout.label_addresses else None
    manifest = {
        "schema": "benchasm.build/1",
        "board": board.name,
        "opcodes": OPCODES,
        "instruction_bytes": dict(spec.instruction_bytes),
        "regions": {name: region.as_pair() for name, region in board.regions.items()},
        "alignment": board.alignment,
        "short_range": list(board.short_range),
        "pins": dict(board.pins),
        "overlay_groups": [list(group) for group in board.overlay_groups],
        "sources": source_records,
        "entry": (layout.label_addresses[entry_symbol]
                  if entry_symbol is not None else None),
        "entry_symbol": entry_symbol,
        "symbols": {
            name: {
                "address": layout.label_addresses[name],
                "file": symbol.file,
                "line": symbol.line,
                "section": symbol.section,
                "overlay": symbol.overlay,
                "exported": symbol.exported,
            }
            for name, symbol in sorted(layout.symbols.items())
        },
        "sections": section_records,
        "jumps": jump_records,
        "blobs": blob_records,
        "line_table": _line_table(layout),
    }
    return BuildResult(manifest=manifest, blobs=blobs)


def write_manifest(result: BuildResult, path: str | Path) -> Path:
    """原子写入清单：先写同目录临时文件再替换，失败不破坏旧清单。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(result.manifest, ensure_ascii=False, indent=2, sort_keys=False)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    result.manifest_path = path
    return path


def build_from_paths(spec: TargetSpec, board_name: str, source_paths: list[str | Path],
                     root: str | Path) -> BuildResult:
    files = [parse_file(path, root=root) for path in source_paths]
    return build_manifest(spec, board_name, files)
