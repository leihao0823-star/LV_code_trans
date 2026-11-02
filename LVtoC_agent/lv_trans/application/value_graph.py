"""Inert graph values for explicit application-owned record/enum allowlists."""

from dataclasses import fields
import json
import math

from ..common.native_snapshot import capture_native_namespace, matches_native_namespace
from .materials import _Unfreezable


def capture(value, records, enums=(), *, tables=False, ast_operators=()):
    """Encode every field and internal alias; record mutable edge identities."""
    seen, active, edges = {}, set(), []

    def visit(item):
        kind = type(item)
        if tables and any(item is known for known in ast_operators):
            return ["ast-operator", item.__name__]
        if item is None:
            return ["none"]
        if kind is str or kind is bool or kind is int:
            if kind is str:
                item.encode("utf-8")
            return [kind.__name__, item]
        if kind is float:
            if not math.isfinite(item):
                raise _Unfreezable()
            return ["float", item]
        if any(kind is known for known in enums):
            return ["enum", kind.__name__, item.value]
        if kind is tuple:
            if id(item) in active:
                raise _Unfreezable()
            if id(item) in seen:
                return ["ref", seen[id(item)]]
            index = len(seen)
            seen[id(item)] = index
            active.add(id(item))
            try:
                return ["tuple", index, [visit(child) for child in item]]
            finally:
                active.remove(id(item))
        if kind is set or kind is frozenset:
            if not tables:
                raise _Unfreezable()
            # Only immutable primitive table entries; not arbitrary object hooks.
            values = []
            for child in item:
                if (not any(type(child) is known for known in (str, bool, int, float))
                        and not any(type(child) is known for known in enums)):
                    raise _Unfreezable()
                values.append(visit(child))
            values.sort(key=lambda child: json.dumps(child, ensure_ascii=False))
            return ["set" if kind is set else "frozenset", values]
        if (kind is not list and kind is not dict
                and not any(kind is known for known in records)):
            raise _Unfreezable()
        edges.append(id(item))
        if id(item) in active:
            raise _Unfreezable()
        if id(item) in seen:
            return ["ref", seen[id(item)]]
        index = len(seen)
        seen[id(item)] = index
        active.add(id(item))
        try:
            if kind is list:
                return ["list", index, [visit(child) for child in item]]
            if kind is dict:
                return ["dict", index, [[visit(key), visit(child)] for key, child in item.items()]]
            names = tuple(field.name for field in fields(kind))
            keys = tuple(vars(item))
            if (any(type(key) is not str for key in keys) or len(keys) != len(names)
                    or any(key not in names for key in keys)):
                raise _Unfreezable()
            return ["record", index, kind.__name__,
                    [[name, visit(vars(item)[name])] for name in names]]
        finally:
            active.remove(id(item))

    try:
        payload = json.dumps(visit(value), ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
        return payload, tuple(edges)
    except (RecursionError, UnicodeError, ValueError) as error:
        raise _Unfreezable() from error


def freeze(value, records, enums=(), *, ast_operators=()):
    return capture(value, records, enums, ast_operators=ast_operators)[0]


def thaw(payload, kinds):
    memo = {}

    def visit(item):
        tag = item[0]
        if tag == "none":
            return None
        if tag in ("str", "bool", "int", "float"):
            return item[1]
        if tag == "enum":
            return kinds[item[1]](item[2])
        if tag == "tuple":
            value = tuple(visit(child) for child in item[2])
            memo[item[1]] = value
            return value
        if tag in ("set", "frozenset"):
            values = [visit(child) for child in item[1]]
            return set(values) if tag == "set" else frozenset(values)
        if tag == "ref":
            return memo[item[1]]
        if tag == "list":
            value = [visit(child) for child in item[2]]
        elif tag == "dict":
            value = {visit(key): visit(child) for key, child in item[2]}
        else:
            value = kinds[item[2]](**{name: visit(child) for name, child in item[3]})
        memo[item[1]] = value
        return value

    return visit(json.loads(payload.decode("utf-8")))



def native(encode):
    return matches_native_namespace(_VALUE_NATIVE, encode)


_VALUE_NATIVE = capture_native_namespace(globals())
