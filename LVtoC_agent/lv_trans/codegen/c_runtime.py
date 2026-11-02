"""Versioned C11 value ABI and checked, self-contained numeric array runtime."""
from __future__ import annotations

from ..ir.types import C_VALUE_ABI, LvTypeKind

ABI_VERSION = C_VALUE_ABI

_COMMON = r'''#ifndef LV_TYPED_VALUES_V1_H
#define LV_TYPED_VALUES_V1_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <time.h>
#include <limits.h>

#ifndef LV_CALLOC
#define LV_CALLOC calloc
#endif
#ifndef LV_FREE
#define LV_FREE free
#endif
#define LV_MAX_RANK 4

typedef enum {
    LV_OK = 0, LV_SHAPE_ERROR = 1, LV_OVERFLOW = 2,
    LV_ALLOCATION_ERROR = 3, LV_VALUE_ERROR = 4, LV_UNSUPPORTED = 5
} lv_status;
typedef struct { int64_t seconds; uint64_t fraction; } lv_timestamp;
typedef struct {
    lv_status (*clock)(void *user, lv_timestamp *result);
    void *user;
} lv_context;

static inline lv_status lv_timestamp_from_number(double seconds, lv_timestamp *result) {
    if (!result || !isfinite(seconds) || seconds < -9223372036854775808.0 || seconds >= 9223372036854775808.0)
        return LV_VALUE_ERROR;
    double whole = floor(seconds);
    result->seconds = (int64_t)whole;
    result->fraction = (uint64_t)ldexp(seconds - whole, 64);
    return LV_OK;
}

static inline lv_status lv_clock(const lv_context *context, lv_timestamp *result) {
    if (context && context->clock) return context->clock(context->user, result);
    struct timespec current;
    if (timespec_get(&current, TIME_UTC) != TIME_UTC) return LV_VALUE_ERROR;
    result->seconds = (int64_t)current.tv_sec + INT64_C(2082844800);
    result->fraction = (uint64_t)ldexp((double)current.tv_nsec / 1000000000.0, 64);
    return LV_OK;
}

static inline double lv_sin(double value) {
    return isfinite(value) ? sin(value) : NAN;
}

static inline int32_t lv_i32_from_bits(uint32_t value) {
    int32_t result;
    memcpy(&result, &value, sizeof(result));
    return result;
}
static inline int32_t lv_i32_add(int32_t left, int32_t right) {
    return lv_i32_from_bits((uint32_t)left + (uint32_t)right);
}
static inline int32_t lv_i32_subtract(int32_t left, int32_t right) {
    return lv_i32_from_bits((uint32_t)left - (uint32_t)right);
}
static inline int32_t lv_i32_multiply(int32_t left, int32_t right) {
    return lv_i32_from_bits((uint32_t)left * (uint32_t)right);
}
'''

