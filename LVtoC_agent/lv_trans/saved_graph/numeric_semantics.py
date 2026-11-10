"""Numeric rules qualified against isolated LabVIEW 2020 samples."""

from __future__ import annotations

import math
import struct
from typing import Optional, Sequence, Tuple


def sgl(value):
    """Narrow at a saved SGL boundary, including arrays and overflow."""
    if isinstance(value, (list, tuple)):
        return [sgl(item) for item in value]
    try:
        return struct.unpack(">f", struct.pack(">f", value))[0]
    except OverflowError:
        return math.copysign(float("inf"), value)


def fixed_raw(value: float, width: int, integer_bits: int, signed: bool,
              rounding: str, overflow: str) -> int:
    """Return the quantized integer coefficient, not a float's bit pattern."""
    if not 1 <= width <= 53:
        raise ValueError("Float-backed fixed-point word length must be between 1 and 53")
    if not math.isfinite(value):
        raise ValueError("Nonfinite fixed-point conversion is not qualified")
    scaled = math.ldexp(value, width - integer_bits)
    if rounding == "floor":
        raw = math.floor(scaled)
    elif rounding == "nearest_even":
        raw = round(scaled)
    else:
        raise ValueError("Unsupported fixed-point rounding: " + rounding)
    low = -(1 << (width - 1)) if signed else 0
    high = (1 << (width - int(signed))) - 1
    if overflow == "saturate":
        return max(low, min(high, raw))
    if overflow == "wrap":
        return integer_bits_value(raw, width, signed)
    raise ValueError("Unsupported fixed-point overflow: " + overflow)


def fixed_value(value: float, width: int, integer_bits: int, signed: bool,
                rounding: str, overflow: str) -> float:
    return math.ldexp(fixed_raw(value, width, integer_bits, signed,
                               rounding, overflow), integer_bits - width)


def integer_bits_value(value: int, width: int, signed: bool) -> int:
    raw = value & ((1 << width) - 1)
    return raw - (1 << width) if signed and raw & (1 << (width - 1)) else raw


def fixed_bits(value: float, width: int, integer_bits: int, signed: bool) -> int:
    """Cast an already representable fixed-point value without re-rounding."""
    if not 1 <= width <= 53:
        raise ValueError("Float-backed fixed-point word length must be between 1 and 53")
    raw = math.ldexp(value, width - integer_bits)
    if not math.isfinite(raw) or not raw.is_integer():
        raise ValueError("Fixed-point cast input is not quantized")
    result = int(raw)
    if integer_bits_value(result, width, signed) != result:
        raise ValueError("Fixed-point cast input is outside its saved type")
    return result


def number_to_bools(value: int, width: int):
    return [bool((value >> bit) & 1) for bit in range(width)]


def bools_to_number(values: Sequence[bool], width: int, signed: bool) -> int:
    bits = sum(1 << bit for bit, value in enumerate(values[:width]) if value)
    return integer_bits_value(bits, width, signed)


def join_numbers(high: int, low: int, half_width: int) -> int:
    mask = (1 << half_width) - 1
    return ((high & mask) << half_width) | (low & mask)


def replace_scalars_1d(values: Sequence, replacements: Sequence[Tuple[Optional[int], object]]):
    """An unwired index continues after the preceding scalar replacement."""
    result = list(values)
    previous = -1
    for index, value in replacements:
        index = previous + 1 if index is None else index
        if 0 <= index < len(result):
            result[index] = value
        previous = index
    return result
