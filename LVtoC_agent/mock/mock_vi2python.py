"""VI2Python 伪代码生成器的最小替身。

真实 VI2Python 在 LabVIEW 内通过 VI Server / VI Scripting 读取目标 VI 的
``Diagram.AllObjs[]`` 等对象图，再按类名分发到 ``VI2Python_<Class>.vi``，
最后拼出 ``viscriptpy`` 风格的伪代码。本模块只模拟**输出契约**，供本项目
的解析/转换链在没有 LabVIEW、没有产品许可的机器上做离线回归。

它不是 VI 解析器：输入是调用方给出的对象描述，不是 ``.vi`` 文件。

证据来源（本仓库分析批次）：
- ``listdiagramobjects.vi`` 的 59 个类名分发表；
- ``VI2Python_CaseStructure`` / ``ForLoop`` / ``FlatSequence`` / ``EventStructure``
  / ``SubVI`` / ``CallLibrary`` 等处理器中的 ``add*`` 方法名与参数形态；
- ``VI2Python_oneVI.vi`` 的文件头/尾脚手架。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCAFFOLD_HEAD = (
    "# -*- coding: utf-8 -*-",
    "from viscriptpy import *",
    'VI=vi.VI("{vi_path}")',
    "main_diagram=VI.diagram",
)
SCAFFOLD_TAIL = ("VI.save()",)

# 分发表中观察到的类名（listdiagramobjects.vi）。
KNOWN_CLASSES: Tuple[str, ...] = (
    "AbstractDynamicDispatch",
    "ArrayConstant",
    "ArrayToCluster",
    "BooleanConstant",
    "BuildArray",
    "Bundler",
    "CallLibrary",
    "CaseStructure",
    "ClassSpecifierConstant",
    "ClusterConstant",
    "ColorBoxConstant",
    "ComboBoxConstant",
    "Comparison",
    "CompoundArithmetic",
    "Constant",
    "Constructor",
    "ControlReferenceConstant",
    "ControlTerminal",
    "DAQChannelNameConstant",
    "DAQmxNameConstant",
    "DigitalNumericConstant",
    "DynamicDispatchSubVI",
    "EnumConstant",
    "EventStructure",
    "ExpressionNode",
    "False",
    "FixedConstant",
    "FlatSequence",
    "FlattenString",
    "FlattenUnflattenString",
    "ForLoop",
    "FormatScanString",
    "Formula",
    "Function",
    "GenClassTagRefConstant",
    "GrowableFunction",
    "InRangeAndCoerce",
    "IndexArray",
    "Invoke",
    "Local",
    "NamedBundler",
    "NamedUnbundler",
    "PathConstant",
    "PolymorphicSubVI",
    "Property",
    "ReadWriteFile",
    "RingConstant",
    "ScriptNode",
    "Sequence",
    "StaticVIReference",
    "StringConstant",
    "SubVI",
    "Terminal",
    "TypeCast",
    "TypedRefNumConstant",
    "Unbundler",
    "VISAResourceNameConstant",
    "WhileLoop",
)

# 已从处理器字符串确认可生成 add* 调用的类。其余类名保留在 KNOWN_CLASSES，
# 渲染时显式标记为 UNSUPPORTED，绝不静默丢弃。
STRUCTURE_METHODS: Dict[str, str] = {
    "CaseStructure": "addCaseStructure",
    "ForLoop": "addForLoop",
    "WhileLoop": "addWhileLoop",
    "FlatSequence": "addFlatSequence",
    "EventStructure": "addEventStructure",
}
# 已从处理器字符串**直接确认**的节点方法。未确认的类不猜测方法名，
# 一律走显式 UNSUPPORTED；真实生成器可能输出 numpy/algorithm 级表达式，
# 而不是 add* 调用。
NODE_METHODS: Dict[str, str] = {
    "Property": "addPropertyNode",
}


@dataclass
class NodeSpec:
    """一个框图对象；``frames`` 只对结构节点有意义。"""

    kind: str
    name: str
    params: Dict[str, str] = field(default_factory=dict)
    frames: List["FrameSpec"] = field(default_factory=list)


@dataclass
class FrameSpec:
    label: str
    nodes: List[NodeSpec] = field(default_factory=list)


@dataclass
class DiagramSpec:
    nodes: List[NodeSpec] = field(default_factory=list)


@dataclass
class RenderReport:
    rendered: List[str] = field(default_factory=list)
    unsupported: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.unsupported


def _format_params(params: Mapping[str, str]) -> str:
    return ",".join("{}={}".format(key, value) for key, value in params.items())


def _render_node(
    node: NodeSpec,
    indent: int,
    report: RenderReport,
    diagram_var: str = "main_diagram",
) -> List[str]:
    prefix = " " * indent
    params = _format_params(node.params)
    if node.kind in STRUCTURE_METHODS:
        method = STRUCTURE_METHODS[node.kind]
        if node.frames:
            frame_labels = ",".join(frame.label for frame in node.frames)
            call = "{}FrameNames=[{}]".format(
                "" if not params else params + ",", frame_labels
            )
            lines = [
                "{}{}={}.{}({})".format(prefix, node.name, diagram_var, method, call)
            ]
            for index, frame in enumerate(node.frames):
                child_var = "diagram_{}_{}".format(node.name, index)
                lines.append(
                    "{}# frame {}".format(" " * (indent + 4), frame.label)
                )
                lines.append(
                    "{}{}={}.diagrams[{}]".format(
                        " " * (indent + 4), child_var, diagram_var, index
                    )
                )
                for child in frame.nodes:
                    lines.extend(
                        _render_node(child, indent + 8, report, child_var)
                    )
        else:
            lines = [
                "{}{}={}.{}({})".format(prefix, node.name, diagram_var, method, params)
            ]
        report.rendered.append(node.kind)
        return lines

    if node.kind in NODE_METHODS:
        method = NODE_METHODS[node.kind]
        line = "{}{}={}.{}({})".format(
            prefix, node.name, diagram_var, method, params
        )
        report.rendered.append(node.kind)
        return [line]

    # 诚实降级：保留位置并显式标记，不生成看似可用的调用。
    report.unsupported.append(node.kind)
    return [
        "{}# UNSUPPORTED {} ({})".format(prefix, node.kind, node.name),
        "{}pass".format(prefix),
    ]


def render_pseudo_code(
    diagram: DiagramSpec,
    *,
    vi_path: str = "Mock.vi",
) -> Tuple[str, RenderReport]:
    """渲染 ``viscriptpy`` 风格伪代码；返回文本与逐类报告。"""
    report = RenderReport()
    lines: List[str] = []
    lines.extend(line.format(vi_path=vi_path) for line in SCAFFOLD_HEAD)
    for node in diagram.nodes:
        lines.extend(_render_node(node, 4, report))
    lines.extend(SCAFFOLD_TAIL)
    return "\n".join(lines) + "\n", report


def _load_node(payload: Mapping[str, object]) -> NodeSpec:
    kind = str(payload.get("kind") or "").strip()
    if not kind:
        raise ValueError("node.kind is required")
    frames = [
        _load_frame(frame) for frame in (payload.get("frames") or [])  # type: ignore[arg-type]
    ]
    params = {
        str(key): str(value)
        for key, value in dict(payload.get("params") or {}).items()
    }
    return NodeSpec(
        kind=kind,
        name=str(payload.get("name") or "Node_{}".format(kind)),
        params=params,
        frames=frames,
    )


def _load_frame(payload: Mapping[str, object]) -> FrameSpec:
    return FrameSpec(
        label=str(payload.get("label") or "Default"),
        nodes=[
            _load_node(node) for node in (payload.get("nodes") or [])  # type: ignore[arg-type]
        ],
    )


def load_diagram(path: Path) -> DiagramSpec:
    """从 JSON 描述加载；schema 由本 mock 定义，不是 LabVIEW 格式。"""
    with Path(path).open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("diagram description must be a JSON object")
    return DiagramSpec(
        nodes=[
            _load_node(node) for node in (payload.get("nodes") or [])  # type: ignore[arg-type]
        ]
    )


def demo_diagram() -> DiagramSpec:
    """覆盖结构、节点与一个显式不支持的类。"""
    return DiagramSpec(
        nodes=[
            NodeSpec(
                kind="CaseStructure",
                name="CaseStructure_1",
                params={"selector": "flag"},
                frames=[
                    FrameSpec(
                        label="False",
                        nodes=[
                            NodeSpec(
                                kind="Property",
                                name="Property_1",
                                params={"property": '"Value"'},
                            )
                        ],
                    ),
                    FrameSpec(
                        label="True",
                        nodes=[
                            NodeSpec(
                                kind="BuildArray",
                                name="BuildArray_1",
                                params={"size": "2"},
                            )
                        ],
                    ),
                ],
            ),
            NodeSpec("ForLoop", "ForLoop_1", {"N": "10"}),
            NodeSpec("SubVI", "SubVI_1", {"path": '"Demo.vi"'}),
            # 分发表中有、但本 mock 未实现生成器的类
            NodeSpec("GrowableFunction", "GrowableFunction_1"),
        ]
    )


def write_pseudo_code(
    destination: Path,
    diagram: Optional[DiagramSpec] = None,
    *,
    vi_path: str = "Mock.vi",
) -> RenderReport:
    text, report = render_pseudo_code(diagram or demo_diagram(), vi_path=vi_path)
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return report


def _main(argv: Sequence[str]) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Render a VI2Python-style pseudo-code fixture.")
    parser.add_argument("--out", type=Path, default=None, help="output .py path")
    parser.add_argument("--graph", type=Path, default=None, help="JSON diagram description")
    parser.add_argument("--vi-path", default="Mock.vi", help="value used in vi.VI(...)")
    args = parser.parse_args(list(argv))

    diagram = load_diagram(args.graph) if args.graph else demo_diagram()
    text, report = render_pseudo_code(diagram, vi_path=args.vi_path)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        print("wrote {}".format(args.out))
    else:
        sys.stdout.write(text)
    print(
        "rendered={} unsupported={}".format(
            ",".join(report.rendered) or "-", ",".join(report.unsupported) or "-"
        ),
        file=sys.stderr,
    )
    return 0 if report.ok else 1


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))


__all__ = [
    "DiagramSpec",
    "FrameSpec",
    "KNOWN_CLASSES",
    "NodeSpec",
    "NODE_METHODS",
    "RenderReport",
    "SCAFFOLD_HEAD",
    "SCAFFOLD_TAIL",
    "STRUCTURE_METHODS",
    "demo_diagram",
    "load_diagram",
    "render_pseudo_code",
    "write_pseudo_code",
]
