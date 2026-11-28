"""汇编源解析器。

支持研究组记法：

``section 名称 [window]``
    声明命名段；带 ``window`` 的段属于 overlay 备选段，只能放进 window 区域，
    段名本身即 overlay 名（如 capture/calibrate）。
``export a, b`` / ``import a, b``
    跨文件符号的导出与导入。
``名称:``  标签；``alias 本地名 = 外部名``  局部别名（仅本文件可见）。
指令    nop / ret / mark 立即数 / jmp 符号 / loadConst 符号
伪指令  reserve N（保留 N 字节，不产生可执行指令）
        byte N（常量池/数据字节）
        pool align N（随后池数据按 N 对齐，产生填充）

解析只做词法与浅层检查，符号解析、放置与编码由 ``linker`` 完成。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


INSTRUCTIONS = ("nop", "mark", "jmp", "loadConst", "ret")
NO_OPERAND = ("nop", "ret")


class AsmError(ValueError):
    """汇编源错误，带文件与行号。"""

    def __init__(self, source: str, line: int, message: str):
        super().__init__(f"{source}:{line}: {message}")
        self.source = source
        self.line = line


@dataclass
class Item:
    """一行源对应的原子条目（指令、保留字节、数据字节或池对齐）。"""

    kind: str                      # instr | reserve | byte | pool_align
    line: int
    mnemonic: Optional[str] = None     # kind == instr 时的助记符
    operand: Optional[str] = None      # mark 的立即数或引用符号名
    operand_is_number: bool = False
    size_bytes: int = 0                # reserve/byte 的字节数；指令在链接时定长
    align: Optional[int] = None        # pool_align 的对齐值
    section: str = ""
    overlay: Optional[str] = None


@dataclass
class Label:
    name: str
    line: int
    item_index: int               # 指向段内条目序号


@dataclass
class Section:
    name: str
    overlay: Optional[str]
    line: int
    items: list[Item] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)


@dataclass
class ParsedFile:
    path: str                     # 相对资料根的 POSIX 路径
    text: str
    sections: list[Section]
    exports: set[str]
    imports: set[str]
    aliases: dict[str, str]       # 本地别名 -> 规范符号名

    def section(self, name: str) -> Optional[Section]:
        for section in self.sections:
            if section.name == name:
                return section
        return None


def _split_names(token: str) -> list[str]:
    return [part.strip() for part in token.split(",") if part.strip()]


def parse_text(path: str, text: str) -> ParsedFile:
    sections: list[Section] = []
    exports: set[str] = set()
    imports: set[str] = set()
    aliases: dict[str, str] = {}
    current: Optional[Section] = None
    # 文件内唯一标签表，供重复定义检查
    local_labels: set[str] = set()

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        # 分号与井号起均为注释；去掉注释后按空白切词
        line = raw_line.split(";", 1)[0]
        line = line.split("#", 1)[0].strip()
        if not line:
            continue

        # 标签允许与代码同行：``name: jmp target``
        label_name: Optional[str] = None
        if ":" in line and not line.startswith(("section ", "export ", "import ", "alias ")):
            head, rest = line.split(":", 1)
            head = head.strip()
            if head and all(ch.isalnum() or ch == "_" for ch in head):
                label_name = head
                line = rest.strip()
                if not line:
                    # 纯标签行：挂到下一条目（段当前长度处）
                    if current is None:
                        raise AsmError(path, line_no, "标签出现在任何 section 之前")
                    if label_name in local_labels:
                        raise AsmError(path, line_no, f"标签重复定义：{label_name}")
                    local_labels.add(label_name)
                    current.labels.append(
                        Label(label_name, line_no, len(current.items))
                    )
                    continue

        tokens = line.split()
        head = tokens[0]

        if head == "section":
            if len(tokens) < 2:
                raise AsmError(path, line_no, "section 缺少名称")
            name = tokens[1]
            overlay: Optional[str] = None
            if len(tokens) >= 3:
                if tokens[2] != "window":
                    raise AsmError(path, line_no, f"未知 section 修饰：{tokens[2]}")
                overlay = name
            if any(section.name == name for section in sections):
                raise AsmError(path, line_no, f"section 重复声明：{name}")
            current = Section(name=name, overlay=overlay, line=line_no)
            sections.append(current)
            continue

        if head == "export":
            if len(tokens) < 2:
                raise AsmError(path, line_no, "export 缺少符号")
            exports.update(_split_names(line[len("export"):]))
            continue

        if head == "import":
            if len(tokens) < 2:
                raise AsmError(path, line_no, "import 缺少符号")
            imports.update(_split_names(line[len("import"):]))
            continue

        if head == "alias":
            # alias local = canonical
            if "=" not in line:
                raise AsmError(path, line_no, "alias 需要 '=' 形式：alias 本地名 = 符号")
            left, right = line[len("alias"):].split("=", 1)
            local, canonical = left.strip(), right.strip()
            if not local or not canonical:
                raise AsmError(path, line_no, "alias 名称不能为空")
            if local in aliases:
                raise AsmError(path, line_no, f"别名重复定义：{local}")
            aliases[local] = canonical
            continue

        if current is None:
            raise AsmError(path, line_no, "指令出现在任何 section 之前")

        if head == "reserve":
            if len(tokens) != 2 or not tokens[1].isdigit():
                raise AsmError(path, line_no, "reserve 需要非负整数字节数")
            item = Item(kind="reserve", line=line_no, size_bytes=int(tokens[1]),
                        section=current.name, overlay=current.overlay)
        elif head == "byte":
            if len(tokens) != 2 or not tokens[1].lstrip("-").isdigit():
                raise AsmError(path, line_no, "byte 需要整数初值")
            item = Item(kind="byte", line=line_no, size_bytes=1,
                        operand=tokens[1], operand_is_number=True,
                        section=current.name, overlay=current.overlay)
        elif head == "pool":
            if len(tokens) != 3 or tokens[1] != "align" or not tokens[2].isdigit():
                raise AsmError(path, line_no, "池对齐写法：pool align N")
            item = Item(kind="pool_align", line=line_no, align=int(tokens[2]),
                        section=current.name, overlay=current.overlay)
        elif head in INSTRUCTIONS:
            item = _parse_instruction(path, line_no, tokens, current)
        else:
            raise AsmError(path, line_no, f"未知助记符或伪指令：{head}")

        index = len(current.items)
        current.items.append(item)
        if label_name is not None:
            if label_name in local_labels:
                raise AsmError(path, line_no, f"标签重复定义：{label_name}")
            local_labels.add(label_name)
            current.labels.append(Label(label_name, line_no, index))

    if not sections:
        raise AsmError(path, 1, "源文件没有任何 section")
    return ParsedFile(path=path, text=text, sections=sections,
                      exports=exports, imports=imports, aliases=aliases)


def _parse_instruction(path: str, line_no: int, tokens: list[str],
                       current: Section) -> Item:
    head = tokens[0]
    if head in NO_OPERAND:
        if len(tokens) != 1:
            raise AsmError(path, line_no, f"{head} 不接受操作数")
        return Item(kind="instr", line=line_no, mnemonic=head,
                    section=current.name, overlay=current.overlay)

    if len(tokens) != 2:
        raise AsmError(path, line_no, f"{head} 需要恰好一个操作数")
    operand = tokens[1]

    if head == "mark":
        if not operand.lstrip("-").isdigit():
            raise AsmError(path, line_no, "mark 操作数必须是整数")
        return Item(kind="instr", line=line_no, mnemonic=head,
                    operand=operand, operand_is_number=True,
                    section=current.name, overlay=current.overlay)

    if head in ("jmp", "loadConst"):
        if not all(ch.isalnum() or ch == "_" for ch in operand):
            raise AsmError(path, line_no, f"{head} 操作数必须是符号名：{operand}")
        return Item(kind="instr", line=line_no, mnemonic=head,
                    operand=operand, operand_is_number=False,
                    section=current.name, overlay=current.overlay)

    raise AsmError(path, line_no, f"未知指令：{head}")


def parse_file(path: str | Path, root: str | Path | None = None) -> ParsedFile:
    """读取并解析源文件。

    ``root`` 给定时，记录相对 root 的 POSIX 路径，保证多机构建可复现。
    """
    source_path = Path(path)
    text = source_path.read_text(encoding="utf-8")
    if root is not None:
        rel = source_path.resolve().relative_to(Path(root).resolve()).as_posix()
    else:
        rel = source_path.name
    return parse_text(rel, text)
