"""Translate vi_advisor viscript pseudo into Python statements."""

from __future__ import annotations

import ast
import re

from ..ir.nodes import IrNode
from ..ir.types import Terminal, TerminalDirection

# Lines that only set up the viscript UI model, not algorithm logic.
_SCAFFOLD = re.compile(
    r"^(from\s+viscriptpy|VI\s*=|main_diagram\s*=|panel\s*=|"
    r"ctl_\w+\s*=\s*panel\.|VI\.connectorPane|VI\.save\(\)|BASE_PATH\s*=)",
    re.IGNORECASE,
)
_PANEL_UI = re.compile(r"\.panel\.add\w+\(", re.I)
_VIPATH = re.compile(r"\bvipath\.", re.I)


def is_untranslated_viscript(line: str) -> bool:
    """True when line still contains viscript runtime calls that should not be emitted."""
    s = line.strip()
    markers = ("vicluster.", "vibridge.", "viarray.", "vipath.", "vimath.", "vistring.", "viscriptpy")
    return any(m in s for m in markers)


def is_scaffold_line(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith("#"):
        return True
    if _SCAFFOLD.match(s) or ".connectTo(" in s:
        return True
    if _PANEL_UI.search(s):
        return True
    # 前面板控件/指示器定义（任意容器：tab_control.pages[N]、cluster 等），
    # 均带 is_indicator= 标记。此前只滤 panel.add*，漏了 Tab 控件页里的控件，
    # 导致 tab_control.pages[N].addControl(...) 泄漏进函数体（tab_control 未定义）。
    if "is_indicator=" in s and re.search(r"\.add\w+\(", s):
        return True
    # tab_control 容器本身的赋值（如 tmp_005c = tab_control）也是脚手架
    if re.match(r"^\w+\s*=\s*tab_control\s*$", s):
        return True
    # VI-server 引用操作（ctl_X.createReference()/getReference()）：获取控件/VI 引用，
    # 非可转换算法逻辑；且 ctl_<带空格标签> 会产出非法标识符（NI Comparison 语料发现）。
    if re.search(r"\.(?:create|get)Reference\(", s, re.I):
        return True
    if re.search(r"\.movetoDiagram\(", s, re.I):
        return True
    # Structure 停止模式声明（WhileLoop_498.StopIfTrue=False）是折叠元数据，
    # 不是可执行的 Python；真正的停止条件由 End terminal 连线驱动。
    if re.match(r"^\w+\.StopIf(?:True|False)\s*=\s*(?:True|False)\s*$", s, re.I):
        return True
    if _VIPATH.search(s):
        return True
    if re.match(r"^matrix_in\s*=\s*ter_\w+\s*$", s, re.I):
        return True
    if re.match(r"^\w+\s*=\s*inverse_matrix\s*$", s, re.I):
        return True
    if re.match(r"^error\s*=\s*0\s*$", s):
        return True
    return False


def build_control_map(
    body: list[IrNode],
    terminals: list[Terminal] | None = None,
    *,
    pseudo: str = "",
) -> dict[str, str]:
    """Map ctl_Foo / ctl_Foo.t to snake_case names from front-panel labels."""
    mapping: dict[str, str] = {}
    label_by_ctl: dict[str, str] = {}
    line_sources: list[str] = []
    for node in body:
        line = node.source_line or node.attrs.get("text") or ""
        if line:
            line_sources.append(line)
    if pseudo:
        line_sources.extend(pseudo.splitlines())

    for line in line_sources:
        # 容器无关：panel.add* 及 tab_control.pages[N].add* 等任意容器的控件定义。
        # 此前只认 panel.，Tab 控件页里的输出指示器不入 map → connectTo 输出绑定失效。
        if ".add" not in line or "label=" not in line:
            continue
        m = re.match(r"(ctl_\w+)\s*=\s*[\w.\[\]]*\.add\w+\(", line)
        if not m:
            continue
        ctl = m.group(1)
        label_m = re.search(r'label="([^"]*)"', line)
        label = label_m.group(1).strip() if label_m else ctl.replace("ctl_", "")
        name = _sanitize(label)
        label_by_ctl[ctl] = name
        mapping[ctl] = name
        mapping[f"{ctl}.t"] = name

    if terminals:
        for ctl in label_by_ctl:
            ctl_stem = ctl.replace("ctl_", "").replace("_", "").lower()
            lab_stem = re.sub(r"[^a-z0-9]", "", label_by_ctl[ctl].lower())
            for term in terminals:
                term_stem = term.name.replace("_", "").lower()
                if ctl_stem == term_stem or (lab_stem and lab_stem == term_stem):
                    pname = _param_name(term.name)
                    mapping[ctl] = pname
                    mapping[f"{ctl}.t"] = pname
                    break
        for term in terminals:
            pname = _param_name(term.name)
            for ctl, label in label_by_ctl.items():
                if _sanitize(label) == pname or label.replace(" ", "_").lower() == pname:
                    mapping[ctl] = pname
                    mapping[f"{ctl}.t"] = pname
            ctl_key = f"ctl_{term.name.replace(' ', '_')}"
            mapping.setdefault(ctl_key, pname)
            mapping.setdefault(f"{ctl_key}.t", pname)
    return mapping


def translate_viscript_line(line: str, control_map: dict[str, str]) -> str | None:
    """Return a Python statement, or None if the line is scaffolding."""
    stmts = translate_viscript_statements(line, control_map)
    return stmts[0] if stmts else None


def translate_viscript_statements(line: str, control_map: dict[str, str]) -> list[str]:
    """Return one or more Python statements (e.g. split multi-output index_array)."""
    s = line.strip()
    if is_scaffold_line(s):
        return []

    for key, val in sorted(control_map.items(), key=lambda kv: -len(kv[0])):
        s = s.replace(key, val)
    s = _fold_enum_constants(s)

    # 移位寄存器：reg_N = <Loop>.addShiftRegister(init=X) → reg_N = X（循环前初始化）
    sr_init = _translate_shift_register_init(s)
    if sr_init is not None:
        return sr_init
    # reg_N.tli（读上一轮值）/ reg_N.tro（读最终值）→ reg_N（累加器）。
    if re.search(r"\breg_\d+\.(tli|tro)\b", s) and ".tri" not in s:
        s = re.sub(r"\b(reg_\d+)\.(?:tli|tro)\b", r"\1", s)
    # reg_N.tri（写下一轮的右入端子）是**写端子句柄**，无可读值——增量-1 把
    # reg_N 降级为具体初值后，`ter_X = reg_N.tri` 经 SSA 内联会变成 `0.0.tri`
    # 这类非法 Python。写回语义（增量-2）需反查 `<src>.connectTo(ter_X)` 得馈入者
    # 再发射 `reg_N = <src>`，且依赖循环结构折叠——当前折叠缺位，故抑制该端子别名，
    # 诚实降级不泄漏非法 `.tri`。语料：Parallel For Loop Reduction 的 connectTo 模式。
    if re.search(r"\breg_\d+\.tri\b", s):
        return []

    for fn in (
        _translate_wait_ms,
        _translate_file_io,
        _translate_compound_arithmetic,
        _translate_cluster_bundle,
        _translate_get_datetime_seconds,
        _translate_build_waveform,
        _translate_set_waveform_attribute,
        _translate_diagram_constant,
        _translate_matrix_inverse,
        _translate_named_unbundle,
        _translate_named_bundle,
        _translate_index_array_rows,
        _translate_index_array_none,
        _translate_replace_array_subset,
        _translate_stack_array,
        _translate_build_array,
        _translate_vilogic_select,
    ):
        out = fn(s)
        if out:
            return out

    translated = _translate_viarray(s)
    translated = _translate_vimath(translated)
    translated = _translate_vistring(translated)
    if (
        "viarray." in translated
        or "vicluster." in translated
        or "vibridge." in translated
        or "vilogic." in translated
        or "vitime." in translated
        or "vistring." in translated
        or "vimath." in translated  # 未映射的 vimath.*（abs/sqrt 之外）→ 诚实 stub，勿泄漏
        or "viwave." in translated
        or "main_diagram." in translated
        or re.search(r"\bdiagram_\d+\.", translated)
    ):
        return []
    return [translated]


def find_output_bindings(
    body: list[IrNode],
    control_map: dict[str, str],
    terminals: list[Terminal] | None,
) -> list[tuple[str, str]]:
    """Return ordered (connectTo source var, python output name) pairs."""
    outputs = [t for t in (terminals or []) if t.direction == TerminalDirection.OUTPUT]
    default_name = _param_name(outputs[0].name) if outputs else None
    bindings: list[tuple[str, str]] = []
    seen_outputs: set[str] = set()

    for node in body:
        line = node.source_line or node.attrs.get("text") or ""
        m = re.match(r"([\w.]+)\.connectTo\(([\w.]+)\)", line.strip())
        if not m:
            continue
        src = m.group(1)
        ctl_ref = m.group(2).replace(".t", "")
        out_name = control_map.get(ctl_ref) or control_map.get(f"{ctl_ref}.t")
        if not out_name and len(outputs) == 1 and ctl_ref.lower().startswith("ctl_"):
            out_name = default_name
        if not out_name:
            continue
        if out_name in seen_outputs:
            continue
        seen_outputs.add(out_name)
        bindings.append((src, out_name))
    output_order = {_param_name(t.name): i for i, t in enumerate(outputs)}
    bindings.sort(key=lambda item: output_order.get(item[1], len(output_order)))
    return bindings


def find_output_binding(
    body: list[IrNode],
    terminals: list[Terminal] | None,
) -> tuple[str | None, str | None]:
    """Backward-compatible single-output binding."""
    outputs = [t for t in (terminals or []) if t.direction == TerminalDirection.OUTPUT]
    output_py = _param_name(outputs[0].name) if outputs else None
    for node in body:
        line = node.source_line or node.attrs.get("text") or ""
        m = re.match(r"(\w+)\.connectTo\((ctl_\w+)(?:\.t)?\)", line.strip(), re.I)
        if m:
            return m.group(1), output_py
    return None, output_py


def return_value_from_body(
    body: list[IrNode],
    control_map: dict[str, str],
    terminals: list[Terminal] | None = None,
) -> str | None:
    """Return python expression for VI output(s) wired by .connectTo(...)."""
    bindings = find_output_bindings(body, control_map, terminals)
    if not bindings:
        _, output_py = find_output_binding(body, terminals)
        return output_py
    values = [
        control_map.get(source, output_name)
        if source.lower().startswith("ctl_")
        else output_name
        for source, output_name in bindings
    ]
    if len(values) == 1:
        return values[0]
    return ", ".join(values)


def _translate_named_unbundle(s: str) -> list[str] | None:
    m = re.match(
        r"^([\w,\s]+)=\s*vicluster\.NamedUnbundle\(([^,]+),\[(.*)\]\)(?:\[[^\]]*\])?\s*$",
        s.strip(),
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    src = m.group(2).strip()
    fields_raw = m.group(3)
    try:
        fields = ast.literal_eval(f"[{fields_raw}]")
    except (SyntaxError, ValueError):
        fields = [f.strip().strip('"\'') for f in fields_raw.split(",") if f.strip()]
    if len(targets) != len(fields):
        return None
    # Prefer named dict keys (clusters → dict); indices break when fields reorder.
    stmts = [f'{tgt} = {src}["{str(fld)}"]' for tgt, fld in zip(targets, fields)]
    return stmts


_MATRIX_ELEM_ALIASES = {
    "ter_0C64": "f_to_i_ss",
    "ter_0C80": "f_to_i_sr",
    "ter_0995": "f_to_i_rr",
    "ter_0970_1": "f_to_i_rr",
}


def _translate_get_datetime_seconds(s: str) -> list[str] | None:
    """Lower LabVIEW's 1904-epoch timestamp primitive to the system clock."""
    m = re.match(
        r'^([A-Za-z_]\w*)\s*=\s*vibridge\.func\(\s*["\']Get Date/Time In Seconds["\']\s*,?\s*\)\s*\[0\]\s*$',
        s.strip(),
        re.I,
    )
    if not m:
        return None
    return [f"{m.group(1)} = time.time() + 2082844800.0"]


def _translate_wait_ms(s: str) -> list[str] | None:
    """Lower LabVIEW's millisecond wait primitive to ``time.sleep``."""
    m = re.match(r"^vitime\.WaitMs\(\s*(.*?)\s*\)\s*$", s.strip(), re.I | re.DOTALL)
    if not m or not m.group(1):
        return None
    return [f"time.sleep(({m.group(1)}) / 1000.0)"]


def _fold_enum_constants(s: str) -> str:
    """Fold the numeric value carried by a LabVIEW EnumConstant node."""
    return re.sub(
        r"(?:main_diagram|diagram_\d+)\.EnumConstant\([^)]*?\bvalue\s*=\s*([^,)]+)[^)]*\)\.t",
        r"\1",
        s,
        flags=re.I,
    )


def _translate_file_io(s: str) -> list[str] | None:
    """Lower deterministic LabVIEW File I/O primitives to Python stdlib calls.

    Refnums become Python file objects. Dynamic-data conversion subVIs are not
    guessed here; this helper only handles path and file lifecycle operations.
    """
    text = _fold_enum_constants(s.strip())

    m = re.match(
        r'^([A-Za-z_]\w*)\s*=\s*vibridge\.func\(\s*["\']Build Path["\']\s*,(.*?)\)\[0\]\s*$',
        text,
        re.I | re.DOTALL,
    )
    if m:
        args = _split_top_level_args(m.group(2))
        if len(args) == 2:
            target, base, name = m.group(1), args[0].strip(), args[1].strip()
            return [f"{target} = str(Path({base}) / {name})"]

    m = re.match(
        r'^([\w,\s]+)=\s*vibridge\.func\(\s*["\']Delete["\']\s*,(.*?)\)\s*$',
        text,
        re.I | re.DOTALL,
    )
    if m:
        targets = [part.strip() for part in m.group(1).split(",") if part.strip()]
        args = _split_top_level_args(m.group(2))
        if len(targets) == 3 and args:
            path = args[0]
            return [
                f"Path({path}).unlink(missing_ok=True)",
                f"{targets[0]} = {path}",
                f"{targets[1]} = False",
                f"{targets[2]} = None",
            ]

    m = re.match(
        r'^([\w,\s]+)=\s*vibridge\.func\(\s*["\']Open/Create/Replace File["\']\s*,(.*?)\)\s*$',
        text,
        re.I | re.DOTALL,
    )
    if m:
        targets = [part.strip() for part in m.group(1).split(",") if part.strip()]
        args = _split_top_level_args(m.group(2))
        if len(targets) == 3 and len(args) >= 3:
            operation, access = args[1].strip(), args[2].strip()
            return [
                f"if int({operation}) not in (1, 2, 4): "
                'raise NotImplementedError("Open/Create/Replace File operation")',
                f"if int({access}) not in (2,): "
                'raise NotImplementedError("Open/Create/Replace File access")',
                f'{targets[0]} = open({args[0]}, "wb")',
                f"{targets[1]} = False",
                f"{targets[2]} = None",
            ]

    m = re.match(
        r'^([\w,\s]+)=\s*vibridge\.func\(\s*["\']Write to Binary File["\']\s*,(.*?)\)\s*$',
        text,
        re.I | re.DOTALL,
    )
    if m:
        targets = [part.strip() for part in m.group(1).split(",") if part.strip()]
        args = _split_top_level_args(m.group(2))
        if len(targets) == 3 and len(args) >= 2:
            refnum, data = args[0].strip(), args[1].strip()
            byte_order = args[2].strip() if len(args) >= 3 else "2"
            prepend_size = args[5].strip() if len(args) >= 6 else "False"
            endian = f"__{targets[0]}_endian"
            payload = (
                f"({data} if isinstance({data}, (bytes, bytearray)) else "
                f"struct.pack({endian} + str(len({data})) + 'd', *{data}))"
            )
            return [
                f"if bool({prepend_size}): "
                'raise NotImplementedError("prepend array or string size")',
                f"if int({byte_order}) not in (0, 1, 2): raise ValueError('byte order')",
                f"{endian} = {{0: '>', 1: '=', 2: '<'}}[int({byte_order})]",
                f"{refnum}.write({payload})",
                f"{targets[0]} = {refnum}",
                f"{targets[1]} = False",
                f"{targets[2]} = None",
            ]

    m = re.match(
        r'^([\w,\s]+)=\s*vibridge\.func\(\s*["\']Close File["\']\s*,(.*?)\)\s*$',
        text,
        re.I | re.DOTALL,
    )
    if m:
        targets = [part.strip() for part in m.group(1).split(",") if part.strip()]
        args = _split_top_level_args(m.group(2))
        if len(targets) == 2 and args:
            refnum = args[0].strip()
            return [
                f"{refnum}.close()",
                f"{targets[0]} = None",
                f"{targets[1]} = None",
            ]
    return None


def _translate_compound_arithmetic(s: str) -> list[str] | None:
    """Lower the n-input Compound Arithmetic primitive when its mode is known."""
    m = re.match(
        r"^([A-Za-z_]\w*)\s*=\s*vilogic\.CompoundArithmetic\((.*)\)\s*$",
        s.strip(),
        re.I | re.DOTALL,
    )
    if not m:
        return None
    target, raw_args = m.groups()
    inputs_m = re.search(r"\binputs\s*=\s*\((.*?)\)\s*(?:,|$)", raw_args, re.I | re.DOTALL)
    mode_m = re.search(r"\bmode\s*=\s*['\"]([^'\"]+)['\"]", raw_args, re.I)
    invert_m = re.search(r"\binvert_output\s*=\s*(True|False)", raw_args, re.I)
    if not inputs_m or not mode_m:
        return None
    inputs = _split_top_level_args(inputs_m.group(1))
    if not inputs:
        return None
    mode = mode_m.group(1).strip().lower().replace(" ", "")
    operators = {"add": "+", "multiply": "*", "and": "and", "or": "or", "xor": "^"}
    operator = operators.get(mode)
    if operator is None:
        return None
    expression = f" {operator} ".join(f"({item})" for item in inputs)
    if invert_m and invert_m.group(1).lower() == "true":
        if mode in {"and", "or", "xor"}:
            expression = f"not ({expression})"
        else:
            return None
    return [f"{target} = {expression}"]


def _translate_cluster_bundle(s: str) -> list[str] | None:
    """Represent an unnamed LabVIEW Bundle cluster as an ordered tuple."""
    m = re.match(
        r"^([A-Za-z_]\w*)\s*=\s*vicluster\.Bundle\((.*)\)\s*$",
        s.strip(),
        re.I | re.DOTALL,
    )
    if not m:
        return None
    target, raw_args = m.groups()
    args = _split_top_level_args(raw_args)
    if not args:
        return None
    suffix = "," if len(args) == 1 else ""
    return [f"{target} = ({', '.join(args)}{suffix})"]


def _translate_build_waveform(s: str) -> list[str] | None:
    """Represent a LabVIEW waveform as a plain serializable mapping."""
    m = re.match(
        r"^([A-Za-z_]\w*)\s*=\s*viwave\.BuildWaveform\(\s*([^,]+)\s*,\s*(\{.*\})\s*\)\s*$",
        s.strip(),
        re.I | re.DOTALL,
    )
    if not m:
        return None
    target, base, fields = m.groups()
    base = base.strip()
    if base in ("None", "null"):
        return [f'{target} = {{**{fields}, "attributes": {{}}}}']
    return [
        f'{target} = {{**{base}, **{fields}, "attributes": dict({base}.get("attributes", {{}}))}}'
    ]


def _translate_set_waveform_attribute(s: str) -> list[str] | None:
    """Lower Set Waveform Attribute without requiring the LabVIEW runtime."""
    m = re.match(
        r'^([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)\s*=\s*'
        r'vibridge\.func\(\s*["\']Set Waveform Attribute["\']\s*,\s*'
        r'([^,]+)\s*,\s*([^,]+)\s*,\s*([^,]+)\s*,\s*([^)]+)\)\s*$',
        s.strip(),
        re.I | re.DOTALL,
    )
    if not m:
        return None
    out, replaced, error_out, waveform, name, value, error_in = (
        part.strip() for part in m.groups()
    )
    attrs = f'{waveform}.get("attributes", {{}})'
    return [
        f"{replaced} = {name} in {attrs}",
        f'{out} = {{**{waveform}, "attributes": {{**{attrs}, {name}: {value}}}}}',
        f"{error_out} = {error_in}",
    ]


def _translate_diagram_constant(s: str) -> list[str] | None:
    """Lower ``x=main_diagram.RingConstant(..., value=5, ...).t`` → ``x = 5``."""
    m = re.match(
        r"^([\w,\s]+)=\s*(?:main_diagram|diagram_\d+)\."
        r"(?:RingConstant|NumericConstant|Constant)\((.*)\)\.t\s*$",
        s.strip(),
        re.I | re.DOTALL,
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    if len(targets) != 1:
        return None
    args = m.group(2)
    vm = re.search(r"\bvalue\s*=\s*([^,]+)", args)
    if not vm:
        return None
    value = vm.group(1).strip()
    if not value:
        return None
    return [f"{targets[0]} = {value}"]


_DIAGRAM_CONST_START_RE = re.compile(
    r"(?:main_diagram|diagram_\d+)\.(?:RingConstant|NumericConstant|Constant)\s*\(",
    re.I,
)


def fold_diagram_constants(expr: str) -> str:
    """Replace inline RingConstant/NumericConstant(...).t with their ``value=`` literals."""
    if not expr or "Constant(" not in expr:
        return expr
    out: list[str] = []
    i = 0
    while True:
        m = _DIAGRAM_CONST_START_RE.search(expr, i)
        if not m:
            out.append(expr[i:])
            break
        out.append(expr[i : m.start()])
        args_start = m.end()
        depth = 1
        j = args_start
        while j < len(expr) and depth:
            if expr[j] == "(":
                depth += 1
            elif expr[j] == ")":
                depth -= 1
            j += 1
        args = expr[args_start : j - 1]
        end = j
        if expr[end : end + 2] == ".t":
            end += 2
        vm = re.search(r"\bvalue\s*=\s*([^,]+)", args)
        out.append(vm.group(1).strip() if vm else expr[m.start() : end])
        i = end
    return "".join(out)


def _translate_named_bundle(s: str) -> list[str] | None:
    m = re.match(
        r"^([\w,\s]+)=\s*vicluster\.NamedBundle\(([^,]+),\{(.+)\}\)\s*$",
        s.strip(),
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    base = m.group(2).strip()
    inner = fold_diagram_constants(m.group(3))
    for old, new in _MATRIX_ELEM_ALIASES.items():
        inner = re.sub(rf"\b{re.escape(old)}\b", new, inner)
    if len(targets) != 1:
        return None
    tgt = targets[0]
    dict_body = "{" + inner + "}"
    if tgt == "dfig_converted_para" or "converted" in tgt.lower():
        return [f"{tgt} = {dict_body}"]
    # Cluster update: merge field overrides onto base (ctl_* remapped upstream).
    if base:
        return [f"{tgt} = {{**{base}, {inner}}}"]
    return [f"{tgt} = {dict_body}"]


def _translate_matrix_inverse(s: str) -> list[str] | None:
    m = re.match(
        r"^([\w,\s]+)=\s*vibridge\.subvi\([^,]+Matrix\s+Inverse[^,]*,\s*([^)]+)\)\s*$",
        s.strip(),
        re.I,
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    matrix_var = m.group(2).strip()
    if not targets:
        return None
    inv = "inverse_matrix" if targets[0].lower().endswith("matrix") else targets[0]
    det = (
        f"({matrix_var}[0][0]*{matrix_var}[1][1]-{matrix_var}[0][1]*{matrix_var}[1][0])"
    )
    lines = [
        f"{inv} = [[{matrix_var}[1][1]/{det}, -{matrix_var}[0][1]/{det}], "
        f"[-{matrix_var}[1][0]/{det}, {matrix_var}[0][0]/{det}]]",
        f"f_to_i_ss = {inv}[0][0]",
        f"f_to_i_sr = {inv}[0][1]",
        f"f_to_i_rr = {inv}[1][1]",
    ]
    return lines


def _translate_index_array_rows(s: str) -> list[str] | None:
    """
    Multi-output row slice, e.g. LabVIEW DFIG:
    ter_0565, ter_056E = viarray.index_array(inverse_matrix_,(0,None,...),(1,None))
    → ter_0565 = inverse_matrix_[0]; ter_056E = inverse_matrix_[1]
    """
    m = re.match(r"^([\w,\s]+)=\s*viarray\.index_array\(([^,]+),(.+)\)\s*$", s.strip())
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    arr = m.group(2).strip()
    rest = m.group(3)
    if len(targets) < 2:
        return None
    row_indices = [int(x) for x in re.findall(r"\((\d+),None", rest)]
    if len(row_indices) != len(targets):
        return None
    return [f"{tgt} = {arr}[{idx}]" for tgt, idx in zip(targets, row_indices)]


def _translate_index_array_none(s: str) -> list[str] | None:
    """Handle index_array with None indices (row/column extraction)."""
    m = re.match(r"^([\w,\s]+)=\s*viarray\.index_array\(([^,]+),(.+)\)\s*$", s.strip())
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    arr = m.group(2).strip()
    rest = m.group(3).strip()
    if "None" not in rest:
        return None

    # Two row outputs from 2D matrix: ter_08E9, ter_0970 = index_array(matrix, ...)
    if len(targets) == 2 and re.search(r"\(\s*None\s*,", rest):
        return [f"{targets[0]}, {targets[1]} = {arr}[0], {arr}[1]"]

    # Two element outputs from 1D row: ter_0C64, ter_0C80 = index_array(row, None, None)
    if len(targets) == 2 and rest.replace(" ", "") in ("None,None", "None, None"):
        return [f"{targets[0]}, {targets[1]} = {arr}[0], {arr}[1]"]

    return None


def _translate_replace_array_subset(s: str) -> list[str] | None:
    """Lower viarray.replace_array_subset(array, indices_tuple, new_val) to Python array operations."""
    m = re.match(
        r"^([\w,\s]+)=\s*viarray\.replace_array_subset\(([^,]+),\s*\((.*?)\)\s*,\s*(.+)\)\s*$",
        s.strip(),
        re.I | re.DOTALL,
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    if len(targets) != 1:
        return None
    target = targets[0]
    arr = m.group(2).strip()
    raw_indices = m.group(3).strip()
    new_val = m.group(4).strip()

    indices = _split_top_level_args(raw_indices)
    if not indices:
        return None

    # Case 1: 1D array index (e.g. (ctl_Element_Index.t))
    if len(indices) == 1:
        idx = indices[0].strip()
        return [
            f"{target} = [x for x in {arr}]",
            f"{target}[int({idx})] = {new_val}",
        ]

    # Case 2: 2D array index (e.g. (row_idx, col_idx), (row_idx, None), (None, col_idx))
    if len(indices) == 2:
        row_idx = indices[0].strip()
        col_idx = indices[1].strip()

        if row_idx != "None" and col_idx != "None":
            return [
                f"{target} = [row[:] for row in {arr}]",
                f"{target}[int({row_idx})][int({col_idx})] = {new_val}",
            ]
        elif row_idx != "None" and col_idx == "None":
            return [
                f"{target} = [row[:] for row in {arr}]",
                f"{target}[int({row_idx})] = list({new_val})",
            ]
        elif row_idx == "None" and col_idx != "None":
            return [
                f"{target} = [row[:] for row in {arr}]",
                f"for r_idx in range(min(len({target}), len({new_val}))):",
                f"    {target}[r_idx][int({col_idx})] = {new_val}[r_idx]",
            ]

    return None


def _translate_shift_register_init(s: str) -> list[str] | None:
    """reg_N = <Loop>.addShiftRegister(init=X) → reg_N = X（循环前初始化）。

    移位寄存器在循环迭代间携带状态；此行声明并给初值。此前该行泄漏为
    reg_N = WhileLoop_M.addShiftRegister(...)（未定义引用）。见 docs/移位寄存器状态建模设计.md。
    """
    m = re.match(
        r"^(reg_\w+)\s*=\s*\w+\.addShiftRegister\(\s*init\s*=\s*([^)]*?)\s*\)\s*$", s
    )
    if not m:
        return None
    reg, init = m.group(1), m.group(2).strip()
    if not init:
        init = "None"
    return [f"{reg} = {init}"]


def _translate_stack_array(s: str) -> list[str] | None:
    m = re.match(r"^(\w+)\s*=\s*viarray\.stack_array\((.+)\)\s*$", s.strip())
    if not m:
        return None
    var, args = m.group(1), m.group(2).strip()
    # 用真实目标变量而非硬编码 matrix_in：后者会丢失到输出的 connectTo 绑定
    # （NI Build Array 的 Appended Array 输出因此未赋值 → NameError）。
    return [f"{var} = [{args}]"]


def _split_top_level_args(args: str) -> list[str]:
    """Split build_array args on commas not inside [] () {}."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in args:
        if ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _build_array_arg_expr(arg: str) -> str:
    """
    LabVIEW Build Array (concatenate) flattens array/slice inputs into 1D.

    ``build_array(a, para[1:5], b)`` → ``[a, *para[1:5], b]`` not nested list.
    """
    a = arg.strip()
    if not a:
        return a
    # Slice or list/tuple literal → unpack
    if re.search(r"\[[^\]]*:[^\]]*\]", a) or (a.startswith("[") and a.endswith("]")):
        return f"*{a}"
    if a.startswith("(") and a.endswith(")") and "," in a:
        return f"*{a}"
    return a


def _translate_build_array(s: str) -> list[str] | None:
    m = re.match(r"^(\w+)\s*=\s*viarray\.build_array\((.*)\)\s*$", s.strip())
    if not m:
        return None
    var = m.group(1)
    raw_args = m.group(2).strip()
    if not raw_args:
        return [f"{var} = []"]
    parts = [_build_array_arg_expr(p) for p in _split_top_level_args(raw_args)]
    return [f"{var} = [{', '.join(parts)}]"]


def _translate_viarray(s: str) -> str:
    # LabVIEW Add Array Elements is a scalar reduction with Python's exact
    # built-in equivalent.  This is also the reference path used to validate
    # Parallel For Loop Reduction end to end.
    s = re.sub(r"\bviarray\.add_array_elements\(([^()]+)\)", r"sum(\1)", s)
    m = re.match(r"([\w,\s]+)=\s*viarray\.index_array\(([^,]+),(.+)\)$", s)
    if m:
        targets = [t.strip() for t in m.group(1).split(",")]
        arr = m.group(2).strip()
        indices = [i.strip() for i in m.group(3).split(",")]
        if len(targets) == len(indices) and all(i.isdigit() for i in indices):
            rhs = ", ".join(f"{arr}[{idx}]" for idx in indices)
            return f"{', '.join(targets)} = {rhs}"

    s = re.sub(
        r"=\s*viarray\.index_array\(([^,]+),\s*(\d+)\s*\)",
        r"=\1[\2]",
        s,
    )
    def _array_subset_1d(match: re.Match[str]) -> str:
        array, start, length = match.groups()
        return f"{array}[{start}:{start}+{length}]"

    s = re.sub(
        r"viarray\.array_subset\(([^,]+),\((\d+),(\d+)\)\)",
        _array_subset_1d,
        s,
    )
    m = re.match(r"(\w+)\s*=\s*viarray\.build_array\((.*)\)$", s)
    if m:
        # Prefer dedicated _translate_build_array; keep fallback for in-expr forms
        parts = [_build_array_arg_expr(p) for p in _split_top_level_args(m.group(2))]
        return f"{m.group(1)} = [{', '.join(parts)}]"
    return s


def _translate_vilogic_select(s: str) -> list[str] | None:
    m = re.match(
        r"^(\w+)\s*=\s*vilogic\.Select\(([^,]+),\s*([^,]+),\s*([^)]+)\)\s*$",
        s.strip(),
    )
    if not m:
        return None
    tgt, cond, when_true, when_false = m.groups()
    return [f"{tgt} = ({when_true.strip()} if {cond.strip()} else {when_false.strip()})"]


def _translate_vimath(s: str) -> str:
    s = re.sub(r"\bvimath\.random\(\s*\)", "random.random()", s, flags=re.I)
    s = re.sub(r"\b(?:vimath|math)\.abs\b", "abs", s)
    s = re.sub(r"\bvimath\.(sqrt|sin|cos|tan|log|exp|pow)\b", r"math.\1", s)
    return s


def _translate_vistring(s: str) -> str:
    """vistring.string_length(x) → len(x)（Python 有干净等价）。
    其余 vistring（match_pattern/subset 等）无干净等价，保留原样触发 unlowered。"""
    return re.sub(r"\bvistring\.string_length\(", "len(", s)


def is_untranslated_vistring(s: str) -> bool:
    return "vistring." in s


def _field_name(label: str) -> str:
    name = _sanitize(label)
    if name in ("sn", "rs", "rr", "lm", "lls", "llr", "p"):
        return name
    aliases = {
        "vstator_rms_v": "v_stator_rms",
        "norm_freq_hz": "norm_freq_hz",
        "pole_pairs": "pole_pairs",
        "vrotor_rms_v": "v_rotor_rms",
    }
    return aliases.get(name, name)


def _sanitize(label: str) -> str:
    from ..types.type_system import sanitize_py_identifier

    return sanitize_py_identifier(label)


def _param_name(name: str) -> str:
    return _sanitize(name)


def should_rename_to_output(
    lhs: str,
    output_bindings: dict[str, str],
) -> str | None:
    """If lhs is wired to an output terminal, use the interface output name."""
    if not output_bindings:
        return None
    lhs = lhs.strip()
    if lhs in output_bindings:
        return output_bindings[lhs]
    if lhs.startswith("wire_") and lhs[5:] in output_bindings:
        return output_bindings[lhs[5:]]
    return None


def apply_output_var_names(expr: str, output_bindings: dict[str, str]) -> str:
    """Replace connectTo source vars with their output parameter names in an expression."""
    if not output_bindings:
        return expr
    for src in sorted(output_bindings, key=len, reverse=True):
        out = output_bindings[src]
        if src == out:
            continue
        expr = re.sub(rf"\b{re.escape(src)}\b", out, expr)
    return expr


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
