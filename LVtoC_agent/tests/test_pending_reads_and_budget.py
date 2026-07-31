"""Structural continue-trigger, and how paged sections behave under budget pressure.

The trigger used to guess from reply wording.  It now asks the registry what is
still unparsed, which cannot drift with model phrasing.  Paged sections are the
bulkiest thing in context and the only part that can be fetched back exactly, so
they are evicted whole rather than middle-trimmed into a useless fragment.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lv_trans.desktop_client import (
    _SECTION_STUB_HEADER,
    _fit_messages_to_budget,
    _is_refetchable_section,
    agent_may_self_read,
    pending_subvi_reads,
)
from lv_trans.desktop_tools import DesktopToolRegistry, VI_PERMISSION_AUTO


@pytest.fixture
def registry(tmp_path, monkeypatch):
    main = tmp_path / "Main.vi"
    child_a = tmp_path / "Child A.vi"
    child_b = tmp_path / "Child B.vi"
    for item in (main, child_a, child_b):
        item.write_bytes(b"RSRC")

    payloads = {
        main.name: [str(child_a), str(child_b)],
        child_a.name: [],
        child_b.name: [],
    }

    def fake_inspect(self, vi_path):
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "pseudo_code": "x" * 500,
            "subvi_paths": payloads[Path(vi_path).name],
        }
        self._record_inspection(Path(vi_path), payload)
        return payload

    monkeypatch.setattr(DesktopToolRegistry, "_inspect_vi", fake_inspect)
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    return reg, main, child_a, child_b


def test_unparsed_subvis_are_reported_after_the_parent_is_read(registry):
    reg, main, child_a, child_b = registry
    assert pending_subvi_reads(reg) == []

    reg.execute("inspect_vi", {"vi_path": str(main)})

    assert sorted(pending_subvi_reads(reg)) == sorted([str(child_a), str(child_b)])


def test_pending_shrinks_as_children_are_read(registry):
    reg, main, child_a, child_b = registry
    reg.execute("inspect_vi", {"vi_path": str(main)})
    reg.execute("inspect_vi", {"vi_path": str(child_a)})

    assert pending_subvi_reads(reg) == [str(child_b)]

    reg.execute("inspect_vi", {"vi_path": str(child_b)})
    assert pending_subvi_reads(reg) == []


def _memory(local_path, children):
    return {
        "role": "system",
        "kind": "tool_memory",
        "local_path": str(local_path),
        "subvi_paths": [str(child) for child in children],
        "content": "记忆",
    }


def test_pending_comes_from_tool_memory_when_the_registry_is_cold(registry):
    """The reported miss: host reused a remembered result, so nothing re-parsed.

    A fresh registry knows nothing, but the conversation plainly lists unread
    children — reading only the registry returned [] on exactly the turns that
    needed the nudge.
    """

    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    cold.set_permission_mode(VI_PERMISSION_AUTO)
    work = [_memory(main, [child_a, child_b])]

    assert cold.pending_subvi_paths() == []
    assert sorted(pending_subvi_reads(cold, work)) == sorted(
        [str(child_a), str(child_b)]
    )


def test_memory_marks_its_own_vi_as_already_read(registry):
    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    work = [_memory(main, [child_a, child_b]), _memory(child_a, [])]

    assert pending_subvi_reads(cold, work) == [str(child_b)]

    work.append(_memory(child_b, []))
    assert pending_subvi_reads(cold, work) == []


def test_pending_dedupes_across_memory_and_registry(registry):
    reg, main, child_a, child_b = registry
    reg.execute("inspect_vi", {"vi_path": str(main)})
    work = [_memory(main, [child_a, child_b])]

    pending = pending_subvi_reads(reg, work)

    assert sorted(pending) == sorted([str(child_a), str(child_b)])
    assert len(pending) == len(set(pending))


def test_path_casing_does_not_resurrect_a_read_vi(registry):
    _, main, child_a, _ = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    work = [
        _memory(main, [str(child_a).upper()]),
        _memory(str(child_a).lower(), []),
    ]

    assert pending_subvi_reads(cold, work) == []


def test_self_read_is_gated_on_the_permission_mode(registry):
    reg, main, _, _ = registry
    assert agent_may_self_read(reg) is True

    reg.set_permission_mode("ask")
    assert agent_may_self_read(reg) is False


def test_missing_registry_api_is_tolerated():
    assert pending_subvi_reads(object()) == []
    assert agent_may_self_read(object()) is False


def _section_message(offset=0, size=6000):
    return {
        "role": "tool",
        "name": "read_vi_section",
        "content": json.dumps(
            {
                "vi_path": r"D:\x\Big.vi",
                "offset": offset,
                "next_offset": offset + size,
                "section_text": "s" * size,
            },
            ensure_ascii=False,
        ),
    }


def test_sections_are_evicted_before_other_tool_output():
    section = _section_message()
    other = {"role": "tool", "name": "inspect_vi", "content": "y" * 6000}
    messages = [section, other, {"role": "user", "content": "问题"}]

    # Budget that dropping the section alone satisfies.
    _fit_messages_to_budget(messages, budget=8000)

    assert messages[0]["content"].startswith("[伪代码分段已从上下文移除")
    # The non-refetchable result keeps its content until sections are exhausted.
    assert messages[1]["content"] == "y" * 6000


def test_stub_carries_enough_to_fetch_the_same_slice_again():
    messages = [_section_message(offset=18000, size=9000)]

    _fit_messages_to_budget(messages, budget=200)

    stub = messages[0]["content"]
    assert "offset=18000" in stub
    assert r"D:\x\Big.vi" in stub
    assert "read_vi_section" in stub


def test_already_stubbed_sections_are_not_reprocessed():
    messages = [_section_message(), _section_message(offset=9000)]
    _fit_messages_to_budget(messages, budget=100)

    assert all(
        str(m["content"]).startswith("[伪代码分段已从上下文移除") for m in messages
    )
    assert all(not _is_refetchable_section(m) for m in messages)


def test_unparseable_section_still_yields_a_usable_stub():
    messages = [{"role": "tool", "name": "read_vi_section", "content": "not json" * 200}]

    _fit_messages_to_budget(messages, budget=100)

    assert messages[0]["content"].startswith("[伪代码分段已从上下文移除")
    assert "read_vi_section" in messages[0]["content"]

def test_complete_analysis_page_is_preserved_until_coverage_note_exists():
    section = _section_message(size=6000)
    section["coverage_note_pending"] = True
    assistant = {"role": "assistant", "content": "a" * 6000}
    latest = {"role": "user", "content": "继续完整解析"}
    messages = [section, assistant, latest]

    _fit_messages_to_budget(messages, budget=7600)

    assert messages[0]["content"] == section["content"]
    assert not str(messages[0]["content"]).startswith(_SECTION_STUB_HEADER)
    assert len(str(messages[1]["content"])) < 6000
