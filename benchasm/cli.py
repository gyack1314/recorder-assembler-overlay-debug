"""命令行入口：布局查询、构建、场景回放、断点重绑定。

示例
====
``python3 -m benchasm.cli layout inputs/targets/boards.json narrow``
    先查可用布局与重定位信息（构建前）。
``python3 -m benchasm.cli build ... --out build/manifest.json``
    汇编 + 链接 + 生成可装载映像，原子落盘；约束失败时退出码为 2。
``python3 -m benchasm.cli run ... --session inputs/experiments/debug.json``
    把有效映像装入合成板卡模拟器，回放 mount/断点/单步/中断并溯源到行。
``python3 -m benchasm.cli rebind --old a.json --new b.json --break src/page.s:8``
    重编后报告断点是 same / multi / unbound。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

# 允许用 ``python3 -I benchasm/cli.py`` 直接运行：把包根目录加入导入路径
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "benchasm"

from .build import build_from_paths, write_manifest  # noqa: E402
from .debugmap import rebind_breakpoint  # noqa: E402
from .linker import LayoutError  # noqa: E402
from .model import load_spec  # noqa: E402
from .parser import parse_file  # noqa: E402
from .simulator import Simulator  # noqa: E402


def _load_session_spec(session_path: Path) -> dict:
    return json.loads(session_path.read_text(encoding="utf-8"))


def _resolve_sources(root: Path, session: dict, key: str) -> list[Path]:
    return [root / name for name in session[key]["sources"]]


def _layout_report(spec_path: Path, board_name: str) -> dict:
    spec = load_spec(spec_path)
    board = spec.boards[board_name]
    return {
        "board": board.name,
        "regions": {name: {"start": region.start, "end": region.end,
                           "size": region.size}
                    for name, region in board.regions.items()},
        "alignment": board.alignment,
        "short_range": list(board.short_range),
        "instruction_bytes": dict(spec.instruction_bytes),
        "pins": dict(board.pins),
        "overlay_groups": [list(group) for group in board.overlay_groups],
        "relocation": {
            "code_sections": "可在 code 区域内按对齐自由重定位",
            "window_sections": "overlay 备选段共享 window 起点，段内使用局部地址",
            "data_sections": "data 区域内可重定位，但 pins 声明的标签地址固定",
            "jump_displacement": "短跳相对下一条指令；越界自动松弛为 4 字长跳",
        },
    }


def cmd_layout(args: argparse.Namespace) -> int:
    report = _layout_report(Path(args.spec), args.board)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _do_build(spec_path: Path, board_name: str, root: Path,
              sources: list[str]) -> Any:
    spec = load_spec(spec_path)
    paths = [root / name for name in sources]
    return build_from_paths(spec, board_name, paths, root)


def cmd_build(args: argparse.Namespace) -> int:
    root = Path(args.root)
    try:
        result = _do_build(Path(args.spec), args.board, root, args.sources)
    except LayoutError as error:
        payload = {"board": args.board, "status": "rejected",
                   "violations": [v.to_dict() for v in error.violations]}
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    if args.out:
        write_manifest(result, args.out)
        print(json.dumps({"status": "ok", "board": args.board,
                          "manifest": str(args.out),
                          "blobs": sorted(result.blobs)}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result.manifest, ensure_ascii=False, indent=2))
    return 0


def _run_session(manifest: dict, session: list[list[str]]) -> list[dict]:
    from .simulator import SimulatorError
    sim = Simulator(manifest)
    events: list[dict] = []
    for command in session:
        op = command[0]
        try:
            if op == "mount":
                event = sim.mount_page(command[1])
            elif op == "break":
                _, source, line = command
                point = sim.set_breakpoint(source, int(line))
                events.append({
                    "op": "break", "source": source, "line": int(line),
                    "status": point.binding.status,
                    "locations": point.binding.locations,
                    "reason": point.binding.reason,
                })
                continue
            elif op == "step":
                event = sim.step()
            elif op == "interrupt":
                event = sim.interrupt(command[1])
            elif op == "resume":
                resumed = sim.resume()
                events.extend([_event_dict("resume", event) for event in resumed])
                continue
            elif op == "inspect":
                data = sim.inspect(command[1])
                events.append({"op": "inspect", **data})
                continue
            else:
                raise ValueError(f"未知会话命令：{op}")
        except SimulatorError as error:
            # 运行期错误（如落入保留字节、断点不可命中）记录为事件，回放不中断
            events.append({"op": op, "error": str(error), "pc": sim.pc,
                           "mount": sim.mounted_overlay,
                           "source": sim.source_at_pc()})
            continue
        events.append(_event_dict(op, event))
    return events


def _event_dict(op: str, event) -> dict:
    return {
        "op": op,
        "pc": event.pc,
        "mount": event.mount,
        "source": event.source,
        "detail": event.detail,
    }


def cmd_run(args: argparse.Namespace) -> int:
    root = Path(args.root)
    session = _load_session_spec(Path(args.session))
    key = args.key or "base"
    build_cfg = session[key]
    try:
        result = _do_build(Path(args.spec), build_cfg["board"], root,
                           build_cfg["sources"])
    except LayoutError as error:
        print(json.dumps({"status": "rejected", "key": key,
                          "violations": [v.to_dict() for v in error.violations]},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    events = _run_session(result.manifest, session["session"])
    report = {"status": "ok", "key": key, "board": build_cfg["board"],
              "manifest": result.manifest, "events": events}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_rebind(args: argparse.Namespace) -> int:
    old = json.loads(Path(args.old).read_text(encoding="utf-8"))
    new = json.loads(Path(args.new).read_text(encoding="utf-8"))
    output = []
    for token in args.break_:
        source, line_text = token.rsplit(":", 1)
        binding = rebind_breakpoint(old, new, source, int(line_text))
        output.append(binding.to_dict())
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def cmd_scenario(args: argparse.Namespace) -> int:
    """端到端演练 debug.json 的 base/changed/rejected 三组构建与会话。"""
    root = Path(args.root)
    session_doc = _load_session_spec(Path(args.session))
    report: dict[str, Any] = {"builds": {}, "session": None}

    for key in ("base", "changed", "rejected"):
        cfg = session_doc[key]
        try:
            result = _do_build(Path(args.spec), cfg["board"], root, cfg["sources"])
            report["builds"][key] = {
                "status": "ok", "board": cfg["board"],
                "sections": [
                    {"name": s["name"], "region": s["region"],
                     "overlay": s["overlay"], "start": s["start"], "end": s["end"]}
                    for s in result.manifest["sections"]],
                "jumps": result.manifest["jumps"],
            }
            if key == "base":
                report["session"] = _run_session(result.manifest,
                                                 session_doc["session"])
            if key == "changed":
                base_manifest = _do_build(
                    Path(args.spec), session_doc["base"]["board"], root,
                    session_doc["base"]["sources"]).manifest
                report["rebind_page_s_line_8"] = rebind_breakpoint(
                    base_manifest, result.manifest, "src/page.s", 8).to_dict()
        except LayoutError as error:
            report["builds"][key] = {
                "status": "rejected", "board": cfg["board"],
                "violations": [v.to_dict() for v in error.violations]}

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="记录板汇编布局与调试工具链")
    sub = parser.add_subparsers(dest="command", required=True)

    layout = sub.add_parser("layout", help="查询板卡布局与重定位能力")
    layout.add_argument("spec")
    layout.add_argument("board")
    layout.set_defaults(func=cmd_layout)

    build = sub.add_parser("build", help="汇编、链接并生成可装载映像清单")
    build.add_argument("--spec", required=True)
    build.add_argument("--root", required=True, help="源文件相对路径根目录")
    build.add_argument("--board", required=True)
    build.add_argument("--source", dest="sources", action="append", required=True)
    build.add_argument("--out")
    build.set_defaults(func=cmd_build)

    run = sub.add_parser("run", help="把映像装入模拟器并回放调试会话")
    run.add_argument("--spec", required=True)
    run.add_argument("--root", required=True)
    run.add_argument("--session", required=True)
    run.add_argument("--key", choices=["base", "changed", "rejected"])
    run.set_defaults(func=cmd_run)

    rebind = sub.add_parser("rebind", help="重编后重绑定源码断点")
    rebind.add_argument("--old", required=True)
    rebind.add_argument("--new", required=True)
    rebind.add_argument("--break", dest="break_", action="append", required=True,
                        help="形式：相对源路径:行号")
    rebind.set_defaults(func=cmd_rebind)

    scenario = sub.add_parser("scenario", help="端到端演练 debug.json 全部场景")
    scenario.add_argument("--spec", required=True)
    scenario.add_argument("--root", required=True)
    scenario.add_argument("--session", required=True)
    scenario.set_defaults(func=cmd_scenario)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
