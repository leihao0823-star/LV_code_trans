"""Recognize exact saved Call Library Function signatures for portable NI kernels."""

from xml.etree import ElementTree as ET


_I32 = "NumInt32"
_DBL = "NumFloat64"
_VECTOR = (1, _DBL)
_MATRIX = (2, _DBL)
_COMPLEX_VECTOR = (1, "NumComplex128")
_NOISE_SEEDS = (_I32, _I32, _I32)
_GAUSS_BUFFER = (_I32, _DBL)

# The parameter flags and wired slots distinguish LabVIEW array handles,
# initialized buffers, status parameters, and the native return-value slot.
_SIGNATURES = {
    "DotprodCx": ("complex_dot_product", "0001010000",
                  {6: _COMPLEX_VECTOR, 8: _COMPLEX_VECTOR, 10: "NumComplex128", 12: _I32},
                  (6, 8), {11: "NumComplex128", 13: _I32}),
    "MatrixMul_head": ("matrix_multiply", "0001010000", {6: _MATRIX, 8: _MATRIX, 12: _I32}, (6, 8), {11: _MATRIX, 13: _I32}),
    "AxVect_head": ("matrix_vector", "0001010000", {6: _MATRIX, 8: _VECTOR, 12: _I32}, (6, 8), {11: _VECTOR, 13: _I32}),
    "DotProduct_head": ("dot_product", "0001010000", {6: _VECTOR, 8: _VECTOR, 10: _DBL, 12: _I32}, (6, 8), {11: _DBL, 13: _I32}),
    "Transpose_head": ("transpose", "000100", {6: _MATRIX}, (6,), {9: _MATRIX, 5: _I32}),
    "Mean_head": ("mean", "00010000", {6: _VECTOR, 8: _DBL, 10: _I32}, (6,), {9: _DBL, 11: _I32}),
    "SinePtrn": ("sine_pattern", "00000000000000", {8: _I32, 10: _DBL, 12: _DBL, 14: _DBL, 16: _I32}, (8, 10, 12, 14), {7: _VECTOR, 17: _I32}),
    "RampPtrn85": ("ramp_pattern", "00000000000000",
                  {8: _I32, 10: _DBL, 12: _DBL, 14: _I32, 16: _I32},
                  (8, 10, 12, 14, 16), {7: _VECTOR, 5: _I32}),
    "Convolution": ("convolution", "000101000000", {6: _VECTOR, 8: _VECTOR, 12: "UnitUInt32", 14: _I32}, (6, 8, 12), {11: _VECTOR, 15: _I32}),
    "MultiplyPolyH": ("multiply_polynomials", "00010100",
                      {6: _VECTOR, 8: _VECTOR}, (6, 8), {11: _VECTOR, 5: _I32}),
    "ReNIFFTH80_IDP": ("real_fft", "00010C02000000",
                       {6: _VECTOR, 8: _COMPLEX_VECTOR, 12: _I32, 14: _I32, 16: _I32},
                       (6, 14, 16), {9: _COMPLEX_VECTOR, 5: _I32}),
    "GenCosWinH": ("general_cosine_window", "000001", {6: _VECTOR, 8: _VECTOR},
                   (6, 8), {7: _VECTOR, 5: _I32}),
    "AllCosWinH": ("all_cosine_window", "00000000", {6: _VECTOR, 8: _I32, 10: _I32},
                   (6, 8, 10), {7: _VECTOR, 5: _I32}),
    "IIR_Filter": ("iir_filter", "0000010100000000",
                   {6: _VECTOR, 8: _VECTOR, 10: _VECTOR, 12: _VECTOR, 14: _VECTOR,
                    16: "Boolean", 18: _I32},
                   (6, 8, 10, 12, 14, 16), {7: _VECTOR, 13: _VECTOR, 15: _VECTOR, 19: _I32}),
    "SpecialMatrix_head": ("special_matrix", "00000001010000", {6: _I32, 8: _I32, 10: _VECTOR, 12: _VECTOR, 14: _MATRIX, 16: _I32}, (6, 8, 10, 12), {15: _MATRIX, 17: _I32}),
}


