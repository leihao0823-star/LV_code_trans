"""Generic real-VI behavior probe comparison helpers."""

from __future__ import annotations

from scripts.run_vi_behavior_probe import _run_generated, _values_match


def test_generated_call_maps_labview_names_case_insensitively():
    def C_to_F(celsius):
        return celsius * 9.0 / 5.0 + 32.0

    assert _run_generated(
        C_to_F,
        {"Celsius": 37.0},
        ["Fahrenheit"],
    ) == {"Fahrenheit": 98.6}


def test_behavior_comparison_is_recursive_and_tolerant():
    labview = {"out": [1.0, {"x": 2.0}]}
    generated = {"out": [1.0 + 1e-13, {"x": 2.0}]}
    assert _values_match(labview, generated, rel_tol=0.0, abs_tol=1e-12)
    assert not _values_match(labview, {"out": [1.1]}, rel_tol=0.0, abs_tol=1e-12)
