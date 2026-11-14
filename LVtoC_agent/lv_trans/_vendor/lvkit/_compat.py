"""Python 3.8 interfaces used by the imported saved-graph modules."""

from itertools import zip_longest

try:
    from importlib.resources import files as resource_files
except ImportError:
    from importlib_resources import files as resource_files


def strict_zip(left, right):
    sentinel = object()
    for a, b in zip_longest(left, right, fillvalue=sentinel):
        if a is sentinel or b is sentinel:
            raise ValueError("zip arguments have different lengths")
        yield a, b
