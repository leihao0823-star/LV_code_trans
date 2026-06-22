"""IR → C generator."""

from __future__ import annotations

from pathlib import Path

from ..bridge.agent import TargetLanguage
from ..ir.nodes import IrModule, IrNodeKind
from ..registry import ConvertedVI
from ..types.naming import vi_to_function_name
from ..types.type_system import terminal_to_c
from .base import BaseGenerator


class CGenerator(BaseGenerator):
    def generate(self, module: IrModule, subvis: list[ConvertedVI]) -> tuple[str, str]:
        vi_path = Path(module.vi_path)
        fn_name = vi_to_function_name(vi_path, TargetLanguage.C)
        guard = f"{fn_name.upper()}_H"

        params = ", ".join(terminal_to_c(t) for t in module.terminals) or "void"
        object_modes = ("object", "state_machine", "action_engine", "task", "stream")
        if module.mode in object_modes:
            params = f"{fn_name}_t* self" + (f", {params}" if module.terminals else "")

        forward_decls = []
        if module.scc_strategy == "forward_decl":
            for rec in subvis:
                forward_decls.append(f"void {rec.function_name}(void); /* forward */")

        header = [
            f"#ifndef {guard}",
            f"#define {guard}",
            "",
            "#include <stdbool.h>",
            "#include <stdint.h>",
            "#include <stdlib.h>",
            "#include <string.h>",
        ]
        for rec in subvis:
            if rec.header_file:
                header.append(f'#include "{Path(rec.header_file).name}"')
        header.extend([
            "",
            "#ifdef __cplusplus",
            'extern "C" {',
            "#endif",
            "",
            f"/* VI: {module.vi_name} | mode: {module.mode} */",
        ])

        if module.mode in object_modes:
            header.extend([
                f"typedef struct {fn_name}_s {{",
                "    double _state[32]; /* shift_register / feedback */",
                f"}} {fn_name}_t;",
                "",
            ])
        if forward_decls:
            header.extend(forward_decls)
            header.append("")

        header.extend([
            f"void {fn_name}({params});",
            "",
            "#ifdef __cplusplus",
            "}",
            "#endif",
            f"#endif /* {guard} */",
            "",
        ])

        source = [f'#include "{fn_name}.h"', "", f"void {fn_name}({params})", "{"]
        for node in module.body:
            if node.kind == IrNodeKind.FUNCTION:
                continue
            source.extend(self._emit_node_c(node))

        if len(source) <= 4:
            source.append("    /* TODO: refine from IR */")

        source.extend(["}", ""])
        return "\n".join(header), "\n".join(source)

    def _emit_node_c(self, node) -> list[str]:
        if node.kind == IrNodeKind.ASSIGN:
            return [f"    {node.attrs['target']} = {node.attrs['value']};"]
        if node.kind == IrNodeKind.RETURN:
            return [f"    return {node.attrs['value']};"]
        if node.kind == IrNodeKind.SHIFT_REGISTER:
            return [
                f"    /* shift_register: {node.attrs.get('raw', '')} */",
                "    /* → persisted in self->_state[] */",
            ]
        if node.kind == IrNodeKind.FEEDBACK:
            return [f"    /* feedback/delay: {node.attrs.get('raw', '')} */"]
        if node.kind == IrNodeKind.CALL:
            return [f"    {node.attrs['callee']}({node.attrs['args']});"]
        return [f"    /* {node.source_line or node.kind.value} */"]
