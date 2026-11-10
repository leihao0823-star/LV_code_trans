"""Execute the self-contained C ABI; compiler availability is an explicit gate."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest

from lv_trans.codegen.c_runtime import c_type, runtime_header
from lv_trans.ir.type_codec import array_type
from lv_trans.ir.types import LvType, LvTypeKind


_COMPILE_OUTPUT_ROOT = Path(__file__).resolve().parents[1] / "output"


def compile_and_run(source, extra_files=None):
    compiler = shutil.which("clang")
    if compiler is None:
        installed = Path("C:/Program Files/LLVM/bin/clang.exe")
        compiler = str(installed) if installed.is_file() else None
    if compiler is None:
        msvc = sorted(Path(os.environ.get("ProgramFiles", "C:/Program Files")).glob(
            "Microsoft Visual Studio/*/*/VC/Auxiliary/Build/vcvars64.bat"))
        if not msvc:
            pytest.skip("C11 compiler unavailable; C compilation and execution are not verified")
    else:
        msvc = []
    _COMPILE_OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="c-runtime-test-", dir=str(_COMPILE_OUTPUT_ROOT)) as directory:
        output = Path(directory)
        (output / "lv_runtime.h").write_text(runtime_header(), encoding="utf-8")
        (output / "test.c").write_text(source, encoding="utf-8")
        for name, contents in (extra_files or {}).items():
            (output / name).write_text(contents, encoding="utf-8")
        executable = output / ("test.exe" if os.name == "nt" else "test")
        sources = ["test.c"] + [name for name in (extra_files or {}) if name.endswith(".c")]
        command = ([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", *sources, "-o", str(executable)]
                   if compiler else 'cmd /d /s /c ""{}" >nul && cl /nologo /std:c11 /W3 /WX {} /Fe:"{}""'.format(
                       msvc[-1], " ".join('"{}"'.format(s) for s in sources), executable))
        if compiler and os.name != "nt":
            command.append("-lm")
        compiled = subprocess.run(command, cwd=str(output), text=True, encoding="utf-8",
                                  errors="replace", capture_output=True, timeout=30)
        assert compiled.returncode == 0, (compiled.stdout or "") + (compiled.stderr or "")
        result = subprocess.run([str(executable)], cwd=str(output), text=True, capture_output=True, timeout=10)
        assert result.returncode == 0, result.stdout + result.stderr + "\nexit=" + str(result.returncode)


def test_c_runtime_array_build_shape_padding_and_ownership():
    compile_and_run(r'''
#include "lv_runtime.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    int32_t a_data[] = {1}, b_data[] = {2, 3, 4}, c_data[] = {5, 6, 7};
    lv_array_i32 a = {a_data, 1, 1, {1}, false};
    lv_array_i32 b = {b_data, 3, 1, {3}, false};
    lv_array_i32 c = {c_data, 3, 1, {3}, false};
    const lv_array_i32 *inputs[] = {&a, &b, &c};
    lv_array_i32 concat = {0}, stack = {0};
    CHECK(lv_array_i32_build(inputs, 3, false, &concat) == LV_OK);
    CHECK(lv_array_i32_build(inputs, 3, true, &stack) == LV_OK);
    CHECK(concat.rank == 1 && concat.dimensions[0] == 7 && concat.length == 7);
    for (size_t i = 0; i < 7; ++i) CHECK(concat.data[i] == (int32_t)i + 1);
    const int32_t expected[] = {1, 0, 0, 2, 3, 4, 5, 6, 7};
    CHECK(stack.rank == 2 && stack.dimensions[0] == 3 && stack.dimensions[1] == 3);
    CHECK(memcmp(stack.data, expected, sizeof(expected)) == 0);
    CHECK(a_data[0] == 1 && b_data[2] == 4 && c_data[2] == 7);
    CHECK(stack.owned && concat.owned);
    lv_array_i32_release(&stack); lv_array_i32_release(&concat);
    CHECK(!stack.data && !stack.owned && !stack.length);
    lv_array_i32_release(&stack);
    lv_array_i32 empty = {NULL, 0, 1, {0}, false};
    const lv_array_i32 *empties[] = {&empty, &empty, &empty};
    CHECK(lv_array_i32_build(empties, 3, true, &stack) == LV_OK);
    CHECK(stack.rank == 2 && stack.dimensions[0] == 3 && stack.dimensions[1] == 0 && !stack.length);
    lv_array_i32_release(&stack);
    int32_t rank2_data[] = {-2, 3};
    lv_array_i32 rank2 = {rank2_data, 2, 2, {2, 1}, false};
    lv_array_i32 rank2_other = {b_data, 3, 2, {1, 3}, false};
    const lv_array_i32 *matrices[] = {&rank2, &rank2_other};
    CHECK(lv_array_i32_build(matrices, 2, false, &concat) == LV_OK);
    const int32_t matrix_expected[] = {-2, 0, 0, 3, 0, 0, 2, 3, 4};
    CHECK(concat.rank == 2 && concat.dimensions[0] == 3 && concat.dimensions[1] == 3);
    CHECK(memcmp(concat.data, matrix_expected, sizeof(matrix_expected)) == 0);
    lv_array_i32_release(&concat);
    b.length = 2;
    CHECK(lv_array_i32_build(inputs, 3, true, &stack) == LV_SHAPE_ERROR);
    CHECK(!stack.data && !stack.owned);
    return 0;
}
''')


def test_c_runtime_allocation_failure_overflow_and_cleanup():
    compile_and_run(r'''
#include <stdlib.h>
static size_t allocations = 0;
static int fail_allocation = 0;
static void *tracked_calloc(size_t count, size_t size) {
    if (fail_allocation) return NULL;
    void *result = calloc(count, size);
    if (result) ++allocations;
    return result;
}
static void tracked_free(void *value) {
    if (value) --allocations;
    free(value);
}
#define LV_CALLOC tracked_calloc
#define LV_FREE tracked_free
#include "lv_runtime.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    lv_array_dbl array = {0};
    const size_t shape[] = {3};
    fail_allocation = 1;
    CHECK(lv_array_dbl_allocate(&array, 1, shape) == LV_ALLOCATION_ERROR);
    CHECK(!array.data && !array.owned && allocations == 0);
    fail_allocation = 0;
    CHECK(lv_array_dbl_allocate(&array, 1, shape) == LV_OK);
    CHECK(allocations == 1);
    CHECK(lv_array_dbl_allocate(&array, 1, shape) == LV_SHAPE_ERROR);
    CHECK(allocations == 1);
    lv_array_dbl_release(&array);
    CHECK(allocations == 0);
    const size_t huge[] = {SIZE_MAX, 2};
    CHECK(lv_array_dbl_allocate(&array, 2, huge) == LV_OVERFLOW);
    const size_t bytes[] = {SIZE_MAX / sizeof(double) + 1};
    CHECK(lv_array_dbl_allocate(&array, 1, bytes) == LV_OVERFLOW);
    CHECK(!array.data && allocations == 0);
    return 0;
}
''')


def test_c_runtime_timestamp_clock_and_array_scalar_arithmetic():
    compile_and_run(r'''
#include "lv_runtime.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
static lv_status fixed_clock(void *user, lv_timestamp *result) {
    *result = *(const lv_timestamp *)user;
    return LV_OK;
}
int main(void) {
    lv_timestamp time = {0};
    CHECK(lv_timestamp_from_number(-0.25, &time) == LV_OK);
    CHECK(time.seconds == -1 && time.fraction == (UINT64_C(3) << 62));
    CHECK(lv_timestamp_from_number(INFINITY, &time) == LV_VALUE_ERROR);
    CHECK(lv_timestamp_from_number(NAN, &time) == LV_VALUE_ERROR);
    CHECK(lv_timestamp_from_number(9223372036854775808.0, &time) == LV_VALUE_ERROR);
    lv_timestamp expected = {INT64_C(2082844800), UINT64_C(1) << 63};
    lv_context context = {fixed_clock, &expected};
    CHECK(lv_clock(&context, &time) == LV_OK);
    CHECK(time.seconds == expected.seconds && time.fraction == expected.fraction);
    double values[] = {-2.0, 1.5, 0.0};
    lv_array_dbl input = {values, 3, 1, {3}, false};
    lv_array_dbl scaled = {0}, shifted = {0};
    CHECK(lv_array_dbl_scalar(&input, -0.75, '*', false, &scaled) == LV_OK);
    CHECK(lv_array_dbl_scalar(&scaled, 1.5, '+', false, &shifted) == LV_OK);
    CHECK(shifted.data[0] == 3.0 && shifted.data[1] == 0.375 && shifted.data[2] == 1.5);
    CHECK(values[0] == -2.0 && values[1] == 1.5);
    lv_array_dbl_release(&scaled); lv_array_dbl_release(&shifted);
    CHECK(isnan(lv_sin(INFINITY)) && isnan(lv_sin(NAN)));
    CHECK(lv_i32_add(INT32_MAX, 1) == INT32_MIN);
    return 0;
}
''')


def test_c_value_type_mapping_is_recursive_and_fail_closed():
    assert c_type(array_type(LvType(LvTypeKind.DBL))) == "lv_array_dbl"
    assert c_type(array_type(LvType(LvTypeKind.I32), rank=2)) == "lv_array_i32"
    assert c_type(LvType(LvTypeKind.TIMESTAMP)) == "lv_timestamp"
    assert c_type(LvType(LvTypeKind.WAVEFORM)) == "lv_waveform_dbl"
    with pytest.raises(ValueError, match="requires DBL or I32"):
        c_type(array_type(LvType()))
    with pytest.raises(ValueError, match="no proven type"):
        c_type(LvType())
