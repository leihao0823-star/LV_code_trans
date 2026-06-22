---
name: labview-code-trans
description: >-
  Converts LabVIEW VIs to Python or C using vi_advisor pseudo-code extraction.
  Use when translating LabVIEW code, converting .vi files, migrating StarSim/FPGA
  logic, or building LabVIEW-to-Python/C automation.
---

# LabVIEW Code Translation

## Architecture (v2.3)

```
vi_advisor → compat/normalizer
  ├── call_graph → dependency
  ├── interface_parser → type_system
  └── pseudo → Rule Frontend + AI Semantic → semantic.json
            ↓
Enhanced Typed IR (semantic_name, confidence, algorithm)
            ↓
Capability Strategy → Pipeline → optimize → generate → Golden → LLM Patch
```

**Never** build dependencies from pseudo. Use `call_graph.parse_call_graph()`.
**Registry**: `is_stale(ir_hash, interface_hash, semantic_hash, deps)`.
**Semantic**: `output/semantic/*.semantic.json`; wire LLM via `build_semantic_document(ai_fn=...)`.
**Capability**: `capability_strategy.json` → standard | semantic_enhanced | ai_required | manual_review | native_wrapper.

## Phase 1 — Extract (Python bridge)

From repo root:

```bash
cd LVtoC_agent
pip install pywin32
python -m lv_trans "path/to/target.vi" --target python --output output
```

Produces:
- `output/<vi_name>.pseudo.py` — block diagram as pseudo-Python
- `output/<vi_name>.meta.json` — subVI interface + errors

Requires LabVIEW 2020+ running (or auto-launched via COM) and `vi_advisor` at:
`C:\Program Files (x86)\National Instruments\LabVIEW 2020\examples\VIRobotics\AI Agent\tools\vi_advisor`

Override with env `LV_TOOLS_ROOT`.

## Phase 2 — Batch convert (directory + registry)

Convert an entire folder; subVIs are converted first and cached:

```bash
cd LVtoC_agent
python -m lv_trans "D:/path/to/vi_folder" --folder --target c --output output
```

Behavior:
1. **Discover** all `.vi` under the folder
2. **Extract** pseudo-code via vi_advisor
3. **Topological sort** — leaf subVIs before callers
4. **Registry lookup** — if a subVI is already in `conversion_registry.json`, **reuse** it (skip re-conversion)
5. **Generate** one function per VI; parent code imports/includes registered subVI functions

Outputs:
- `output/conversion_registry.json` — VI path → function name, source file, signature
- `output/<lang>/*.py` or `*.c` + `*.h`
- `output/pseudo/*.pseudo.py` — intermediate pseudo-code
- `output/batch_report.json` — per-VI status: `converted` | `reused` | `failed`

Re-run is incremental: unchanged VIs show `reused`. Use `--force` to rebuild all.

### Workflow checklist (LLM refinement)

```
- [ ] Run batch extract first: python -m lv_trans <folder> --folder
- [ ] Review failed items in batch_report.json
- [ ] For C: refine generated bodies using pseudo/ comments + StarSim examples
- [ ] Map ter_* names to meaningful identifiers from context
- [ ] Cross-check connector pane vs generated function signature
```

### vi_advisor tools

| Tool | When to use |
|------|-------------|
| `get_labview_vi_content` | Full block-diagram logic |
| `get_subvi_info` | Connector pane, call signature only |
| `get_vis_of_a_folder` | Discover VIs in a project folder |
| `get_labview_example_folder` | Find NI example VIs |

### Pseudo-code conventions

- `ter*` variables = unnamed LabVIEW terminals; rename using wire context and control labels.
- SubVI calls appear as function calls in pseudo-code; match types from `get_subvi_info`.
- Shift-register and feedback nodes may need explicit state variables in C.

### Target: Python

- Prefer plain functions + dataclasses for clusters.
- Use `numpy` only when pseudo-code implies array math.
- Keep I/O boundaries explicit (match VI connector pane).

### Target: C

Follow existing project style in `LVtoC_agent/StarSim FPGA/Trans/*.c`:
- `#define` for array bounds, `typedef struct` for LabVIEW clusters
- `bool` for LabVIEW booleans, `double` for DBL, `int` for I32
- One `.c` file per top-level VI; header for shared structs
- Comment mapping: `/* 对应 LabVIEW: <node name> */`

## Phase 3 — Validate

1. Compare function inputs/outputs with `get_subvi_info` output.
2. Trace subVI call graph — no orphan references.
3. For numeric pipelines, spot-check key intermediate values against LabVIEW if possible.

## Failure modes

| Symptom | Action |
|---------|--------|
| `IsBroken` on target VI | Open VI in LabVIEW, fix broken run arrow, save |
| Empty `vi_content` | Verify VI path; ensure LabVIEW version matches tool VIs |
| COM `Member not found` | Use `win32com.client.dynamic.Dispatch` (see `lv_trans/bridge/client.py`) |
| Encoding garble | Read/write UTF-8 explicitly |

## Reference examples

Converted C samples: `LVtoC_agent/StarSim FPGA/Trans/`
Python bridge: `LVtoC_agent/lv_trans/`
