"""Long pseudo-code must stay reachable, and announced work must actually run.

inspect_vi hands the model a 2400-char preview.  For a 39k-char VI that made the
cluster fields it was asked about invisible, and the model answered "预览被截断"
instead of reading on.  read_vi_section pages through the rest.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lv_trans.desktop_client import announces_pending_tool_work
from lv_trans.desktop_tools import (
    VI_PERMISSION_AUTO,
    DesktopToolRegistry,
    _compact_model_value,
    build_pseudocode_outline,
    tool_result_text,
)

_MARKER = "HW_AO_Mapping_field_needle"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    vi_path = tmp_path / "Big.vi"
    vi_path.write_bytes(b"RSRC")
    long_pseudo = ("x" * 30000) + _MARKER + ("y" * 9000)

    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    monkeypatch.setattr(
        DesktopToolRegistry,
        "_inspect_vi",
        lambda self, path: {"ok": True, "pseudo_code": long_pseudo},
    )
    return reg, vi_path, long_pseudo


def test_outline_indexes_nested_clusters_by_offset():
    """The reported miss: a nested cluster is where the asked-about fields live."""

    pseudo = "\n".join(
        [
            'ctl_Extra_Info=panel.addCluster(data={},is_indicator=False,label="Extra Info")',
            '_=ctl_Extra_Info.panel.addArray(data=[],is_indicator=False,label="AI_Scale")',
            'ctl_HW_AO_Mapping=ctl_Mapping_Info.panel.addCluster(data={},'
            'is_indicator=False,label="HW AO Mapping")',
            '_=ctl_HW_AO_Mapping.panel.addArray(data=[],is_indicator=False,label="Index")',
            'a,b=vibridge.subvi(r"D:\\x\\Child.vi",p)',
            "main_diagram.addCaseStructure(1)",
        ]
    )
    outline = build_pseudocode_outline(pseudo)
    by_name = {item["n"]: item for item in outline}

    assert by_name["Extra Info"]["k"] == "control"
    # ctl_X=ctl_Y.panel.addCluster is a container, not a leaf field.
    assert by_name["HW AO Mapping"]["k"] == "cluster"
    assert by_name["AI_Scale"]["k"] == "field"
    assert by_name["Child.vi"]["k"] == "subvi"
    assert any(item["k"] == "casestructure" for item in outline)
    # Offsets must land on the declaration itself.
    hit = by_name["HW AO Mapping"]
    assert pseudo[hit["o"]:].startswith("ctl_HW_AO_Mapping=")


def test_outline_keeps_containers_when_fields_overflow_the_cap():
    """Dropping every field once cost exactly the entry the user asked about."""

    lines = ['ctl_Root=panel.addCluster(data={},is_indicator=False,label="Root")']
    lines += [
        '_=ctl_Root.panel.addArray(data=[],is_indicator=False,label="f{}")'.format(i)
        for i in range(400)
    ]
    lines.append(
        'ctl_Deep=ctl_Root.panel.addCluster(data={},is_indicator=False,label="Deep")'
    )
    outline = build_pseudocode_outline("\n".join(lines))
    kinds = {item["n"]: item["k"] for item in outline}

    assert len(outline) <= 80
    assert kinds["Root"] == "control"
    assert kinds["Deep"] == "cluster"
    # Sampled fields still span the file instead of only its head.
    fields = [item for item in outline if item["k"] == "field"]
    assert fields and fields[-1]["o"] > fields[0]["o"]
    assert outline == sorted(outline, key=lambda item: item["o"])


def test_outline_survives_ahead_of_the_previews(registry):
    """Truncation eats the tail; the index must not be what gets eaten."""

    reg, vi_path, long_pseudo = registry
    payload = {
        "tool": "inspect_vi",
        "subvi_paths": [],
        "pseudo_outline": [{"o": 10, "k": "cluster", "n": "Needle"}],
        "pseudo_code": long_pseudo,
        "subvi_info": long_pseudo,
    }

    text = tool_result_text(payload)

    assert "pseudo_outline" in text
    assert "Needle" in text


def test_inspect_preview_is_marked_as_partial(registry):
    reg, vi_path, long_pseudo = registry
    compacted = _compact_model_value({"pseudo_code": long_pseudo}["pseudo_code"],
                                     key="pseudo_code")

    assert compacted["chars"] == len(long_pseudo)
    assert len(compacted["preview"]) < len(long_pseudo)
    # The model must be told how to get the rest, not just that it is truncated.
    assert "read_vi_section" in compacted["note"]


def test_paging_reaches_content_past_the_preview(registry):
    reg, vi_path, long_pseudo = registry

    offset = 0
    seen = ""
    for _ in range(20):
        page = reg.execute(
            "read_vi_section",
            {"vi_path": str(vi_path), "offset": offset, "max_chars": 9000},
        )
        seen += page["section_text"]
        offset = page["next_offset"]
        if page["eof"]:
            break

    assert seen == long_pseudo
    assert _MARKER in seen


def test_section_text_survives_model_compaction(registry):
    """A re-trim in _compact_model_value would defeat paging entirely."""

    reg, vi_path, _ = registry
    page = reg.execute(
        "read_vi_section",
        {"vi_path": str(vi_path), "offset": 29000, "max_chars": 4000},
    )

    assert _MARKER in page["section_text"]
    assert _MARKER in tool_result_text(page)


def test_offset_past_the_end_is_reported_not_crashed(registry):
    reg, vi_path, long_pseudo = registry

    page = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "offset": 10 ** 9}
    )

    assert page["eof"] is True
    assert page["section_text"] == ""
    assert page["total_chars"] == len(long_pseudo)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"offset": -5}, 0),
        ({"offset": "abc"}, 0),
        ({"offset": None}, 0),
    ],
)
def test_bad_offsets_fall_back_to_the_start(registry, raw, expected):
    reg, vi_path, _ = registry
    page = reg.execute("read_vi_section", dict(raw, vi_path=str(vi_path)))

    assert page["offset"] == expected


def test_max_chars_is_clamped(registry):
    reg, vi_path, _ = registry

    huge = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "max_chars": 10 ** 6}
    )
    tiny = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "max_chars": 1}
    )

    assert huge["returned_chars"] <= 9000
    assert tiny["returned_chars"] >= 500


def test_paging_still_honours_the_permission_gate(tmp_path, monkeypatch):
    vi_path = tmp_path / "Unapproved.vi"
    vi_path.write_bytes(b"RSRC")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode("ask")

    with pytest.raises(PermissionError):
        reg.execute("read_vi_section", {"vi_path": str(vi_path)})


@pytest.mark.parametrize(
    "text",
    [
        "我需要进一步解析子 VI 来整理完整逻辑。让我检查直接依赖的子 VI。",
        "好的，接下来我会逐个读取这 4 个子 VI。",
        "正在读取核心子 VI…",
    ],
)
def test_announced_reads_are_detected(text):
    assert announces_pending_tool_work(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "以上就是完整的代码逻辑整理，四个数组均已说明。",
        "该 VI 只对 AI/AO 的 scale 与 offset 做校准，其余字段原样透传。",
        "",
    ],
)
def test_finished_answers_are_not_nudged(text):
    assert announces_pending_tool_work(text) is False

def test_complete_coverage_ledger_lists_every_unseen_range(registry):
    reg, vi_path, long_pseudo = registry
    reg._record_inspection(
        vi_path,
        {
            "pseudo_code": long_pseudo,
            "pseudo_total_chars": len(long_pseudo),
            "subvi_paths": [],
        },
    )

    report = reg.pseudocode_coverage()[0]

    assert report["covered_chars"] == 2400
    assert report["coverage_complete"] is False
    assert report["missing_ranges"][0] == {"offset": 2400, "max_chars": 9000}
    assert sum(item["max_chars"] for item in report["missing_ranges"]) == (
        len(long_pseudo) - 2400
    )

    for request in list(report["missing_ranges"]):
        reg.execute("read_vi_section", {"vi_path": str(vi_path), **request})

    completed = reg.pseudocode_coverage()[0]
    assert completed["covered_chars"] == len(long_pseudo)
    assert completed["coverage_percent"] == 100.0
    assert completed["coverage_complete"] is True
    assert completed["missing_ranges"] == []


def test_full_source_cache_keeps_code_beyond_tool_preview_limit(registry):
    reg, vi_path, _ = registry
    long_pseudo = ("a" * 65000) + "TAIL_BRANCH_NEEDLE" + ("z" * 2000)
    revision = reg._inspection_cache_key(vi_path)
    reg._pseudo_source_cache[revision] = long_pseudo

    page = reg.execute(
        "read_vi_section",
        {"vi_path": str(vi_path), "offset": 64000, "max_chars": 4000},
    )

    assert "TAIL_BRANCH_NEEDLE" in page["section_text"]
    assert page["total_chars"] == len(long_pseudo)
    assert page["coverage"]["coverage_complete"] is False