_GAUSS_SIGNATURE = ("gauss", ("0000000000000000", "0000010101000000"),
                    {8: _I32, 10: _DBL, 12: _I32, 14: _I32, 16: _NOISE_SEEDS, 18: _GAUSS_BUFFER},
                    (8, 10, 12, 16, 18), {7: _VECTOR, 15: _I32, 17: _NOISE_SEEDS, 19: _GAUSS_BUFFER})
_WHITE_SIGNATURE = ("uniform_white_noise", ("00000000000000", "00000101010000"),
                    {8: _I32, 10: _DBL, 12: _I32, 14: _I32, 16: _NOISE_SEEDS},
                    (8, 10, 12, 16), {7: _VECTOR, 15: _I32, 17: _NOISE_SEEDS})
_SIGNATURES.update({"Gauss": _GAUSS_SIGNATURE, "white": _WHITE_SIGNATURE})
_FIR_SIGNATURE = ("fir_filter", "0000010100010000",
                  {6: _VECTOR, 8: _VECTOR, 10: _VECTOR, 12: _VECTOR, 14: _VECTOR,
                   16: "Boolean", 18: _I32},
                  (6, 10, 12, 16), {7: _VECTOR, 13: _VECTOR, 19: _I32})


def _shape(terminal):
    typ = terminal.lv_type
    if typ is None:
        return None
    if typ.kind == "array" and typ.element_type:
        return typ.dimensions, typ.element_type.underlying_type
    if typ.kind == "cluster":
        return tuple(field.type.underlying_type for field in typ.fields or [])
    return typ.underlying_type


def library_call_contract(saved):
    from .._vendor.lvkit.parser.metadata import _decode_pth0_components

    try:
        raw = bytes.fromhex(saved.findtext("libPath", ""))
    except ValueError:
        raw = b""
    tokens, end = _decode_pth0_components(raw, 0, len(raw)) if raw.startswith(b"PTH0") else ([], 0)
    library = "/".join(tokens) if end == len(raw) else ""
    return {"library": library or None, "symbol": saved.findtext("nodeName", "").strip('"') or None,
            "call_type": saved.findtext("callType"),
            "parameter_flags": [part.findtext("Tag0000") for part in saved.findall("paramInfo/SL__arrayElement")],
            "callbacks": {name: saved.findtext(name) for name in ("reserveCB", "unreserveCB", "abortCB")
                          if saved.findtext(name)}}