_ARRAY = r'''
/* Inputs are read-only borrowed views. Owned results must be zero-initialized
   before use and released exactly once with the matching release function. */
typedef struct {
    ELEMENT *data;
    size_t length;
    size_t rank;
    size_t dimensions[LV_MAX_RANK];
    bool owned;
} lv_array_SUFFIX;

static inline void lv_array_SUFFIX_release(lv_array_SUFFIX *array) {
    if (!array) return;
    if (array->owned) LV_FREE(array->data);
    memset(array, 0, sizeof(*array));
}

static inline lv_status lv_array_SUFFIX_valid(const lv_array_SUFFIX *array) {
    if (!array || !array->rank || array->rank > LV_MAX_RANK) return LV_SHAPE_ERROR;
    size_t length = 1;
    for (size_t axis = 0; axis < array->rank; ++axis) {
        size_t dimension = array->dimensions[axis];
        if (dimension && length > SIZE_MAX / dimension) return LV_OVERFLOW;
        length *= dimension;
    }
    if (length != array->length || (length && !array->data)) return LV_SHAPE_ERROR;
    return LV_OK;
}

static inline lv_status lv_array_SUFFIX_allocate(lv_array_SUFFIX *result, size_t rank, const size_t *dimensions) {
    if (!result || result->data || result->owned || !dimensions || !rank || rank > LV_MAX_RANK) return LV_SHAPE_ERROR;
    size_t length = 1;
    for (size_t axis = 0; axis < rank; ++axis) {
        if (dimensions[axis] && length > SIZE_MAX / dimensions[axis]) return LV_OVERFLOW;
        length *= dimensions[axis];
    }
    if (length > SIZE_MAX / sizeof(ELEMENT)) return LV_OVERFLOW;
    ELEMENT *data = length ? (ELEMENT *)LV_CALLOC(length, sizeof(ELEMENT)) : NULL;
    if (length && !data) return LV_ALLOCATION_ERROR;
    result->data = data;
    result->length = length;
    result->rank = rank;
    memcpy(result->dimensions, dimensions, rank * sizeof(size_t));
    result->owned = true;
    return LV_OK;
}

static inline lv_status lv_array_SUFFIX_copy(const lv_array_SUFFIX *source, lv_array_SUFFIX *result) {
    lv_status status = lv_array_SUFFIX_valid(source);
    if (status != LV_OK) return status;
    status = lv_array_SUFFIX_allocate(result, source->rank, source->dimensions);
    if (status == LV_OK && source->length) memcpy(result->data, source->data, source->length * sizeof(ELEMENT));
    return status;
}

static inline lv_status lv_array_SUFFIX_build(const lv_array_SUFFIX *const *inputs, size_t count, bool stack, lv_array_SUFFIX *result) {
    if (!count || !inputs || !inputs[0]) return LV_SHAPE_ERROR;
    size_t rank = inputs[0]->rank;
    if (!rank || rank + (stack ? 1 : 0) > LV_MAX_RANK) return LV_SHAPE_ERROR;
    size_t dimensions[LV_MAX_RANK] = {0};
    size_t maxima[LV_MAX_RANK] = {0};
    size_t rows = 0;
    for (size_t item = 0; item < count; ++item) {
        lv_status status = lv_array_SUFFIX_valid(inputs[item]);
        if (status != LV_OK) return status;
        if (inputs[item]->rank != rank) return LV_SHAPE_ERROR;
        if (rows > SIZE_MAX - inputs[item]->dimensions[0]) return LV_OVERFLOW;
        rows += inputs[item]->dimensions[0];
        for (size_t axis = 0; axis < rank; ++axis)
            if (inputs[item]->dimensions[axis] > maxima[axis]) maxima[axis] = inputs[item]->dimensions[axis];
    }
    if (stack) {
        dimensions[0] = count;
        memcpy(dimensions + 1, maxima, rank * sizeof(size_t));
    } else {
        dimensions[0] = rows;
        if (rank > 1) memcpy(dimensions + 1, maxima + 1, (rank - 1) * sizeof(size_t));
    }
    lv_status status = lv_array_SUFFIX_allocate(result, rank + (stack ? 1 : 0), dimensions);
    if (status != LV_OK) return status;
    size_t row_base = 0;
    for (size_t item = 0; item < count; ++item) {
        const lv_array_SUFFIX *input = inputs[item];
        for (size_t flat = 0; flat < input->length; ++flat) {
            size_t coordinates[LV_MAX_RANK] = {0};
            size_t remainder = flat;
            for (size_t axis = rank; axis > 0; --axis) {
                coordinates[axis - 1] = remainder % input->dimensions[axis - 1];
                remainder /= input->dimensions[axis - 1];
            }
            size_t output_index = stack ? item : 0;
            if (!stack) coordinates[0] += row_base;
            for (size_t axis = 0; axis < rank; ++axis)
                output_index = output_index * dimensions[axis + (stack ? 1 : 0)] + coordinates[axis];
            result->data[output_index] = input->data[flat];
        }
        row_base += input->dimensions[0];
    }
    return LV_OK;
}
'''

