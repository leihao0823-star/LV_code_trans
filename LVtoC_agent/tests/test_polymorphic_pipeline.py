"""Polymorphic subVI calls flow through parser → deps → IR → codegen.

``vibridge.polymorphicSubVI`` used to fall through to ``_ASSIGN_RE`` and become a
plain ASSIGN, so the callee never reached ``subvi_dependencies`` and the raw
``vibridge`` call leaked into generated Python.  ``selection=N`` is fixed at
extraction time, so the dispatch is resolved statically to one instance VI.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lv_trans.ast.models import OpKind
from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.desktop_tools import discover_existing_subvi_paths
from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.parser.pseudocode_parser import PseudocodeParser
from lv_trans.sdk import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST

_INSTANCES = ["Save_I32.vi", "Save_I32_Array.vi", "Save_SGL.vi"]


def _pascal_table(names):
    """Instance names as LabVIEW stores them: length byte + ASCII body."""

    blob = b"RSRC"
    for name in names:
        raw = name.encode()
        blob += bytes([len(raw)]) + raw
    return blob


@pytest.fixture
def tree(tmp_path):
    method = tmp_path / "Method"
    subvis = tmp_path / "subVIs"
    method.mkdir()
    subvis.mkdir()
    wrapper = method / "SaveTo_I32Data.vi"
    wrapper.write_bytes(_pascal_table(_INSTANCES))
    for name in _INSTANCES:
        (subvis / name).write_bytes(b"RSRC")
    caller = method / "Caller.vi"
    caller.write_bytes(b"RSRC")
    return caller, wrapper, subvis


def _pseudo(wrapper: Path, selection: int = 1) -> str:
    return (
        'raw_out=vibridge.polymorphicSubVI(r"{}",selection={},'
        "inputs=[raw_in,type_index,value,mode])\n".format(wrapper, selection)
    )


def test_parser_emits_polymorphic_node_with_resolved_instance(tree):
    caller, wrapper, subvis = tree
    ast = PseudocodeParser().parse(caller, _pseudo(wrapper))

    op = next(o for o in ast.operations if o.op_kind == OpKind.POLYMORPHIC_SUBVI_CALL)
    assert op.attrs["selection"] == 1
    assert op.attrs["callee_path"] == str(wrapper)
    assert op.attrs["instance_path"] == str(subvis / "Save_I32_Array.vi")
    assert op.result_vars == ["raw_out"]


def test_dependency_is_the_instance_not_the_wrapper(tree):
    caller, wrapper, subvis = tree
    ast = PseudocodeParser().parse(caller, _pseudo(wrapper))

    # The wrapper has no diagram; translating it would fail. The instance does.
    assert ast.subvi_dependencies == [str(subvis / "Save_I32_Array.vi")]


def test_unresolvable_selection_keeps_wrapper_dependency(tree):
    """An out-of-range selection must not silently drop the dependency edge."""

    caller, wrapper, _ = tree
    ast = PseudocodeParser().parse(caller, _pseudo(wrapper, selection=99))

    op = next(o for o in ast.operations if o.op_kind == OpKind.POLYMORPHIC_SUBVI_CALL)
    assert op.attrs["instance_path"] == ""
    assert ast.subvi_dependencies == [str(wrapper)]


def _module(caller: Path, pseudo: str):
    ast = PseudocodeParser().parse(caller, pseudo)
    return build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        caller,
        "",
        SDKLibrary(),
        pseudo=pseudo,
    )


def test_ir_emits_a_plain_call_on_the_instance(tree):
    caller, wrapper, subvis = tree
    module = _module(caller, _pseudo(wrapper))

    call = next(n for n in module.body if n.attrs.get("call_kind") == "subvi")
    assert call.attrs["subvi_path"] == str(subvis / "Save_I32_Array.vi")
    assert call.attrs["polymorphic_wrapper"] == str(wrapper)
    assert call.attrs["polymorphic_selection"] == 1
    # inputs=[...] unwrapped so it matches the positional vibridge.subvi form.
    assert call.attrs["args"] == "raw_in,type_index,value,mode"
    assert call.attrs["targets"] == ["raw_out"]


def test_generated_python_does_not_leak_the_vibridge_call(tree):
    caller, wrapper, _ = tree
    source, _ = PythonGenerator().generate(_module(caller, _pseudo(wrapper)), [])

    assert "polymorphicSubVI" not in source
    assert "vibridge" not in source


def test_desktop_registers_every_instance_for_approval(tree):
    """All instances, not just the selected one — users inspect them by name."""

    caller, wrapper, subvis = tree
    recorded = discover_existing_subvi_paths(caller, _pseudo(wrapper))

    for name in _INSTANCES:
        assert str(subvis / name) in recorded
    assert str(wrapper) in recorded
