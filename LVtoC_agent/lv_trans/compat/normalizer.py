"""Normalize raw vi_advisor output to internal framework format."""

from __future__ import annotations

from dataclasses import dataclass, field

from .raw_parser import RawAdvisorOutput


@dataclass
class InternalFormat:
    """Version-agnostic internal representation after compat layer."""

    vi_path: str
    vi_name: str
    pseudo: str              # cleaned block-diagram pseudo-Python
    subvi_info: str          # raw connector / terminal text from advisor
    connector_pane: list[dict] = field(default_factory=list)  # legacy kind-only projection
    source: str = "unknown"  # AdvisorSource value — for debug / version forks
    diagram_image: str | None = None
    terminal_image: str | None = None
    compat_version: int = 2  # connector parsing and evidence-preserving pseudo cleanup
    connector_contract: dict = field(default_factory=dict)  # complete recursive interface facts


def normalize_advisor_output(raw: RawAdvisorOutput) -> InternalFormat:
    pseudo = _normalize_pseudo(raw.pseudo)
    subvi_info = _normalize_subvi_info(raw.subvi_info)
    from ..graph.interface_parser import parse_interface

    iface = parse_interface(subvi_info)
    connector = [
        {"direction": t.direction.value, "name": t.name, "type": t.lv_type.kind.value}
        for t in iface.terminals
    ]
    return InternalFormat(
        vi_path=raw.vi_path,
        vi_name=raw.vi_name,
        pseudo=pseudo,
        subvi_info=subvi_info,
        connector_pane=connector,
        connector_contract=iface.to_dict(),
        source=raw.source.value,
        diagram_image=raw.diagram_image,
        terminal_image=raw.terminal_image,
    )


def _normalize_pseudo(text: str) -> str:
    """Normalize newlines without discarding Advisor provenance/directives.

    Parser and lowering stages already ignore comment-only lines.  Keeping them
    here preserves standalone ``#BASE_PATH`` directives and extraction evidence
    for later compatibility routing and regression fixtures.
    """

    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    return "\n".join(line.rstrip() for line in lines).strip()


def _normalize_subvi_info(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # parse_interface accepts both spellings; canonicalize the legacy compact form
    # so persisted compatibility artifacts remain human-readable.
    return text.replace("InputOutput", "Input/Output").strip()


def _extract_connector_pane(subvi_info: str) -> list[dict]:
    """Project the shared interface parser back to the compat dict contract."""

    # Local import avoids a package-initialization cycle through semantic.document.
    from ..graph.interface_parser import parse_interface

    return [
        {"direction": terminal.direction.value, "name": terminal.name, "type": terminal.lv_type.kind.value}
        for terminal in parse_interface(subvi_info).terminals
    ]


_PURE_NORMALIZE = normalize_advisor_output
_PURE_NORMALIZE_PSEUDO = _normalize_pseudo
_PURE_NORMALIZE_SUBVI = _normalize_subvi_info

_PURE_FACT_TYPES = (InternalFormat,)
_PURE_NORMALIZE_HELPERS = tuple((name, value) for name, value in list(globals().items())
                                if callable(value))


from ..common.native_snapshot import capture_native_namespace as _capture_rule_material_native

_RULE_MATERIAL_NATIVE = _capture_rule_material_native(globals())
