"""vibridge call-site args must match generated callee parameter order."""

from __future__ import annotations

from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.lowering.rules.subvi import align_call_args_to_signature
from lv_trans.parser.pseudocode_parser import PseudocodeParser
from lv_trans.sdk.library import ParamSignature, SDKLibrary, SubVISignature
from lv_trans.semantic.enrich import EnrichedVI_AST


def test_align_matches_codegen_param_order():
    """Codegen sorts From/To before Value; COM Inputs may not."""
    params = [
        ParamSignature(name="component_name"),
        ParamSignature(name="Current_Edge_Index"),
        ParamSignature(name="From"),
        ParamSignature(name="To"),
        ParamSignature(name="tree_edge"),
        ParamSignature(name="type"),
        ParamSignature(name="Value"),
    ]
    wire = "type,From,To,tree_edge,Value,Current_Edge_Index,component_name"
    assert align_call_args_to_signature(wire, params) == (
        "component_name, Current_Edge_Index, From, To, tree_edge, type, Value"
    )


def test_converted_vi_signature_overwrites_com_order(tmp_path: Path):
    """After convert, SDK params must match generated def order (not COM Inputs)."""
    vi = tmp_path / "StarSim_Trans_ComponentsBundel.vi"
    vi.write_bytes(b"")
    sdk = SDKLibrary()
    # Simulate COM Inputs order (Value before From).
    sdk.subvi_signatures[str(vi.resolve()).lower()] = SubVISignature(
        path=str(vi),
        params=[
            ParamSignature(name="component_name"),
            ParamSignature(name="Current_Edge_Index"),
            ParamSignature(name="Value"),
            ParamSignature(name="From"),
        ],
    )
    sdk.add_converted_vi(
        str(vi),
        {
            "function_name": "StarSim_Trans_ComponentsBundel",
            "params": [
                {"name": "component_name", "type": "STRING"},
                {"name": "Current_Edge_Index", "type": "I32"},
                {"name": "From", "type": "I32"},
                {"name": "Value", "type": "ARRAY"},
            ],
            "returns": [{"name": "circuit_element", "type": "CLUSTER"}],
        },
        "def StarSim_Trans_ComponentsBundel():\n    pass\n",
    )
    sig = sdk.get_subvi_signature(str(vi))
    assert [p.name for p in sig.params] == [
        "component_name",
        "Current_Edge_Index",
        "From",
        "Value",
    ]



def test_align_leaves_ambiguous_blob():
    params = [ParamSignature(name="a"), ParamSignature(name="b")]
    assert align_call_args_to_signature("x, y", params) == "x, y"
    assert align_call_args_to_signature("a, b, c", params) == "a, b, c"
    assert align_call_args_to_signature("a, f(b)", params) == "a, f(b)"


def test_resistor_like_call_aligned_in_codegen(tmp_path: Path):
    bundel = tmp_path / "StarSim_Trans_ComponentsBundel.vi"
    bundel.write_bytes(b"")
    sdk = SDKLibrary()
    key = str(bundel.resolve()).lower()
    sdk.subvi_signatures[key] = SubVISignature(
        path=str(bundel),
        params=[
            ParamSignature(name="component_name"),
            ParamSignature(name="Current_Edge_Index"),
            ParamSignature(name="From"),
            ParamSignature(name="To"),
            ParamSignature(name="tree_edge"),
            ParamSignature(name="type"),
            ParamSignature(name="Value"),
        ],
        returns=[
            ParamSignature(name="circuit_element", is_indicator=True),
            ParamSignature(name="Next_Edge_index", is_indicator=True),
        ],
    )
    sdk.converted_functions[key] = {
        "function_name": "StarSim_Trans_ComponentsBundel",
        "vi_name": "StarSim_Trans_ComponentsBundel",
        "params": [
            {"name": "component_name"},
            {"name": "Current_Edge_Index"},
            {"name": "From"},
            {"name": "To"},
            {"name": "tree_edge"},
            {"name": "type"},
            {"name": "Value"},
        ],
    }

    pseudo = (
        'ctl_from=panel.addNumericControl(label="From",is_indicator=False,dtype="I32")\n'
        'ctl_to=panel.addNumericControl(label="To",is_indicator=False,dtype="I32")\n'
        'ctl_name=panel.addStringControl(label="Name",is_indicator=False)\n'
        "type=5\n"
        "From=ctl_from.t\n"
        "To=ctl_to.t\n"
        "tree_edge=None\n"
        "Value=[1.0]\n"
        "Current_Edge_Index=0\n"
        "component_name=ctl_name.t\n"
        f'circuit_element,Next_Edge_index=vibridge.subvi(r"{bundel}",'
        "type,From,To,tree_edge,Value,Current_Edge_Index,component_name)\n"
    )
    caller = tmp_path / "Caller.vi"
    caller.write_bytes(b"")
    ast = PseudocodeParser().parse(caller, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        caller,
        "Inputs:\n  From (I32)\n  To (I32)\n  Name (String)\n",
        sdk,
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "StarSim_Trans_ComponentsBundel(" in src
    call = next(ln for ln in src.splitlines() if "StarSim_Trans_ComponentsBundel(" in ln)
    # 参数按 SDK 签名顺序对齐（component_name, Current_Edge_Index, From, To,
    # tree_edge, type, Value），值经 Tick 32/36/37 折叠：
    #   component_name→name（输入别名）, Current_Edge_Index→0, type→5, tree_edge→None。
    # wire 顺序会是 (5, from_, to, None, Value, 0, name)，与此不同 → 证明对齐生效。
    assert "StarSim_Trans_ComponentsBundel(name, 0, from_, to, None, 5, Value)" in call
    # 关键：component_name(name) 排在 type(5) 之前，未沿用 vibridge 的 wire-first 顺序。
    assert call.index("name") < call.index("5")
