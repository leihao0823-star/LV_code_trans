"""Isolated SubVI collection and parent fan-in."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from lv_trans.desktop_subvi_analysis import ChildAnalysisSummary, SubVIAnalysisJob, SubVIAnalysisRunner
from lv_trans.common.logger import log_event
from lv_trans.llm.contracts import resolve_model_descriptor
from lv_trans.llm.model_settings import ModelSettings
from lv_trans.agent.tools import ToolBudgetExceeded
from lv_trans.llm.message_context import (
    _DIGEST_INTERNAL_ID_RE,
    _clean_digest_text,
    _critical_fact_lines,
    _OUTPUT_TRUNCATED,
    _CONTEXT_TRUNCATED,
    _MEMORY_HEADER,
    _TOOL_MEMORY_HEADER,
    _SECTION_STUB_HEADER,
    _MAX_PENDING_NUDGES,
    _MAX_COMPLETE_COVERAGE_NUDGES,
    _MAX_TOOL_ARGUMENT_CHARS,
    _MAX_AGENT_ROUNDS,
    _MAX_COMPLETE_AGENT_ROUNDS,
    _MAX_TOOL_ROUNDS,
    _MAX_COMPLETE_TOOL_ROUNDS,
    _MAX_TOOL_CALLS,
    _MAX_COMPLETE_TOOL_CALLS,
    _MAX_NESTED_SUBVI_AGENT_ROUNDS,
    _MAX_NESTED_SUBVI_TOOL_CALLS,
    _MAX_CIRCUIT_RECOVERIES,
    _MAX_LENGTH_CONTINUATIONS,
    _CONTINUATION_TAIL_CHARS,
    _LENGTH_CONTINUATION_CONTEXT_RESERVE,
    _ARTIFACT_FIELD_RE,
    _collect_artifact_paths,
    _artifact_path_hint,
    _output_truncated_notice,
    _length_finish_notice,
    _trim_middle,
    _context_message_size,
    _safe_tool_json,
    _conversation_groups,
    _compact_tool_memory_content,
    _memory_snippet,
    _summarize_omitted_messages,
    _fit_messages_to_budget,
    _is_refetchable_section,
    _section_stub,
    _continuation_bridge_message,
    compact_messages,
)

def _latest_logic_tree_file(messages: Iterable[Dict[str, object]]) -> str:
    """最近一次确定性递归逻辑树的 JSON 产物路径（无树返回空串）。"""

    for message in reversed(list(messages)):
        if not isinstance(message, dict) or message.get("kind") != "tool_memory":
            continue
        tree_file = str(message.get("logic_tree_file") or "").strip()
        if tree_file:
            return tree_file
    return ""


def _logic_tree_child_nodes(tree_file: str) -> List[Dict[str, Any]]:
    """树 JSON 里 depth>0 且解析成功的子节点（主 VI 仍由主上下文自己读）。"""

    try:
        data = json.loads(Path(tree_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    nodes = data.get("nodes_by_path") if isinstance(data, dict) else None
    if not isinstance(nodes, dict):
        return []
    children: List[Dict[str, Any]] = []
    for node in nodes.values():
        if not isinstance(node, dict):
            continue
        path = str(node.get("vi_path") or "").strip()
        try:
            depth = int(node.get("depth") or 0)
        except (TypeError, ValueError):
            depth = 0
        if not path or depth <= 0:
            continue
        if str(node.get("status") or "") not in {"succeeded", "degraded"}:
            continue
        children.append(node)
    return children


def _subvi_analyzed_keys(messages: Iterable[Dict[str, object]]) -> set:
    """已由子 Agent 独立分析过的路径键（其 tool_memory.local_path）。"""

    keys = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("kind") != "tool_memory":
            continue
        if str(message.get("tool_name") or "") != "subvi_agent_analysis":
            continue
        local_path = str(message.get("local_path") or "").strip()
        if local_path:
            keys.add(os.path.normcase(os.path.normpath(local_path)))
    return keys


def _logic_tree_root_node(tree_file: str) -> Dict[str, Any]:
    """树 JSON 里 depth==0 的根节点（主 VI）；无树/无根返回空 dict。"""

    try:
        data = json.loads(Path(tree_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    nodes = data.get("nodes_by_path") if isinstance(data, dict) else None
    if not isinstance(nodes, dict):
        return {}
    for node in nodes.values():
        if not isinstance(node, dict):
            continue
        try:
            depth = int(node.get("depth") or 0)
        except (TypeError, ValueError):
            depth = 0
        if depth == 0 and str(node.get("status") or "") in {
            "succeeded",
            "degraded",
        }:
            return node
    return {}


def _latest_inspected_vi_path(messages: Iterable[Dict[str, object]]) -> str:
    """最近一次读取过（tool_memory.local_path）的 VI：无树时的主 VI 候选。"""

    for message in reversed(list(messages)):
        if not isinstance(message, dict) or message.get("kind") != "tool_memory":
            continue
        if str(message.get("tool_name") or "") == "subvi_agent_analysis":
            # 子分析记忆的 local_path 可能是任意子 VI，不能当主 VI 候选。
            continue
        local_path = str(message.get("local_path") or "").strip()
        if local_path.lower().endswith(".vi"):
            return local_path
    return ""



class SubtaskCoordinator:
    """Collect and fan-in isolated SubVI jobs; runner owns SCC scheduling."""

    def _subvi_analysis_materials(
        self,
        tool_registry: Any,
        vi_path: str,
    ) -> tuple[str, str, List[str]]:
        """Return cached pseudo-code, interface text, and a label-only outline."""

        path = Path(vi_path)
        key = os.path.normcase(os.path.normpath(vi_path))
        pseudo = ""
        subvi_info = ""
        outline: List[str] = []

        tree_pseudo = getattr(tool_registry, "_logic_tree_pseudo_by_path", None)
        if isinstance(tree_pseudo, dict):
            pseudo = str(tree_pseudo.get(key) or "")

        cache_key = None
        cache_key_reader = getattr(tool_registry, "_inspection_cache_key", None)
        if callable(cache_key_reader):
            try:
                cache_key = cache_key_reader(path)
            except (OSError, TypeError, ValueError):
                cache_key = None
        if cache_key is not None:
            info_cache = getattr(tool_registry, "_subvi_info_cache", None)
            if isinstance(info_cache, dict):
                subvi_info = str(info_cache.get(cache_key) or "")
            inspect_cache = getattr(tool_registry, "_inspect_cache", None)
            if isinstance(inspect_cache, dict):
                payload = inspect_cache.get(cache_key)
                if isinstance(payload, dict):
                    outline = self._normalized_pseudo_outline(
                        payload.get("pseudo_outline")
                    )
                    if not subvi_info:
                        subvi_info = str(payload.get("subvi_info") or "")

        if not pseudo.strip():
            reader = getattr(tool_registry, "_full_pseudo_for", None)
            if callable(reader):
                try:
                    pseudo = str(reader(path) or "")
                except Exception:  # noqa: BLE001 - cache miss falls through
                    pseudo = ""

        records = getattr(tool_registry, "_logic_tree_record_by_path", None)
        if isinstance(records, dict):
            record_file = str(records.get(key) or "")
            if record_file:
                record = self._read_record_payload(record_file)
                if not pseudo.strip():
                    pseudo = str(record.get("pseudo_code") or "")
                if not subvi_info:
                    subvi_info = str(record.get("subvi_info") or "")
                if not outline:
                    outline = self._normalized_pseudo_outline(
                        record.get("pseudo_outline")
                    )
        return pseudo, subvi_info, outline

    def _subvi_pseudo_text(self, tool_registry: Any, vi_path: str) -> str:
        """Backward-compatible pseudo-code accessor for existing callers."""

        return self._subvi_analysis_materials(tool_registry, vi_path)[0]

    @staticmethod
    def _normalized_pseudo_outline(raw_outline: Any) -> List[str]:
        """Drop offsets and extractor IDs from a model-facing pseudo-code outline."""

        if not isinstance(raw_outline, list):
            return []
        values: List[str] = []
        for item in raw_outline:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("k") or item.get("kind") or "").strip()
            name = str(item.get("n") or item.get("name") or "").strip()
            name = re.sub(
                r"\b(?:ter|reg|loopTunnel|ctl)_[A-Za-z0-9_]+\b",
                "",
                name,
            ).strip(" -:：()（）")
            if kind and name:
                line = "- {}：{}".format(kind, name)
            elif kind:
                line = "- {}".format(kind)
            elif name:
                line = "- {}".format(name)
            else:
                continue
            if line not in values:
                values.append(line)
            if len(values) >= 40:
                break
        return values

    @staticmethod
    def _offer_subvi_job(
        jobs: List[SubVIAnalysisJob],
        vi_path: str,
        pseudo: str,
        *,
        subvi_info: str = "",
        outline: Optional[List[str]] = None,
        vi_name: str = "",
        depth: int = 1,
        child_paths: Optional[List[str]] = None,
        child_summaries: Optional[List[ChildAnalysisSummary]] = None,
    ) -> bool:
        """Queue one complete job; leaf-first runner owns cache resolution."""

        if not str(pseudo).strip():
            return False
        jobs.append(
            SubVIAnalysisJob(
                vi_path=vi_path,
                pseudo_code=str(pseudo),
                subvi_info=str(subvi_info or ""),
                outline=list(outline or []),
                vi_name=vi_name,
                depth=depth,
                child_paths=list(child_paths or []),
                child_summaries=list(child_summaries or []),
            )
        )
        return True

    def _collect_subvi_analysis_jobs(
        self,
        tool_registry: Any,
        work: List[Dict[str, object]],
        stop_event: threading.Event,
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]],
        execute_turn_tool: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    ) -> List[SubVIAnalysisJob]:
        """Collect complete VI jobs; the runner resolves caches leaf-first."""

        jobs: List[SubVIAnalysisJob] = []

        from lv_trans.agent.runtime import pending_subvi_reads

        tree_file = _latest_logic_tree_file(work)
        extract_paths: List[str] = []
        # 冷缓存节点在批量提取后仍要还原树里的深度/直接子节点/接口，
        # 否则中间父节点会被当成无子叶子，摘要传播链在重启后断裂。
        extract_nodes: Dict[str, Dict[str, Any]] = {}
        tree_children = _logic_tree_child_nodes(tree_file) if tree_file else []
        if tree_children:
            for node in tree_children:
                vi_path = str(node["vi_path"])
                pseudo, subvi_info, outline = self._subvi_analysis_materials(
                    tool_registry,
                    vi_path,
                )
                if not pseudo.strip():
                    extract_paths.append(vi_path)
                    extract_nodes[vi_path] = node
                    continue
                try:
                    depth = int(node.get("depth") or 1)
                except (TypeError, ValueError):
                    depth = 1
                if not subvi_info and isinstance(node.get("interface"), dict):
                    subvi_info = json.dumps(
                        node["interface"],
                        ensure_ascii=False,
                        default=str,
                    )
                self._offer_subvi_job(
                    jobs,
                    vi_path,
                    pseudo,
                    subvi_info=subvi_info,
                    outline=outline,
                    vi_name=str(node.get("vi_name") or ""),
                    depth=depth,
                    child_paths=[
                        str(item).strip()
                        for item in node.get("resolved_children") or []
                        if str(item).strip()
                    ],
                )
        elif not stop_event.is_set():
            # Case A：无树或树无可用子节点 → pending 子 VI 先批量提取，
            # 走断路器/重启逻辑；提取失败的留给 nudge 兜底。
            extract_paths.extend(pending_subvi_reads(tool_registry, work))

        # 主 VI 材料先解析：冷根节点并入同一批量提取，而不是被静默跳过，
        # 否则最终综合只剩子 VI 清单、缺少主 VI 自身的流程与输出装配。
        root = _logic_tree_root_node(tree_file) if tree_file else {}
        if root:
            main_path = str(root.get("vi_path") or "")
            main_name = str(root.get("vi_name") or "")
        else:
            main_path = (
                _latest_inspected_vi_path(work) if not tree_children else ""
            )
            main_name = ""
        main_pseudo = ""
        main_subvi_info = ""
        main_outline: List[str] = []
        if main_path:
            (
                main_pseudo,
                main_subvi_info,
                main_outline,
            ) = self._subvi_analysis_materials(tool_registry, main_path)
            if not main_subvi_info and isinstance(root.get("interface"), dict):
                main_subvi_info = json.dumps(
                    root["interface"],
                    ensure_ascii=False,
                    default=str,
                )
            if (
                not main_pseudo.strip()
                and tree_children
                and main_path not in extract_nodes
            ):
                extract_paths.append(main_path)
                extract_nodes[main_path] = root

        if extract_paths and not stop_event.is_set():
            self._notify_tool(
                on_tool, "start", "inspect_vi_batch", {"vi_paths": extract_paths}
            )
            report = execute_turn_tool(
                "inspect_vi_batch", {"vi_paths": extract_paths}
            )
            self._notify_tool(on_tool, "done", "inspect_vi_batch", report)
            # 批量结果可能按响应上限截断，完整清单存放在 report_file。
            for summary in self._full_batch_results(report):
                if not isinstance(summary, dict) or not summary.get("ok"):
                    continue
                vi_path = str(summary.get("vi_path") or "").strip()
                if not vi_path:
                    continue
                node = extract_nodes.get(vi_path) or {}
                pseudo, subvi_info, outline = self._subvi_analysis_materials(
                    tool_registry,
                    vi_path,
                )
                if not pseudo.strip():
                    record_file = str(summary.get("record_file") or "")
                    record = (
                        self._read_record_payload(record_file)
                        if record_file
                        else {}
                    )
                    pseudo = str(record.get("pseudo_code") or "")
                    subvi_info = subvi_info or str(
                        record.get("subvi_info") or summary.get("subvi_info") or ""
                    )
                    outline = outline or self._normalized_pseudo_outline(
                        record.get("pseudo_outline")
                        or summary.get("pseudo_outline")
                    )
                subvi_info = subvi_info or str(summary.get("subvi_info") or "")
                outline = outline or self._normalized_pseudo_outline(
                    summary.get("pseudo_outline")
                )
                if not subvi_info and isinstance(node.get("interface"), dict):
                    subvi_info = json.dumps(
                        node["interface"],
                        ensure_ascii=False,
                        default=str,
                    )
                if not pseudo.strip():
                    continue
                if root and vi_path == main_path:
                    # 冷根节点提取成功：仍按 depth=0 携带全部直接子节点。
                    self._offer_subvi_job(
                        jobs,
                        vi_path,
                        pseudo,
                        subvi_info=subvi_info,
                        outline=outline,
                        vi_name=main_name,
                        depth=0,
                        child_paths=[
                            str(item).strip()
                            for item in root.get("resolved_children") or []
                            if str(item).strip()
                        ],
                    )
                    continue
                try:
                    depth = int(node.get("depth") or 1)
                except (TypeError, ValueError):
                    depth = 1
                self._offer_subvi_job(
                    jobs,
                    vi_path,
                    pseudo,
                    subvi_info=subvi_info,
                    outline=outline,
                    vi_name=str(node.get("vi_name") or ""),
                    depth=depth,
                    child_paths=[
                        str(item).strip()
                        for item in node.get("resolved_children") or []
                        if str(item).strip()
                    ],
                )

        # 主 VI：同样交给隔离子 Agent 完整读取（depth=0 → 叶子优先排序下
        # 最后执行，携带全部子节点精简摘要），主 agent 只消费摘要做总体分析。
        # 冷根节点已在上面随批量提取入队，这里只处理材料已可用的暖根。
        if main_path and main_pseudo.strip():
            main_children = (
                [
                    str(item).strip()
                    for item in root.get("resolved_children") or []
                    if str(item).strip()
                ]
                if root
                else [job.vi_path for job in jobs]
            )
            self._offer_subvi_job(
                jobs,
                main_path,
                main_pseudo,
                subvi_info=main_subvi_info,
                outline=main_outline,
                vi_name=main_name,
                depth=0,
                child_paths=main_children,
            )
        return jobs

    def _run_subvi_analysis_phase(
        self,
        tool_registry: Any,
        work: List[Dict[str, object]],
        stop_event: threading.Event,
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]],
        *,
        complete_analysis_requested: bool,
        execute_turn_tool: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    ) -> str:
        """Fan-out：每个 VI（主 VI + 子 VI）一个隔离子 Agent 完整读取并摘要。

        主 agent 只消费 fan-in 摘要做总体分析——主上下文不再分页长伪代码
        （分页笔记会被会话压缩丢弃）。门控：auto/full + 完整解析请求 +
        有可分析对象；ask 模式直接返回，维持现有「提示用户」行为。
        失败/取消 VI 不标记已读，留给 nudge 兜底。
        返回有界 digest（空串表示本阶段未产出）。
        """

        from lv_trans.agent.runtime import agent_may_analyze_discovered_subvis, TOOL_SYSTEM_INSTRUCTION
        from lv_trans.agent.prompts import PromptCompiler

        if stop_event.is_set() or not complete_analysis_requested:
            return ""
        restore = getattr(tool_registry, "restore_logic_tree", None)
        tree_file = _latest_logic_tree_file(work)
        if tree_file and callable(restore):
            restore(tree_file)
        if not agent_may_analyze_discovered_subvis(tool_registry):
            return ""
        try:
            jobs = self._collect_subvi_analysis_jobs(
                tool_registry, work, stop_event, on_tool, execute_turn_tool
            )
        except (ToolBudgetExceeded, InterruptedError):
            raise
        except Exception as exc:  # noqa: BLE001 - fan-out 失败不阻断主流程
            log_event(
                "subvi analysis collection failed: {}: {}".format(
                    type(exc).__name__, exc
                ),
                level="WARNING",
            )
            return ""

        digest_entries: List[tuple[int, str, str]] = []
        if jobs:
            def on_progress(stage: str, payload: Dict[str, Any]) -> None:
                if stage == "page":
                    self._notify_tool(
                        on_tool,
                        "progress",
                        "subvi_agent_analysis",
                        {
                            "vi_path": payload.get("vi_path", ""),
                            "vi_name": payload.get("vi_name", ""),
                            "current": payload.get("current", 1),
                            "total": payload.get("total", 1),
                        },
                    )

            snapshot = replace(self.settings)
            descriptor = resolve_model_descriptor(snapshot.model, snapshot.provider)
            runner = SubVIAnalysisRunner(
                self,
                getattr(tool_registry, "output_root", "output/desktop_agent"),
                on_progress=on_progress,
                client_factory=lambda: self._new_child_client(replace(snapshot)),
                provenance={
                    'effective_config_digest': self.run_configuration.digest,
                    'prompt_digest': self.compiled_prompt.digest,
                    'phase': 'analysis',
                    'phase_prompt_digests': {phase: PromptCompiler().compile(
                        self._phase_root_configuration.derive_phase(phase), phase=phase,
                        core_instruction=snapshot.system_prompt + '\n' + TOOL_SYSTEM_INSTRUCTION).digest
                        for phase in ('analysis', 'synthesis', 'refinement')},
                    "provider": descriptor.provider.value,
                    "wire_model": descriptor.wire_id,
                    "protocol": snapshot.api_protocol,
                    "effort": snapshot.reasoning_effort,
                    "thinking": snapshot.thinking_enabled,
                },
            )
            with self._response_lock:
                self._analysis_runner = runner
            self._notify_tool(
                on_tool,
                "start",
                "subvi_agent_analysis",
                {
                    "vi_paths": [job.vi_path for job in jobs],
                    "vi_names": [job.vi_name for job in jobs],
                    "total": len(jobs),
                },
            )
            try:
                outcomes = runner.analyze_many(jobs, stop_event=stop_event)
            except Exception as exc:  # noqa: BLE001 - 已完成的 VI 仍可 fan-in
                log_event(
                    "subvi analysis phase failed: {}: {}".format(
                        type(exc).__name__, exc
                    ),
                    level="WARNING",
                )
                outcomes = []
            finally:
                with self._response_lock:
                    self._analysis_runner = None
            for outcome in outcomes:
                entry = self._subvi_digest_entry(outcome)
                if entry:
                    try:
                        depth = int(outcome.job.depth)
                    except (TypeError, ValueError, AttributeError):
                        depth = 1
                    name = outcome.job.vi_name or Path(outcome.job.vi_path).stem
                    digest_entries.append((depth, name, entry))
                self._fan_in_subvi_analysis(
                    tool_registry,
                    work,
                    on_tool,
                    outcome,
                    quiet=bool(getattr(outcome, "cached", False)),
                )

        if not digest_entries:
            return ""
        limit = max(
            3000, int(getattr(self.settings, "max_input_chars", 48000)) // 4
        )
        return self._budget_subvi_digest_entries(digest_entries, limit)

    @staticmethod
    def _budget_subvi_digest_entries(
        entries: List[tuple[int, str, str]],
        limit: int,
    ) -> str:
        """Keep prioritized VI entries whole and name any omitted entries."""

        ordered = sorted(entries, key=lambda item: (item[0], item[1].lower()))
        kept: List[str] = []
        omitted: List[str] = []
        used = 0
        for _depth, name, entry in ordered:
            addition = len(entry) + (2 if kept else 0)
            if used + addition <= limit:
                kept.append(entry)
                used += addition
            else:
                omitted.append(name)
        if omitted:
            prefix = "- 因上下文预算省略的 VI 条目："
            while True:
                available = max(0, limit - used - (2 if kept else 0) - len(prefix))
                visible: List[str] = []
                names_used = 0
                for name in omitted:
                    addition = len(name) + (1 if visible else 0)
                    if names_used + addition > available:
                        break
                    visible.append(name)
                    names_used += addition
                hidden_count = len(omitted) - len(visible)
                suffix = "等 {} 个".format(len(omitted)) if hidden_count else ""
                name_text = "、".join(visible)
                if suffix:
                    name_text = (name_text + "，" if name_text else "") + suffix
                note = prefix + name_text
                addition = len(note) + (2 if kept else 0)
                if name_text and used + addition <= limit:
                    kept.append(note)
                    break
                if not kept:
                    break
                removed = kept.pop()
                used -= len(removed) + (2 if kept else 0)
                removed_name = next(
                    (
                        name
                        for _depth, name, entry in ordered
                        if entry == removed
                    ),
                    "其他 VI",
                )
                omitted.insert(0, removed_name)
        return "\n\n".join(kept)

    @staticmethod
    def _subvi_digest_entry(outcome: Any) -> str:
        """Render parent-safe compact logic plus provenance-preserving facts."""

        if outcome.status not in {"succeeded", "degraded"}:
            return ""
        fact_lines = _critical_fact_lines(
            getattr(outcome, "critical_facts", []),
            limit=2200,
        )
        if not str(outcome.compact_summary or "").strip() and not fact_lines:
            return ""
        name = outcome.job.vi_name or Path(outcome.job.vi_path).stem
        try:
            depth = int(outcome.job.depth)
        except (TypeError, ValueError, AttributeError):
            depth = 1
        role = "主 VI" if depth == 0 else "子 VI"
        status_note = ""
        reasons = getattr(outcome, "degradation_reasons", []) or []
        if outcome.status == "degraded":
            detail = "；".join(
                _clean_digest_text(item, limit=240)
                for item in reasons[:2]
                if str(item).strip()
            )
            status_note = "，降级{}".format("：" + detail if detail else "")
        elif not bool(getattr(outcome, "coverage_complete", True)):
            status_note = "，覆盖不完整"
        if not bool(getattr(outcome, "fact_capture_complete", False)):
            status_note += "，关键事实捕获不完整"
        entry = "- {}（{}{}）".format(name, role, status_note)
        facts_text = ""
        if fact_lines:
            facts_text = "\n  关键事实：\n" + "\n".join(fact_lines)
        body_limit = max(0, 3000 - len(entry) - len(facts_text) - 2)
        body = _clean_digest_text(outcome.compact_summary, limit=min(2000, body_limit))
        if body:
            entry += "：" + body
        entry += facts_text
        return entry

    def _fan_in_subvi_analysis(
        self,
        tool_registry: Any,
        work: List[Dict[str, object]],
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]],
        outcome: Any,
        *,
        quiet: bool = False,
    ) -> None:
        """成功 VI：清 pending/覆盖门 + 双通道记忆（registry + work/tool_memory）。

        ``quiet=True`` 用于产物缓存命中：只做标记与记忆，不重复发 UI 事件。
        """

        succeeded = outcome.status in {"succeeded", "degraded"}
        recorder = getattr(tool_registry, "record_analysis_status", None)
        if callable(recorder):
            recorder(Path(outcome.job.vi_path), outcome.status)
        payload: Dict[str, Any] = {
            "tool": "subvi_agent_analysis",
            "vi_name": outcome.job.vi_name,
            "canceled": outcome.status == "canceled",
        }
        if succeeded:
            payload.update(
                {
                    "vi_path": outcome.job.vi_path,
                    "ok": True,
                    "degraded": outcome.status == "degraded",
                    "cached": bool(getattr(outcome, "cached", False)),
                    "pseudo_total_chars": int(outcome.total_chars),
                    "coverage_complete": bool(outcome.coverage_complete),
                    "analysis_file": outcome.artifact_path,
                    "compact_summary": outcome.compact_summary,
                    "critical_facts": [
                        dict(item)
                        for item in getattr(outcome, "critical_facts", []) or []
                        if isinstance(item, dict)
                    ][:16],
                    "fact_capture_complete": bool(
                        getattr(outcome, "fact_capture_complete", False)
                    ),
                    "polish_status": str(
                        getattr(outcome, "polish_status", "not_run")
                    ),
                    "degradation_reasons": list(
                        getattr(outcome, "degradation_reasons", []) or []
                    )[:8],
                }
            )
        else:
            # 失败/取消不带 vi_path：done 事件会把它落成 tool_memory.local_path
            # 而被视作已读，切断 nudge 兜底——失败的子 VI 必须保持 pending。
            payload.update(
                {
                    "ok": False,
                    "error": str(outcome.error or "子 VI 独立分析未完成"),
                }
            )
        if not quiet:
            self._notify_tool(on_tool, "done", "subvi_agent_analysis", payload)
        if not succeeded:
            return
        marker = getattr(tool_registry, "mark_subvi_analyzed", None)
        if callable(marker):
            try:
                marker(Path(outcome.job.vi_path), int(outcome.total_chars))
            except Exception:  # noqa: BLE001 - 标记失败不影响摘要注入
                pass
        memory_payload = dict(payload)
        memory_payload.pop("analysis_file", None)
        from lv_trans.agent.runtime import persisted_tool_memory, upsert_persisted_tool_memory

        memory = persisted_tool_memory("subvi_agent_analysis", memory_payload)
        if outcome.artifact_path:
            memory["analysis_file"] = outcome.artifact_path
        self._remember_memory(work, memory)