_BINARY_DBL = r'''
static inline lv_status lv_array_dbl_scalar(const lv_array_dbl *input, double scalar, char operation, bool scalar_left, lv_array_dbl *result) {
    lv_status status = lv_array_dbl_valid(input);
    if (status != LV_OK) return status;
    status = lv_array_dbl_allocate(result, input->rank, input->dimensions);
    if (status != LV_OK) return status;
    for (size_t index = 0; index < input->length; ++index) {
        double left = scalar_left ? scalar : input->data[index];
        double right = scalar_left ? input->data[index] : scalar;
        switch (operation) {
            case '+': result->data[index] = left + right; break;
            case '-': result->data[index] = left - right; break;
            case '*': result->data[index] = left * right; break;
            case '/': result->data[index] = left / right; break;
            default: lv_array_dbl_release(result); return LV_VALUE_ERROR;
        }
    }
    return LV_OK;
}

typedef struct { lv_timestamp t0; double dt; lv_array_dbl Y; } lv_waveform_dbl;
static inline void lv_waveform_dbl_release(lv_waveform_dbl *waveform) {
    if (!waveform) return;
    lv_array_dbl_release(&waveform->Y);
    memset(waveform, 0, sizeof(*waveform));
}
#endif /* LV_TYPED_VALUES_V1_H */
'''


def runtime_header():
    arrays = "".join(_ARRAY.replace("ELEMENT", element).replace("SUFFIX", suffix)
                     for suffix, element in (("i32", "int32_t"), ("dbl", "double")))
    return _COMMON + arrays + _BINARY_DBL


def c_type(typ):
    scalar = {LvTypeKind.DBL: "double", LvTypeKind.I32: "int32_t", LvTypeKind.I64: "int64_t",
              LvTypeKind.U32: "uint32_t", LvTypeKind.BOOLEAN: "bool", LvTypeKind.TIMESTAMP: "lv_timestamp",
              LvTypeKind.WAVEFORM: "lv_waveform_dbl"}
    if typ.kind == LvTypeKind.ARRAY:
        leaf = typ
        while leaf.kind == LvTypeKind.ARRAY and leaf.element_type is not None:
            leaf = leaf.element_type
        if leaf.kind not in (LvTypeKind.DBL, LvTypeKind.I32):
            raise ValueError("C array ABI requires DBL or I32 elements")
        if typ.rank is None or typ.rank < 1 or typ.rank > 4:
            raise ValueError("C array ABI requires a known rank no greater than four")
        return "lv_array_dbl" if leaf.kind == LvTypeKind.DBL else "lv_array_i32"
    if typ.kind not in scalar:
        raise ValueError("C value ABI has no proven type for " + typ.kind.value)
    return scalar[typ.kind]


def uses_typed_c(module):
    """Retain legacy scalar ABI; declared composites require the versioned ABI."""
    composites = (LvTypeKind.ARRAY, LvTypeKind.TIMESTAMP, LvTypeKind.WAVEFORM)
    return (module.interface_status == "declared" and module.dataflow_status != "not_verified"
            and any(item.lv_type.kind in composites for item in module.terminals + module.panel_terminals))


def parameter_declarations(terminals):
    from ..ir.types import TerminalDirection
    from ..types.type_system import terminal_py_name

    inputs = [item for item in terminals if item.direction != TerminalDirection.OUTPUT]
    outputs = [item for item in terminals if item.direction != TerminalDirection.INPUT]
    composite = (LvTypeKind.ARRAY, LvTypeKind.TIMESTAMP, LvTypeKind.WAVEFORM)
    return (["{}{} {}".format("const " if item.lv_type.kind in composite else "", c_type(item.lv_type)
                             + (" *" if item.lv_type.kind in composite else ""), terminal_py_name(item)) for item in inputs]
            + ["{} *out_{}".format(c_type(item.lv_type), terminal_py_name(item)) for item in outputs])


# Definition-time observations for optional native typed-emission reuse.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_namespace

_EMISSION_NATIVE = _capture_emission_namespace(globals())
