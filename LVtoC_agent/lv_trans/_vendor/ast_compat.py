"""AST operations shared by the vendored parser and its saved-graph frontend."""

from ast import *
import ast as _ast
import sys

if sys.version_info < (3, 10):
    from . import _ast_unparser

    class Match(stmt):
        _fields = ("subject", "cases")

    class match_case(AST):
        _fields = ("pattern", "guard", "body")

    class pattern(AST):
        pass

    class MatchValue(pattern):
        _fields = ("value",)

    class MatchSingleton(pattern):
        _fields = ("value",)

    class MatchOr(pattern):
        _fields = ("patterns",)

    class MatchAs(pattern):
        _fields = ("pattern", "name")

    class _NormalizeSlices(NodeTransformer):
        def visit_Index(self, node):
            return self.visit(node.value)

        def visit_ExtSlice(self, node):
            return copy_location(Tuple(elts=[self.visit(item) for item in node.dims], ctx=Load()), node)

    def parse(*args, **kwargs):
        return _NormalizeSlices().visit(_ast.parse(*args, **kwargs))

    def _fill_optional_fields(tree):
        for node in walk(tree):
            for field in _ast_unparser._OPTIONAL_FIELDS.get(type(node).__name__, ()):
                if not hasattr(node, field):
                    setattr(node, field, None)
        return tree

    def fix_missing_locations(tree):
        return _ast.fix_missing_locations(_fill_optional_fields(tree))

    def unparse(tree):
        return _ast_unparser.unparse(_fill_optional_fields(tree))

    dump = _ast_unparser.dump
