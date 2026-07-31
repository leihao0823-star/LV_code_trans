"""Polymorphic VI fast-fail — a poly VI has no diagram to extract.

Regression: ``get_labview_vi_content`` on a polymorphic VI drove
``VI2Python_Panel_Controls_to_Code.vi`` into LabVIEW Error 1055 ("Object
reference is invalid"), whose modal dialog stalled COM until DialogGuard
dismissed it and the session was restarted.  Probing ``VI.VIType`` first turns
that into an immediate, actionable error naming the instance VIs.
"""

from __future__ import annotations

import pytest

from lv_trans.bridge.client import (
    PolymorphicViError,
    ViAdvisorClient,
    _polymorphic_instance_order,
    _resolve_callee_paths,
)

# Deliberately not in instance order: this is how VI.Callees actually comes back
# for StarSim_File_GetElement.vi, while selection=0 is (ByName).
_INSTANCE_NAMES = [
    "FileFormat.lvlib:StarSim_GetElement(ByValue).vi",
    "FileFormat.lvlib:StarSim_GetElement(ByIndex).vi",
    "FileFormat.lvlib:StarSim_GetElement(ByName).vi",
]
_FILE_ORDER = ["ByName", "ByIndex", "ByValue"]


def _instance_table(tags):
    """Instance names as LabVIEW stores them: Pascal strings, table order."""

    blob = b""
    for tag in tags:
        name = "StarSim_GetElement({}).vi".format(tag).encode()
        blob += bytes([len(name)]) + name
    return blob


@pytest.fixture
def poly_tree(tmp_path):
    """Mirror the real layout: poly VI in Method/, instances in subVIs/."""

    method = tmp_path / "FileFormat" / "Method"
    subvis = tmp_path / "FileFormat" / "subVIs"
    method.mkdir(parents=True)
    subvis.mkdir(parents=True)
    poly = method / "StarSim_File_GetElement.vi"
    poly.write_bytes(b"RSRC" + _instance_table(_FILE_ORDER))
    for name in _INSTANCE_NAMES:
        (subvis / name.split(":")[-1]).write_bytes(b"RSRC")
    return poly, subvis


def _client(monkeypatch, vi_type, callees):
    client = ViAdvisorClient()
    monkeypatch.setattr(
        ViAdvisorClient,
        "probe_vi_type",
        lambda self, path: (vi_type, list(callees)),
    )
    return client


def test_polymorphic_target_fails_before_invoking_tool(monkeypatch, poly_tree):
    poly, subvis = poly_tree
    client = _client(monkeypatch, 4, _INSTANCE_NAMES)
    monkeypatch.setattr(
        ViAdvisorClient,
        "_invoke_tool",
        lambda *a, **k: pytest.fail("tool VI must not run for a polymorphic VI"),
    )

    with pytest.raises(PolymorphicViError) as ei:
        client.get_vi_content(poly)

    # Instance-table order, NOT the Callees order the probe returned.
    assert ei.value.instances == [
        str(subvis / "StarSim_GetElement({}).vi".format(tag)) for tag in _FILE_ORDER
    ]
    message = str(ei.value)
    assert "多态 VI" in message
    assert "selection=0 -> {}".format(
        subvis / "StarSim_GetElement(ByName).vi"
    ) in message


def test_standard_target_still_invokes_tool(monkeypatch, poly_tree):
    poly, _ = poly_tree
    client = _client(monkeypatch, 1, ["FileFormat.lvlib:Some_SubVI.vi"])
    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "pseudo code")

    assert client.get_vi_content(poly) == "pseudo code"


def test_probe_failure_degrades_to_previous_behaviour(monkeypatch, poly_tree):
    """A dead probe must not block extraction that would otherwise succeed."""

    poly, _ = poly_tree
    client = ViAdvisorClient()

    def _boom(self, path):
        raise RuntimeError("COM down")

    monkeypatch.setattr(ViAdvisorClient, "probe_vi_type", _boom)
    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "pseudo code")

    assert client.get_vi_content(poly) == "pseudo code"


def test_probe_can_be_disabled(monkeypatch, poly_tree):
    poly, _ = poly_tree
    monkeypatch.setenv("LV_TRANS_VITYPE_PROBE", "0")
    client = ViAdvisorClient()
    monkeypatch.setattr(
        ViAdvisorClient,
        "probe_vi_type",
        lambda self, path: pytest.fail("probe must not run when disabled"),
    )
    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "pseudo code")

    assert client.get_vi_content(poly) == "pseudo code"


def test_selection_index_resolves_to_instance(monkeypatch, poly_tree):
    """selection=N from the pseudo-code must index polymorphic_instances()."""

    poly, subvis = poly_tree
    client = _client(monkeypatch, 4, _INSTANCE_NAMES)

    instances = client.polymorphic_instances(poly)

    assert instances[0] == str(subvis / "StarSim_GetElement(ByName).vi")
    assert instances[1] == str(subvis / "StarSim_GetElement(ByIndex).vi")
    assert instances[2] == str(subvis / "StarSim_GetElement(ByValue).vi")


def test_polymorphic_instances_empty_for_standard_vi(monkeypatch, poly_tree):
    poly, _ = poly_tree
    client = _client(monkeypatch, 1, ["FileFormat.lvlib:Some_SubVI.vi"])

    assert client.polymorphic_instances(poly) == []


def test_unknown_order_is_not_published_as_selection_index(monkeypatch, tmp_path):
    """A binary without the instance names must not yield a bogus index."""

    poly = tmp_path / "Poly.vi"
    poly.write_bytes(b"RSRC")  # names absent
    names = ["Lib.lvlib:A.vi", "Lib.lvlib:B.vi"]

    assert _polymorphic_instance_order(str(poly), names) is None

    client = _client(monkeypatch, 4, names)
    assert client.polymorphic_instances(poly) == []

    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "unused")
    with pytest.raises(PolymorphicViError) as ei:
        client.get_vi_content(poly)

    assert ei.value.ordered is False
    assert "selection=" not in str(ei.value)
    assert "顺序未知" in str(ei.value)


def test_resolve_callee_paths_keeps_unresolvable_names(poly_tree):
    poly, subvis = poly_tree
    resolved = _resolve_callee_paths(
        str(poly),
        ["FileFormat.lvlib:StarSim_GetElement(ByName).vi", "Other.lvlib:Missing.vi"],
    )

    assert resolved == [
        str(subvis / "StarSim_GetElement(ByName).vi"),
        "Other.lvlib:Missing.vi",
    ]