class SavedLibraryCalls:
    def __init__(self, diagram):
        self.diagram = diagram
        self.nodes = None

    def generate(self, node, ctx):
        from .._vendor import ast_compat as ast
        from .._vendor.lvkit.codegen.fragment import CodeFragment

        if self.nodes is None:
            self.nodes = {} if self.diagram is None else {
                element.get("uid"): element for element in ET.parse(self.diagram).iter()
                if element.get("class") == "extFunc"
            }
        saved = self.nodes.get(node.id.rsplit("::", 1)[-1])
        if saved is None:
            raise ValueError("Missing Call Library Function heap record: " + node.id)
        contract = library_call_contract(saved)
        symbol, library = contract["symbol"], contract["library"]
        tokens = library.split("/") if library else []

        def unsupported(message):
            from .._vendor.lvkit.codegen.nodes.base import node_execution_intent

            error = ValueError(message)
            error.node_id = node.id
            intent = node_execution_intent(node, ctx, "call_library_function")
            intent.update(contract)
            error.execution_intent = intent
            return error

        if library == "LabVIEW" and symbol == "GGetOneErrorCode":
            return self._error_description(node, ctx, saved)
        saved_flags = "".join(part.findtext("Tag0000", "00") for part in saved.findall("paramInfo/SL__arrayElement"))
        signature = _SIGNATURES.get(symbol)
        if symbol == "IIR_Filter" and saved_flags == _FIR_SIGNATURE[1]:
            signature = _FIR_SIGNATURE
        if (not signature or not library or tuple(t.casefold() for t in tokens[-2:]) not in
                (("resource", "lvanlys.*"), ("resource", "lvanlys.dll"))):
            raise unsupported("Unsupported saved library call {}:{} at {}".format(library or "<unresolved>", symbol or "<unresolved>", node.id))

        function, flags, inputs, arguments, outputs = signature
        terminals = {t.index: t for t in node.terminals}
        expected = {**inputs, **outputs}
        wired = {i for i, term in terminals.items() if ctx.is_wired(term.id)}
        accepted_flags = (flags,) if isinstance(flags, str) else flags
        # The native FFT releases its transform workspace at unreserve. This
        # implementation uses call-local Python buffers, so no hook is needed.
        unreserve = b"TransformUnreserveProc".hex().upper() if symbol == "ReNIFFTH80_IDP" else ""
        if (wired != expected.keys() or saved_flags not in accepted_flags or saved.findtext("callType") != "01"
                or saved.findtext("reserveCB") or saved.findtext("abortCB")
                or (saved.findtext("unreserveCB", "") or "").upper() != unreserve
                or any(terminals[i].direction != ("input" if i in inputs else "output")
                       or _shape(terminals[i]) != shape for i, shape in expected.items())):
            raise unsupported("Unsupported saved terminal or parameter layout for {} at {}".format(symbol, node.id))

        values = {i: ctx.resolve(terminals[i].id) for i in inputs}
        if any(value is None for value in values.values()):
            raise ValueError("Unresolved operand for saved library call {} at {}".format(symbol, node.id))
        for slot in inputs.keys() - set(arguments):
            expression = ast.parse(values[slot], mode="eval").body
            if isinstance(inputs[slot], tuple):
                empty = isinstance(expression, ast.List) and not expression.elts
            elif inputs[slot] == "NumComplex128":
                empty = ast.dump(expression) == ast.dump(ast.parse("complex('0j')", mode="eval").body)
            else:
                empty = isinstance(expression, ast.Constant) and expression.value == 0
            if not empty:
                raise ValueError("Unsupported initialized buffer for {} at {}".format(symbol, node.id))

        result = ctx.make_output_var(function + "_result", node.id)
        call = "{} = _analysis.{}({})".format(result, function, ", ".join(values[i] for i in arguments))
        return CodeFragment(ast.parse(call).body,
                            {terminals[slot].id: "{}[{}]".format(result, index)
                             for index, slot in enumerate(outputs)},
                            imports={"from . import analysis_runtime as _analysis"})

    @staticmethod
    def _error_description(node, ctx, saved):
        from .._vendor import ast_compat as ast
        from .._vendor.lvkit.codegen.fragment import CodeFragment
        from .error_codegen import RUNTIME

        terminals = {term.index: term for term in node.terminals}
        wired = {i for i, term in terminals.items() if ctx.is_wired(term.id)}
        layout = {5: ("output", "NumUInt8"), 6: ("input", _I32),
                  8: ("input", "String"), 9: ("output", "String")}
        flags = [part.findtext("Tag0000") for part in saved.findall("paramInfo/SL__arrayElement")]
        if (wired != layout.keys() or flags != ["00"] * 3 or saved.findtext("callType") != "01"
                or any(saved.findtext(tag) for tag in ("reserveCB", "unreserveCB", "abortCB"))
                or any((terminals[i].direction, _shape(terminals[i])) != value for i, value in layout.items())
                or ctx.resolve(terminals[8].id) not in ("''", '""')):
            raise ValueError("Unsupported saved terminal or parameter layout for GGetOneErrorCode at " + node.id)
        code = ctx.resolve(terminals[6].id)
        if code is None:
            raise ValueError("Unresolved operand for saved library call GGetOneErrorCode at " + node.id)
        result = ctx.make_output_var("catalog_result", node.id)
        call = "{} = _errors.error_description({})".format(result, code)
        return CodeFragment(ast.parse(call).body,
                            {terminals[5].id: result + "[0]", terminals[9].id: result + "[1]"}, imports={RUNTIME})
