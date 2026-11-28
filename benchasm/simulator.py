"""合成板卡模拟器。

按构建清单装载映像，复刻实验台的调试会话：

* ``mount``   选择活动 overlay 页（window 物理位置在两个备选段间切换）；
* ``break``   按原始源位置（文件 + 行）下断，重编后由 ``debugmap`` 重绑定；
* ``step``    执行一条指令并回溯源码行；
* ``interrupt``  跳入共享中断入口（任何模式都必须可达），快照当前页；
* ``resume``  连续执行直到断点或 ret；
* ``inspect`` 查看 PC，并按"当前实际页"解释同一地址。

关键语义：从中断返回时，如果活动页在中断期间被切换，模拟器恢复进入中断前快照的
overlay 映射，而不是把较早的映射误认成当前页；每次 PC 解释都带 mount 上下文。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .debugmap import BreakpointBinding, lookup_source, rebind_breakpoint


class SimulatorError(RuntimeError):
    pass


@dataclass
class Breakpoint:
    source: str
    line: int
    binding: BreakpointBinding

    def active_addresses(self) -> set[int]:
        if self.binding.status == "unbound":
            return set()
        return {loc["address"] for loc in self.binding.locations}

    def hits(self, pc: int, mount: Optional[str]) -> Optional[dict]:
        for loc in self.binding.locations:
            if loc["address"] != pc:
                continue
            mode = loc["overlay"]
            if mode is None or mode == mount:
                return loc
        return None


@dataclass
class StepEvent:
    pc: int
    mount: Optional[str]
    source: Optional[dict]
    kind: str
    detail: dict = field(default_factory=dict)


class Simulator:
    def __init__(self, manifest: dict):
        self.manifest = manifest
        self.board = manifest["board"]
        self.opcodes: dict[str, int] = manifest["opcodes"]
        self._decode = {value: name for name, value in self.opcodes.items()}
        self.memory = bytearray(self._memory_size())
        # overlay 备选段共享 window 物理地址，各自保留独立页映像，
        # mount 时把对应页换入 window 区，杜绝跨页指令串读。
        self._overlay_pages: dict[str, tuple[int, bytes]] = {}
        self._window_span: Optional[tuple[int, int]] = None
        self.mounted_overlay: Optional[str] = None
        self.pc: int = manifest.get("entry") or 0
        self.halted = False
        self.marks: list[int] = []
        self.breakpoints: list[Breakpoint] = []
        self._armed = True                    # 断点武装标志；命中后解除，PC 移动后重装
        self.trace: list[StepEvent] = []
        self._irq_stack: list[int] = []          # 中断入口地址栈
        self._mount_snapshots: list[Optional[str]] = []
        self._load_blobs()
        self._mount_initial()

    # ------------------------------------------------------------------
    # 装载
    # ------------------------------------------------------------------
    def _memory_size(self) -> int:
        hi = 0
        for region in self.manifest["regions"].values():
            hi = max(hi, region[1])
        return hi

    def _load_blobs(self) -> None:
        overlay_names = {name for group in self.manifest.get("overlay_groups", [])
                         for name in group}
        for key, blob in self.manifest["blobs"].items():
            base = blob["base"]
            data = bytes.fromhex(blob["bytes"])
            if key in overlay_names:
                # 备选页不直接写入共享内存，先独立保存，mount 时换入
                self._overlay_pages[key] = (base, data)
                if self._window_span is None:
                    self._window_span = (base, base + len(data))
                else:
                    lo, hi = self._window_span
                    self._window_span = (min(lo, base), max(hi, base + len(data)))
            else:
                self.memory[base:base + len(data)] = data
        # 可执行判定：只有 line_table 中登记的指令地址可取指。
        # reserve/池填充/数据字节即使数值恰好等于某操作码也不是指令；
        # overlay 段的指令仅在该页被 mount 时可执行，未装载页落入即报错。
        self._resident_instr: set[int] = set()
        self._overlay_instr: dict[str, set[int]] = {}
        for record in self.manifest.get("line_table", []):
            if record["kind"] != "instr":
                continue
            overlay = record.get("overlay")
            if overlay is None:
                self._resident_instr.add(record["address"])
            else:
                self._overlay_instr.setdefault(overlay, set()).add(record["address"])

    def _swap_window(self, overlay: str) -> None:
        """把指定备选页换入 window 物理区。"""
        if overlay not in self._overlay_pages:
            raise SimulatorError(f"映像中没有 overlay 页：{overlay}")
        base, data = self._overlay_pages[overlay]
        # 先清零整个 window 区，再写入该页，避免上一页残留字节被误读
        lo, hi = self._window_span
        self.memory[lo:hi] = b"\x00" * (hi - lo)
        self.memory[base:base + len(data)] = data

    def _is_executable(self, pc: int) -> bool:
        if pc in self._resident_instr:
            return True
        instructions = self._overlay_instr.get(self.mounted_overlay)
        return instructions is not None and pc in instructions

    def _mount_initial(self) -> None:
        groups = self.manifest.get("overlay_groups", [])
        if groups and groups[0]:
            self.mount_page(groups[0][0], reason="初始装载默认挂载第一个备选页")

    # ------------------------------------------------------------------
    # mount 与中断
    # ------------------------------------------------------------------
    def mount_page(self, overlay: str, reason: str = "调试脚本切换活动页") -> StepEvent:
        known = {name for group in self.manifest.get("overlay_groups", [])
                 for name in group}
        if overlay not in known:
            raise SimulatorError(f"未知 overlay 页：{overlay}")
        self._swap_window(overlay)
        self.mounted_overlay = overlay
        self._armed = True
        return self._record("mount", {"overlay": overlay, "reason": reason})

    def interrupt(self, label: str = "irq") -> StepEvent:
        symbol = self.manifest["symbols"].get(label)
        if symbol is None:
            raise SimulatorError(f"共享中断入口 {label} 不在映像中")
        # 共享入口必须位于常驻段：任何模式都可达
        if symbol.get("overlay") is not None:
            raise SimulatorError(
                f"中断入口 {label} 位于 overlay 段 {symbol['overlay']}，"
                "无法保证从任何模式可达")
        self._irq_stack.append(self.pc)
        self._mount_snapshots.append(self.mounted_overlay)
        self.pc = symbol["address"]
        self._armed = True
        return self._record("interrupt", {"entry": label,
                                          "saved_pc": self._irq_stack[-1],
                                          "saved_mount": self._mount_snapshots[-1]})

    def return_from_interrupt(self) -> StepEvent:
        if not self._irq_stack:
            raise SimulatorError("没有活动的中断上下文，无法返回")
        restored_pc = self._irq_stack.pop()
        saved_mount = self._mount_snapshots.pop()
        detail = {"restored_pc": restored_pc, "mount_before_return": self.mounted_overlay,
                  "saved_mount": saved_mount}
        if saved_mount != self.mounted_overlay:
            # 中断期间页被切换：不仅恢复 mount 标志，还要把原页重新换入物理 window，
            # 否则 PC 回到 window 地址时读到的仍是切换后那一页的字节。
            detail["stale_mapping_detected"] = True
            detail["action"] = f"恢复中断前的 overlay 映射 {saved_mount} 并重载该页"
            self._swap_window(saved_mount)
            self.mounted_overlay = saved_mount
        else:
            detail["stale_mapping_detected"] = False
        self.pc = restored_pc
        self._armed = True
        return self._record("irq_return", detail)

    # ------------------------------------------------------------------
    # 断点
    # ------------------------------------------------------------------
    def set_breakpoint(self, source: str, line: int) -> Breakpoint:
        binding = rebind_breakpoint(self.manifest, self.manifest, source, line)
        point = Breakpoint(source, line, binding)
        self.breakpoints.append(point)
        self._armed = True                 # 新断点后恢复断言语义
        return point

    def _check_breakpoints(self) -> Optional[Breakpoint]:
        # 仅在"武装"状态下命中；命中后解除武装，同址 step/resume 放行执行该指令，
        # PC 离开后重新武装，再次回到该地址会重新命中。
        if not self._armed:
            return None
        for point in self.breakpoints:
            if point.hits(self.pc, self.mounted_overlay):
                return point
        return None

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def step(self) -> StepEvent:
        if self.halted:
            raise SimulatorError("映像已停止，请重新装载")
        if not self._is_executable(self.pc):
            source = lookup_source(self.manifest, self.pc, self.mounted_overlay)
            raise SimulatorError(
                f"PC={self.pc} 不是可执行指令地址（落入保留字节、数据或未映像内存）"
                + (f"，最近源码位置 {source['file']}:{source['line']}" if source else ""))
        # 断点在取指时命中：记录命中事件但不移动 PC，并解除武装；
        # 下一次 step/resume 在同址放行执行该指令，PC 移动后自动重新武装。
        point = self._check_breakpoints()
        if point is not None:
            self._armed = False
            return self._record("breakpoint_hit",
                                {"source": point.source, "line": point.line})
        opcode = self.memory[self.pc]
        name = self._decode.get(opcode)
        if name is None:
            raise SimulatorError(f"PC={self.pc} 处不是合法指令（操作码 0x{opcode:02x}）")

        if name == "nop":
            event = self._execute_simple("nop", 1)
        elif name == "ret":
            if self._irq_stack:
                event = self.return_from_interrupt()
            else:
                self.halted = True
                event = self._record("halt", {"reason": "ret 离开主流程"})
        elif name == "mark":
            value = self.memory[self.pc + 1]
            self.marks.append(value)
            event = self._execute_simple("mark", 2, value=value)
        elif name == "jmpShort":
            displacement = _signed8(self.memory[self.pc + 1])
            event = self._execute_jump(2, displacement, "jmpShort")
        elif name == "jmpLong":
            displacement = _signed24(self.memory[self.pc + 1:self.pc + 4])
            event = self._execute_jump(4, displacement, "jmpLong")
        elif name == "loadConst":
            address = int.from_bytes(self.memory[self.pc + 1:self.pc + 3], "big")
            event = self._execute_simple("loadConst", 3, const_address=address)
        else:  # pragma: no cover - 防御性分支
            raise SimulatorError(f"模拟器不支持的操作码：{name}")
        return event

    def _execute_simple(self, name: str, size: int, **detail) -> StepEvent:
        old_pc = self.pc
        self.pc += size
        self._armed = True
        return self._record(name, {"from": old_pc, **detail})

    def _execute_jump(self, size: int, displacement: int, encoding: str) -> StepEvent:
        old_pc = self.pc
        next_pc = old_pc + size
        target = next_pc + displacement
        if not (0 <= target < len(self.memory)):
            raise SimulatorError(
                f"{encoding} 越界：PC={old_pc} 位移={displacement} 目标={target}")
        self.pc = target
        self._armed = True
        return self._record(encoding, {"from": old_pc, "displacement": displacement,
                                       "target": target})

    def resume(self, max_steps: int = 10_000) -> list[StepEvent]:
        events: list[StepEvent] = []
        for _ in range(max_steps):
            if self.halted:
                events.append(self._record("halt", {"reason": "映像已停止"}))
                return events
            event = self.step()
            events.append(event)
            if event.kind == "breakpoint_hit":
                return events
            if self.halted:
                return events
        raise SimulatorError(f"连续执行超过 {max_steps} 步仍未停止，疑似失控")

    def inspect(self, name: str = "PC") -> dict:
        if name != "PC":
            raise SimulatorError(f"暂不支持的检查项：{name}")
        source = lookup_source(self.manifest, self.pc, self.mounted_overlay)
        result = {"register": "PC", "value": self.pc, "mount": self.mounted_overlay,
                  "source": source}
        self.trace.append(StepEvent(self.pc, self.mounted_overlay, source, "inspect", result))
        return result

    # ------------------------------------------------------------------
    # 溯源
    # ------------------------------------------------------------------
    def source_at_pc(self) -> Optional[dict]:
        return lookup_source(self.manifest, self.pc, self.mounted_overlay)

    def _record(self, kind: str, detail: dict) -> StepEvent:
        source = lookup_source(self.manifest, self.pc, self.mounted_overlay)
        event = StepEvent(pc=self.pc, mount=self.mounted_overlay, source=source,
                          kind=kind, detail=detail)
        self.trace.append(event)
        return event


def _signed8(value: int) -> int:
    return value - 256 if value >= 128 else value


def _signed24(raw: bytes) -> int:
    value = int.from_bytes(raw, "big", signed=False)
    return value - (1 << 24) if value >= (1 << 23) else value
