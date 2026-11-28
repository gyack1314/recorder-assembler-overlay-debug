"""断点重绑定与源码回溯映射。

断点按"原始源位置"设定。重编后逐条给出三种结论：

* ``same``       仍是同一语义动作，只有一个活动位置（地址可能因放置/常量池变化而移动）；
* ``multi``      同一源位置在多个活动模式（常驻 + 一个或多个 overlay）中各有指令地址；
* ``unbound``    旧位置上已没有可执行指令（如 nop 被 reserve 替换），无法命中。

判断身份使用构建清单 line_table 中的 ``action`` 键（段+助记符+操作数+段内序号），
与具体编码和地址无关，因此短跳升级长跳不会让断点丢失。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class BreakpointBinding:
    source: str
    line: int
    status: str                       # same | multi | unbound
    locations: list[dict]
    reason: str

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "line": self.line,
            "status": self.status,
            "locations": self.locations,
            "reason": self.reason,
        }


def _instruction_records(manifest: dict, source: str, line: int) -> list[dict]:
    return [
        record for record in manifest.get("line_table", [])
        if record["file"] == source and record["line"] == line
        and record["kind"] == "instr"
    ]


def lookup_source(manifest: dict, address: int,
                  mount: Optional[str]) -> Optional[dict]:
    """模拟器回溯：给定 PC 与当前 mount，返回对应源码位置。

    只在指令的精确起始地址命中；reserve/数据/池填充条目不是指令，不参与回溯。
    overlay 记录只在对应 mount 下可见；常驻记录任何模式可见。
    同一 PC 在两个备选段中有不同解释时，由 mount 决定取哪条。
    """
    candidates = []
    for record in manifest.get("line_table", []):
        if record["kind"] != "instr" or record["address"] != address:
            continue
        overlay = record.get("overlay")
        if overlay is None:
            candidates.append(record)
        elif overlay == mount:
            candidates.append(record)
    if not candidates:
        return None
    record = candidates[0]
    return {
        "file": record["file"],
        "line": record["line"],
        "section": record["section"],
        "overlay": record.get("overlay"),
        "address": record["address"],
        "mnemonic": record.get("mnemonic"),
        "mount": mount,
    }


def rebind_breakpoint(old_manifest: dict, new_manifest: dict,
                      source: str, line: int) -> BreakpointBinding:
    """把按旧源码位置设定的断点重新绑定到新映像。"""
    old_records = _instruction_records(old_manifest, source, line)
    if not old_records:
        return BreakpointBinding(source, line, "unbound", [],
                                 reason="旧构建在该源位置没有可执行指令，断点从未可命中")

    old_actions = {record["action"] for record in old_records}
    new_records = [
        record for record in new_manifest.get("line_table", [])
        if record["file"] == source and record["line"] == line
        and record["kind"] == "instr"
    ]

    if not new_records:
        return BreakpointBinding(source, line, "unbound", [],
                                 reason="重编后该源位置不再对应任何指令（可能被数据或保留字节替换）")

    matched = [record for record in new_records if record["action"] in old_actions]
    if not matched:
        return BreakpointBinding(
            source, line, "unbound", [],
            reason="重编后该源位置的指令动作已改变，旧断点动作不再存在")

    locations = [
        {
            "address": record["address"],
            "overlay": record.get("overlay"),
            "mode": record.get("overlay") or "resident",
            "section": record["section"],
            "mnemonic": record.get("mnemonic"),
            "action": record["action"],
        }
        for record in matched
    ]
    modes = {(loc["overlay"] or "resident") for loc in locations}
    if len(modes) > 1:
        return BreakpointBinding(
            source, line, "multi", locations,
            reason=f"同一源位置现在对应 {len(modes)} 个活动模式的指令地址，"
                   "需要按当前 mount 分别命中")
    record = matched[0]
    old_addresses = sorted(r["address"] for r in old_records
                           if r["action"] == record["action"])
    new_address = record["address"]
    if old_addresses == [new_address]:
        reason = "重编后仍对应原动作，地址未变化"
    else:
        reason = (f"重编后仍对应原动作，地址由 {old_addresses} 变为 {new_address}"
                  "（放置或常量池变化引起）")
    return BreakpointBinding(source, line, "same", locations, reason=reason)


def rebind_all(old_manifest: dict, new_manifest: dict,
               breakpoints: list[tuple[str, int]]) -> list[dict]:
    return [
        rebind_breakpoint(old_manifest, new_manifest, source, line).to_dict()
        for source, line in breakpoints
    ]
