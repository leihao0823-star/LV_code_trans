"""Provider-neutral per-VI isolated LLM analysis runner.

Each VI is analyzed in an independent conversation. Large pseudo-code inputs are
read through deterministic character windows, then reduced to grounded notes.
A factual synthesis is followed by a separate organization/polish pass before a
compact summary is exposed to parent VIs. Only stable polished artifacts are
reused from cache.
"""

from __future__ import annotations

import json
import os
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Sequence

from ..agent.context import ContextBudgetExceeded, ContextEngine, encoded_text_chars, evidence_windows
from ..agent.report_pages import FRAME_DATAFLOW_GUIDE, REPORT_PAGE_GUIDE, analysis_logic, saved_graph_pages
from ..agent.subtask_contracts import (
    MAX_CRITICAL_FACTS, FACT_FIELD_CHARS, _INTERNAL_ID_RE, _FACT_EVIDENCE,
    _FACT_PRIORITY, _sanitize_fact_text, _normalize_critical_facts,
    ChildAnalysisSummary, SubVIAnalysisJob, SubVIAnalysisOutcome,
)
from ..graph.dependency import dependency_layers
from ..output_layout import subvi_analysis_path
from ..registry.hashing import sha256_text

from ..common.output import write_output_text

PAGE_CHARS = 9000
PAGE_OVERLAP_CHARS = 400
NOTE_CHARS = 1200
COMPACT_CHARS = 2000
MAX_RAW_FALLBACK_PAGES = 2
SINGLE_SHOT_CHARS = 24000
MAX_CONTINUATIONS = 3
DEFAULT_MAX_VIS = 32
DEFAULT_TIMEOUT_SECONDS = 600.0

ARTIFACT_SCHEMA_VERSION = 4
PROMPT_CONTRACT_VERSION = "logic-flow-v14"

_ENV_TIMEOUT = "LV_TRANS_SUBVI_ANALYSIS_TIMEOUT"
_ENV_MAX_VIS = "LV_TRANS_SUBVI_ANALYSIS_MAX"

_COMPACT_MARKER = "【精简摘要】"
_FACT_MARKER = "【关键事实台账】"
_FACT_SCHEMA_VERSION = 1
_INTERNAL_ID_PATTERN = "ter_/reg_/loopTunnel_/ctl_"

_SUBVI_SYSTEM_PROMPT = (
    "你是 LabVIEW VI 事实分析子 Agent，独立负责单个 VI。只依据提供的伪代码、接口、"
    "大纲和已完成的直接子 VI 精简逻辑作答，禁止臆测未给出的内容。重点识别产生顶层"
    "输出或外部副作用的真实数据流，以及改变路径、状态或结果的分支、循环和状态逻辑。"
    "LabVIEW 是数据流执行模型：没有真实数据依赖时应描述为并行路径，不得按伪代码节点"
    "顺序伪造串行流程。不要解释、命名或枚举中间变量、内部接线以及提取器生成的 "
    + _INTERNAL_ID_PATTERN
    + " 编号。数值仅在直接决定输出、分支、循环或外部读写时保留。子 VI 内部出现的"
    "数组追加、拼接或编码必须依据该子 VI 自身伪代码说明，不得转交用户补充，也不得仅凭"
    "调用名称推测。"
)

_PAGE_NOTE_PROMPT = (
    "以下是该 VI 伪代码的第 {index}/{total} 段（宿主按 {page_chars} 字符窗口顺序切分；"
    "第 2 段起会附带上一段末尾的少量重叠文本，仅用于恢复跨段表达式，不得重复计数）。"
)

_PAGE_NOTE_RULES = (
    "请写不超过 {limit} 字的【分段事实笔记】：记录会影响顶层输出、外部副作用、持久状态、"
    "分支选择或循环结果的事实，以及对子 VI 的调用。关键数值必须同时记录真实来源和作用；"
    "循环需记录 N/自动索引/停止条件的来源、有效迭代次数和索引；分支、Select 和移位寄存器"
    "需记录当前值、选择条件、回写值及最终去向。有名面板或配置字段若只在声明区出现，标记为"
    "声明；只有框图实际读取或消费后才能记为数据流。忽略无独立语义的临时量、内部接线和"
    "提取器编号；不要猜测未给出的代码。"
)

_NOTE_CORRECTION_PROMPT = (
    "上一轮分段事实笔记为空、被截断或超过长度限制。请重新输出不超过 {limit} 字的"
    "【分段事实笔记】，只写本段真实出现且会影响输出、控制、状态或外部作用的内容；保留"
    "关键值的来源与作用、循环边界、逐迭代选择和状态回写。"
)

_GROUNDED_SYNTHESIS_RULES = (
    "先生成一份供下一阶段整理的【事实草稿】，不要追求固定章节或逐行复述：\n"
    "- 可说明本 VI 的顶层输入/输出接口，但不要解释内部端子编号或中间变量；\n"
    "- 按真实数据依赖、并行路径及汇合关系描述主要数据流；\n"
    "- 关键值即使不直接连接顶层输出，只要经传递决定数组容量、通道编号、起始偏移、循环"
    "边界、分支或下一迭代状态，也必须写清精确来源路径、数值及最终作用；\n"
    "- For/While 必须说明次数或有效上限来自显式 N、自动索引数组长度还是停止条件。N=3"
    "表示索引 0、1、2；若原 selector 只在 i=2 被采用，应明确前两次与最后一次的取值；\n"
    "- Case/Select 必须说明 selector 表达式、命中条件和输出。移位寄存器或循环携带状态必须"
    "说明初值、本次使用值、回写规则和最终去向；删除内部编号不能删除这些状态角色；\n"
    "- 子 VI 只按已提供的精简逻辑与关键事实说明其实际角色，缺失分析时仅登记依赖；不得"
    "要求用户补充子 VI 代码或说明其数组追加、拼接、编码方式；\n"
    "- 有名控件、配置字段或默认值若只在声明材料出现，只能记为 declaration；只有框图实际"
    "读取、连线或消费后才可记为 dataflow，不得把声明写成因果驱动；\n"
    "- 不输出覆盖报告、读取过程、字符偏移、产物路径或提取器内部编号。"
)

_SYNTHESIS_PROMPT_HEADER = (
    "宿主已按字符窗口完整读取伪代码，共 {pages} 段，无未读区间。请基于上文的分段事实"
    "笔记和随附材料生成事实草稿。\n"
)

_SINGLE_SHOT_PROMPT_HEADER = (
    "该 VI 的完整伪代码已全文给出（共 {total_chars} 字符，无未读区间）。请基于原文和"
    "随附材料生成事实草稿。\n"
)

_CONTINUATION_PROMPT = "继续，从中断处接着写，不要重复已写内容。"

_SYNTHESIS_PROMPT_TAIL = (
    "事实守卫：并行索引数组的条数不是循环迭代次数；viarray.build_array(a, b, c) 的参数"
    "是数组元素，不存在隐藏的模式或长度参数；vilogic.Select(condition, when_true, "
    "when_false) 在条件为真时返回 when_true，否则返回 when_false；LabVIEW Array Max & Min "
    "的输出顺序是最大值、最大值索引、最小值、最小值索引。只在原文有依据时陈述具体事实。"
    "\n\n事实草稿之后必须另起一行输出 {marker}，紧随一个 JSON 数组。每项只允许 kind、"
    "statement、source、effect、evidence 五个字符串字段；evidence 只能是 dataflow 或 "
    "declaration。台账优先收录关键数值来源与作用、循环边界和有效索引、逐迭代 selector、"
    "当前/下一状态及外部作用；没有额外事实时输出合法空数组 []。台账不得包含提取器内部编号。"
).format(marker=_FACT_MARKER)

_FACT_CORRECTION_PROMPT = (
    "上一轮的关键事实台账缺失或格式无效。不要重写事实草稿，只输出 {marker} 后跟一个合法"
    "JSON 数组。每项必须且只能包含 kind、statement、source、effect、evidence 五个字符串"
    "字段，evidence 只能为 dataflow 或 declaration；允许输出空数组 []。只纠正格式，不新增"
    "证据中没有的事实，也不要输出 Markdown 代码围栏。"
).format(marker=_FACT_MARKER)

_POLISH_PROMPT = (
    "下面是已经完成全量读取后生成的事实草稿。请做一次独立的逻辑整理与润色，不再读取"
    "或推断原始代码。要求：\n"
    "1. 保持草稿中的条件、数值、类型、位宽与高低位来源、输出字段顺序、分支、循环、状态、并行关系和副作用不变，不新增事实；\n"
    "2. 围绕实际功能、主要数据流和关键控制逻辑组织；允许说明顶层输入/输出接口；\n"
    "3. 删除读取过程、覆盖清单、逐节点复述、中间变量、内部接线和 "
    + _INTERNAL_ID_PATTERN
    + " 编号；\n"
    "4. 简单 VI 使用短段落；确有多个独立语义阶段时才使用少量 Markdown 小标题；\n"
    "5. 先输出最终正文，再另起一行以 {marker} 开头输出不超过 {compact_chars} 字的精简"
    "逻辑。精简逻辑必须自洽，并保留父 VI 整合所需的输入、输出、关键条件和副作用。\n\n"
    "【事实草稿】\n{grounded_draft}"
)

ProgressFn = Callable[[str, Dict[str, Any]], None]


def _safe_stem(stem: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_") or "vi"


def _path_key(value: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


def _bounded_reasons(reasons: Sequence[str]) -> List[str]:
    unique: List[str] = []
    for reason in reasons:
        text = str(reason or "").strip()
        if text and text not in unique:
            unique.append(text[:240])
        if len(unique) >= 8:
            break
    return unique


def _split_fact_ledger(
    response: str,
) -> tuple[str, List[Dict[str, str]], bool]:
    """Split factual prose from the required JSON critical-fact ledger."""

    text = str(response or "").strip()
    if _FACT_MARKER not in text:
        return text, [], False
    grounded, _, ledger_text = text.partition(_FACT_MARKER)
    candidate = ledger_text.strip()
    if candidate.startswith("```json"):
        candidate = candidate[7:].lstrip()
    elif candidate.startswith("```"):
        candidate = candidate[3:].lstrip()
    if candidate.endswith("```"):
        candidate = candidate[:-3].rstrip()
    try:
        decoder = json.JSONDecoder()
        decoded, end = decoder.raw_decode(candidate)
    except (TypeError, ValueError):
        return grounded.strip(), [], False
    if candidate[end:].strip():
        return grounded.strip(), [], False
    facts, valid = _normalize_critical_facts(decoded)
    return grounded.strip(), facts, valid


def _render_critical_facts(facts: Sequence[Dict[str, str]]) -> str:
    """Send every stored ledger entry into the budgeted evidence pipeline."""

    lines: List[str] = []
    for fact in facts:
        evidence = "框图数据流" if fact.get("evidence") == "dataflow" else "配置声明"
        line = "- [{evidence}] {statement}；来源：{source}；作用：{effect}".format(
            evidence=evidence,
            statement=fact.get("statement", ""),
            source=fact.get("source", "") or "未单独命名",
            effect=fact.get("effect", "") or "见事实描述",
        )
        lines.append(line)
    return "\n".join(lines)


class _Interrupted(Exception):
    """Controlled cancellation, timeout, or factual-synthesis failure."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class _PolishFailure(Exception):
    """Recoverable polish-stage failure."""


class SubVIAnalysisRunner:
    """Run isolated VI analyses leaf-first and fan compact logic into parents."""

    def __init__(
        self,
        client: Any,
        output_root: str | Path,
        *,
        on_progress: ProgressFn | None = None,
        timeout_seconds: float | None = None,
        max_vis: int | None = None,
        client_factory: Callable[[], Any] | None = None,
        max_workers: int = 3,
        provenance: Dict[str, Any] | None = None,
    ):
        self.client = client
        self.client_factory = client_factory
        self.max_workers = max(1, min(32, int(max_workers))) if client_factory else 1
        self.provenance = dict(provenance or {})
        self._thread_client = threading.local()
        self._clients_lock = threading.Lock()
        self._active_clients: Dict[int, Any] = {}
        self.output_root = Path(output_root).resolve()
        self._on_progress = on_progress
        self.timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else _env_float(_ENV_TIMEOUT, DEFAULT_TIMEOUT_SECONDS)
        )
        self.max_vis = (
            int(max_vis)
            if max_vis is not None
            else max(1, _env_int(_ENV_MAX_VIS, DEFAULT_MAX_VIS))
        )

    def analyze_many(
        self,
        jobs: Sequence[SubVIAnalysisJob],
        stop_event: Any = None,
    ) -> List[SubVIAnalysisOutcome]:
        """Schedule exact dependency layers; a failed sibling never drops the batch."""

        by_path = {_path_key(job.vi_path): job for job in jobs}
        edges = {str(Path(job.vi_path)).lower(): [str(Path(child)) for child in job.child_paths]
                 for job in by_path.values()}
        layers = dependency_layers([Path(job.vi_path) for job in by_path.values()], edges)
        fan_in: Dict[str, int] = {}
        for job in by_path.values():
            for key in {_path_key(child) for child in job.child_paths}:
                fan_in[key] = fan_in.get(key, 0) + 1
        priority = sorted(by_path.values(), key=lambda job: (
            0 if job.depth == 0 else 1 if job.depth == 1 else 2,
            -fan_in.get(_path_key(job.vi_path), 0), int(job.depth), job.vi_path.lower(),
        ))
        selected = {_path_key(job.vi_path) for job in priority[:max(0, self.max_vis)]}
        outcomes: Dict[str, SubVIAnalysisOutcome] = {}
        results: List[SubVIAnalysisOutcome] = []
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            for layer in layers:
                layer_keys = {_path_key(path) for path in layer}
                futures = {}
                for path in sorted(layer, key=lambda path: (-fan_in.get(_path_key(path), 0), _path_key(path))):
                    key = _path_key(path)
                    job = by_path[key]
                    if job.child_paths:
                        job.child_summaries = self._collect_child_summaries(job, outcomes)
                    if self._stopped(stop_event):
                        outcome = SubVIAnalysisOutcome(job=job, status="canceled", error="用户停止")
                    else:
                        try:
                            outcome = self.load_cached(job)
                        except Exception:
                            outcome = None
                        if outcome is None and key not in selected:
                            outcome = SubVIAnalysisOutcome(
                                job=job, status="skipped",
                                error="超出 VI 独立分析数量上限（{}）".format(self.max_vis),
                            )
                    if outcome is not None:
                        outcomes[key] = outcome
                        self._emit_done(outcome)
                        continue
                    cyclic = any(_path_key(child) in layer_keys for child in job.child_paths)
                    futures[pool.submit(self._run_job, job, stop_event, cyclic)] = key
                while futures:
                    if self._stopped(stop_event):
                        self.cancel()
                    done, _ = wait(futures, timeout=0.1, return_when=FIRST_COMPLETED)
                    for future in done:
                        key = futures.pop(future)
                        try:
                            outcomes[key] = future.result()
                        except Exception as exc:
                            outcomes[key] = SubVIAnalysisOutcome(
                                job=by_path[key], status="failed", error="{}: {}".format(type(exc).__name__, exc),
                            )
                results.extend(outcomes[_path_key(path)] for path in layer)
        return results

    def cancel(self) -> None:
        """Close every active isolated model connection, without sharing response state."""
        with self._clients_lock:
            clients = list(self._active_clients.values())
        for client in clients:
            try:
                client.cancel()
            except Exception:
                pass

    def _run_job(self, job: SubVIAnalysisJob, stop_event: Any, cyclic: bool) -> SubVIAnalysisOutcome:
        client = None
        timer = None
        try:
            if self._stopped(stop_event):
                return SubVIAnalysisOutcome(job=job, status="canceled", error="用户停止")
            client = self.client_factory() if self.client_factory else self.client
            self._thread_client.value = client
            with self._clients_lock:
                self._active_clients[id(client)] = client
            cancel = getattr(client, 'cancel', None)
            if callable(cancel):
                timer = threading.Timer(max(0.0, self.timeout_seconds), cancel)
                timer.daemon = True
                timer.start()
            outcome = self.analyze_one(job, stop_event=stop_event, use_cache=False)
            if cyclic and outcome.status in {"succeeded", "degraded"}:
                outcome.status = "degraded"
                outcome.degradation_reasons.append("循环依赖内的子 VI 摘要不可等待，未证明循环行为完整")
                outcome.artifact_path = self._persist(outcome)
            return outcome
        except Exception as exc:
            return SubVIAnalysisOutcome(
                job=job, status="canceled" if self._stopped(stop_event) else "failed",
                error="{}: {}".format(type(exc).__name__, exc),
            )
        finally:
            if timer is not None:
                timer.cancel()
            if client is not None:
                with self._clients_lock:
                    self._active_clients.pop(id(client), None)
                if self.client_factory:
                    try:
                        client.cancel()
                    except Exception:
                        pass
            self._thread_client.value = None

    def analyze_one(
        self,
        job: SubVIAnalysisJob,
        stop_event: Any = None,
        *,
        use_cache: bool = True,
    ) -> SubVIAnalysisOutcome:
        """Create a grounded draft, then polish it into parent-safe logic."""

        started = time.monotonic()
        deadline = started + max(0.0, self.timeout_seconds)
        pseudo = str(job.pseudo_code or "")
        total = len(pseudo)
        if not pseudo.strip():
            return SubVIAnalysisOutcome(
                job=job,
                status="failed",
                error="伪代码为空，无法独立分析",
                elapsed_seconds=round(time.monotonic() - started, 3),
            )

        if use_cache:
            cached = self.load_cached(job)
            if cached is not None:
                self._emit_done(cached)
                return cached

        kind, evidence = analysis_logic(job.vi_path, pseudo, degraded=job.parse_degraded)
        if not evidence:
            return SubVIAnalysisOutcome(job=job, status="failed", error=kind, total_chars=total)
        model_job = job if evidence == pseudo else replace(job, pseudo_code="# " + kind + "\n" + evidence)
        # Every isolated VI owns one absolute model-attempt budget across all
        # phases, correction/length continuations and routing retries.
        self._thread_client.model_attempts = 0
        try:
            (
                grounded,
                critical_facts,
                fact_capture_complete,
                notes,
                pages,
                reasons,
            ) = self._analyze(model_job, stop_event, deadline, FRAME_DATAFLOW_GUIDE if evidence != pseudo else "")
        except (ContextBudgetExceeded, _Interrupted) as interrupted:
            return SubVIAnalysisOutcome(
                job=job,
                status=getattr(interrupted, "status", "failed"),
                error=str(interrupted),
                total_chars=total,
                pages=_page_count(total),
                elapsed_seconds=round(time.monotonic() - started, 3),
            )

        grounded = grounded.strip()
        if not grounded:
            return SubVIAnalysisOutcome(
                job=job,
                status="failed",
                error="事实综合轮未产出有效草稿",
                total_chars=total,
                pages=len(notes) or 1,
                page_notes=notes,
                elapsed_seconds=round(time.monotonic() - started, 3),
            )

        polish_status = "succeeded"
        try:
            final_summary, compact, compact_truncated = self._polish_round(
                job,
                grounded,
                stop_event,
                deadline,
            )
            if compact_truncated:
                reasons.append(
                    "精简摘要超过 {} 字，已截断；关键事实台账仍完整保留".format(
                        COMPACT_CHARS
                    )
                )
        except _Interrupted as interrupted:
            if interrupted.status == "canceled":
                return SubVIAnalysisOutcome(
                    job=job,
                    status="canceled",
                    error=interrupted.message,
                    grounded_draft=grounded,
                    total_chars=total,
                    pages=len(notes) or 1,
                    page_notes=notes,
                    elapsed_seconds=round(time.monotonic() - started, 3),
                )
            polish_status = "fallback"
            reasons.append("逻辑整理失败：{}".format(interrupted.message))
            final_summary = grounded
            compact = _compact_fallback(grounded)
        except _PolishFailure as exc:
            polish_status = "fallback"
            reasons.append("逻辑整理失败：{}".format(exc))
            final_summary = grounded
            compact = _compact_fallback(grounded)

        if not fact_capture_complete:
            reasons.append("关键事实台账未完整捕获，结果不作为稳定缓存复用")
        reasons = _bounded_reasons(reasons)
        status = "degraded" if reasons else "succeeded"
        outcome = SubVIAnalysisOutcome(
            job=job,
            status=status,
            summary=final_summary,
            compact_summary=compact,
            grounded_draft=grounded,
            critical_facts=critical_facts,
            fact_capture_complete=fact_capture_complete,
            polish_status=polish_status,
            degradation_reasons=reasons,
            coverage_complete=True,
            total_chars=len(model_job.pseudo_code),
            covered_chars=len(model_job.pseudo_code),
            evidence_kind=kind,
            pages=len(notes) or 1,
            page_notes=notes,
            elapsed_seconds=round(time.monotonic() - started, 3),
        )
        outcome.artifact_path = self._persist(outcome)
        self._emit_done(outcome)
        return outcome

    def load_cached(self, job: SubVIAnalysisJob) -> SubVIAnalysisOutcome | None:
        """Load a stable artifact only when all current analysis inputs match."""

        path = Path(job.vi_path)
        try:
            inspection_key = _inspection_key(path)
        except OSError:
            return None
        artifact = subvi_analysis_path(
            self.output_root,
            _safe_stem(path.stem),
            sha256_text(_path_key(path) + "\n" + job.pseudo_code)[:12],
        )
        try:
            data = json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("schema_version") != ARTIFACT_SCHEMA_VERSION:
            return None
        if data.get("prompt_contract_version") != PROMPT_CONTRACT_VERSION:
            return None
        if data.get("model_provenance") != self.provenance:
            return None
        if tuple(data.get("inspection_key") or ()) != inspection_key:
            return None
        if data.get("analysis_input_hash") != _analysis_input_hash(job):
            return None
        if data.get("polish_status") != "succeeded":
            return None
        if not data.get("fact_capture_complete"):
            return None
        if data.get("fact_schema_version") != _FACT_SCHEMA_VERSION:
            return None
        if data.get("status") not in {"succeeded", "degraded"}:
            return None

        critical_facts, facts_valid = _normalize_critical_facts(
            data.get("critical_facts")
        )
        if not facts_valid:
            return None
        coverage = dict(data.get("coverage") or {})
        compact = str(data.get("compact_summary") or "").strip()
        summary = str(data.get("summary") or "").strip()
        if not summary or not compact:
            return None
        return SubVIAnalysisOutcome(
            job=job,
            status=str(data["status"]),
            summary=summary,
            compact_summary=compact,
            grounded_draft=str(data.get("grounded_draft") or ""),
            critical_facts=critical_facts,
            fact_capture_complete=True,
            polish_status="succeeded",
            degradation_reasons=_bounded_reasons(data.get("degradation_reasons") or []),
            coverage_complete=bool(coverage.get("coverage_complete")),
            total_chars=int(coverage.get("total_chars") or 0),
            covered_chars=int(coverage.get("covered_chars") or 0),
            pages=int(data.get("pages") or 0),
            page_notes=[str(item) for item in data.get("page_notes") or []],
            evidence_kind=str(coverage.get("evidence_kind") or "解析原文"),
            cached=True,
            artifact_path=str(artifact),
        )

    def _analyze(
        self,
        job: SubVIAnalysisJob,
        stop_event: Any,
        deadline: float,
        frame_guide: str,
    ) -> tuple[
        str,
        List[Dict[str, str]],
        bool,
        List[str],
        int,
        List[str],
    ]:
        """Return grounded prose, critical facts, notes, and capture state."""

        pseudo = job.pseudo_code
        total = len(pseudo)
        short_header = _SINGLE_SHOT_PROMPT_HEADER.format(total_chars=total)
        synthesis_rules = _GROUNDED_SYNTHESIS_RULES + frame_guide
        page_rules = _PAGE_NOTE_RULES + frame_guide
        short_rules = short_header + synthesis_rules + "\n\n```python\n\n```\n\n" + _SYNTHESIS_PROMPT_TAIL
        short_room = self._evidence_room("synthesis", short_rules)
        has_context = bool(job.child_summaries or job.outline or job.subvi_info)
        single_shot = total <= SINGLE_SHOT_CHARS and encoded_text_chars(pseudo) <= (
            short_room // 2 if has_context else short_room
        )
        messages: List[Dict[str, object]] = [
            {"role": "system", "content": _SUBVI_SYSTEM_PROMPT}
        ]
        notes: List[str] = []
        reasons: List[str] = []
        raw_fallback_pages: List[tuple[int, str]] = []
        fact_capture_complete = True

        structured = False
        if not single_shot:
            # Budget the widest possible page label, overlap and note correction.
            envelope = (_PAGE_NOTE_PROMPT + page_rules).format(index=total, total=total, page_chars=PAGE_CHARS,
                                                limit=NOTE_CHARS) + "\n\n```python\n\n```"
            envelope += "\n# 上一段末尾重叠（仅作上下文）\n\n# 本段新内容\n"
            room = self._evidence_room("analysis", envelope + "\n" + _NOTE_CORRECTION_PROMPT.format(limit=NOTE_CHARS))
            overlap_chars = min(PAGE_OVERLAP_CHARS, room // 24)
            pages = saved_graph_pages(pseudo, room - encoded_text_chars(REPORT_PAGE_GUIDE))
            structured = pages is not None
            if not structured:
                pages = list(evidence_windows(pseudo, room - 6 * overlap_chars, PAGE_CHARS))
            for index, page in enumerate(pages, start=1):
                self._check(stop_event, deadline)
                self._emit(
                    "page",
                    {
                        "vi_path": job.vi_path,
                        "vi_name": job.vi_name,
                        "current": index,
                        "total": len(pages),
                        "stage": "note",
                    },
                )
                overlap = ""
                if index > 1 and overlap_chars and not structured:
                    overlap = pages[index - 2][-overlap_chars:]
                page_body = page
                if overlap:
                    page_body = (
                        "# 上一段末尾重叠（仅作上下文）\n"
                        + overlap
                        + "\n# 本段新内容\n"
                        + page
                    )
                page_header = ("第 {index}/{total} 个结构页。\n" + REPORT_PAGE_GUIDE
                               if structured else _PAGE_NOTE_PROMPT)
                page_message: Dict[str, object] = {
                    "role": "user",
                    "content": (page_header + page_rules).format(
                        index=index,
                        total=len(pages),
                        page_chars=PAGE_CHARS,
                        limit=NOTE_CHARS,
                    )
                    + "\n\n```python\n"
                    + page_body
                    + "\n```",
                }
                note = self._note_round([messages[0], page_message], stop_event, deadline)
                if note is None:
                    reasons.append(
                        "存在无效分段事实笔记；已尝试把该段原文交给事实综合"
                    )
                    note = ""
                    if len(raw_fallback_pages) < MAX_RAW_FALLBACK_PAGES:
                        raw_fallback_pages.append((index, page))
                    else:
                        fact_capture_complete = False
                        reasons.append(
                            "无效分段超过原文回退上限，部分关键事实可能缺失"
                        )
                notes.append(note)
        else:
            pages = [pseudo]

        self._check(stop_event, deadline)
        synthesis = self._synthesis_round(
            job,
            messages,
            len(pages),
            single_shot,
            structured,
            notes,
            raw_fallback_pages,
            stop_event,
            deadline,
            synthesis_rules,
        )
        grounded, critical_facts, ledger_valid = _split_fact_ledger(synthesis)
        if not ledger_valid:
            messages.append({"role": "assistant", "content": synthesis})
            messages.append({"role": "user", "content": _FACT_CORRECTION_PROMPT})
            correction = self._ask_with_retry(messages, stop_event, deadline)
            corrected_text = str(correction.get("content") or "")
            _ignored, corrected_facts, corrected_valid = _split_fact_ledger(
                corrected_text
            )
            if corrected_valid:
                critical_facts = corrected_facts
            else:
                fact_capture_complete = False
                reasons.append("关键事实台账缺失或格式无效，纠正后仍无法解析")
        return (
            grounded,
            critical_facts,
            fact_capture_complete,
            notes,
            len(pages),
            reasons,
        )

    def _note_round(
        self,
        messages: List[Dict[str, object]],
        stop_event: Any,
        deadline: float,
    ) -> str | None:
        """Create one bounded page note, correcting one invalid response."""

        self._set_client_phase('analysis')
        assistant = self._ask_with_retry(messages, stop_event, deadline)
        content = str(assistant.get("content") or "")
        if self._valid_note(assistant, content):
            return content.strip()
        retry = dict(messages[-1])
        retry["content"] = str(retry["content"]) + "\n" + _NOTE_CORRECTION_PROMPT.format(limit=NOTE_CHARS)
        corrected = self._ask_with_retry([messages[0], retry], stop_event, deadline)
        corrected_content = str(corrected.get("content") or "")
        if self._valid_note(corrected, corrected_content):
            return corrected_content.strip()
        return None

    @staticmethod
    def _valid_note(assistant: Dict[str, Any], content: str) -> bool:
        truncated = bool(assistant.get("truncated")) or str(
            assistant.get("finish_reason") or ""
        ) in {"length", "model_context_window_exceeded"}
        return bool(content.strip()) and not truncated and len(content) <= NOTE_CHARS * 2

    def _synthesis_round(
        self,
        job: SubVIAnalysisJob,
        messages: List[Dict[str, object]],
        pages: int,
        single_shot: bool,
        structured: bool,
        notes: Sequence[str],
        raw_fallback_pages: Sequence[tuple[int, str]],
        stop_event: Any,
        deadline: float,
        synthesis_rules: str,
    ) -> str:
        records = list(self._job_evidence(job))
        if single_shot:
            header = _SINGLE_SHOT_PROMPT_HEADER.format(total_chars=len(job.pseudo_code))
            source = "\n\n```python\n" + job.pseudo_code + "\n```"
        else:
            header = ("保存图全部结构已分成 {} 页。综合各页笔记，关联定义编号与主 VI 的调用。\n".format(pages)
                      if structured else _SYNTHESIS_PROMPT_HEADER.format(pages=pages))
            source = ""
            records.extend(("〔第 {}/{} 段已读取并记笔记〕".format(i, pages), note)
                           for i, note in enumerate(notes, 1) if note)
            records.extend(("【第 {} 段回退原文】".format(i), page) for i, page in raw_fallback_pages)
        prefix = header + synthesis_rules
        suffix = source + "\n\n" + _SYNTHESIS_PROMPT_TAIL
        room = self._evidence_room("synthesis", prefix + suffix)
        evidence = self._reduce_evidence(records, room, job, stop_event, deadline)
        body = prefix + evidence + suffix
        messages.append({"role": "user", "content": body})
        self._set_client_phase('synthesis')
        return self._ask_with_continuation(messages, stop_event, deadline)

    def _polish_round(
        self,
        job: SubVIAnalysisJob,
        grounded_draft: str,
        stop_event: Any,
        deadline: float,
    ) -> tuple[str, str, bool]:
        """Run one bounded organization pass without original pseudo-code context."""

        self._check(stop_event, deadline)
        messages: List[Dict[str, object]] = [
            {"role": "system", "content": _SUBVI_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": _POLISH_PROMPT.format(
                    marker=_COMPACT_MARKER,
                    compact_chars=COMPACT_CHARS,
                    grounded_draft=grounded_draft,
                ),
            },
        ]
        self._set_client_phase('refinement')
        assistant = self._ask_with_retry(messages, stop_event, deadline)
        content = str(assistant.get("content") or "")
        truncated = bool(assistant.get("truncated")) or str(
            assistant.get("finish_reason") or ""
        ) in {"length", "model_context_window_exceeded"}
        if truncated:
            raise _PolishFailure("回复被截断")
        final_summary, compact, compact_truncated = _split_compact(
            content,
            require_marker=True,
        )
        if not final_summary or not compact:
            raise _PolishFailure("缺少有效正文或精简摘要")
        return final_summary, compact, compact_truncated

    def _evidence_room(self, phase: str, instruction: str) -> int:
        self._set_client_phase(phase)
        client = getattr(self._thread_client, "value", None) or self.client
        messages = [{"role": "system", "content": _SUBVI_SYSTEM_PROMPT},
                    {"role": "user", "content": instruction}]
        profile_cap = getattr(getattr(client, "profile", None), "max_input_chars", None)
        if getattr(client, "compiled_prompt", None) is None:
            return max(0, (profile_cap or 48000) - 6000 - encoded_text_chars(instruction)
                       - encoded_text_chars(_SUBVI_SYSTEM_PROMPT) - 128)
        try:
            return ContextEngine().prepare(messages, [], client.compiled_prompt, client.run_configuration,
                                           model_input_cap_chars=profile_cap).available_for_tool_results
        except ContextBudgetExceeded as exc:
            raise _Interrupted("failed", "当前输入预算无法容纳 VI 分析规则及输出预留") from exc

    @staticmethod
    def _job_evidence(job: SubVIAnalysisJob):
        for child in job.child_summaries:
            label = "直接子 VI 精简逻辑与关键事实：{}（{}）".format(child.vi_name, child.vi_path)
            if child.status in {"succeeded", "degraded"} and child.compact_summary.strip():
                detail = child.compact_summary.strip()
                facts = _render_critical_facts(child.critical_facts)
                if facts:
                    detail += "\n关键事实：\n" + facts
                if not child.fact_capture_complete:
                    detail += "\n关键事实捕获不完整，不得补全或推断缺失内容。"
                if child.status == "degraded":
                    detail += "\n该子 VI 的分析已降级。"
            else:
                detail = "未完成独立分析，仅确认调用依赖"
            yield label, detail
        if job.outline:
            yield "伪代码语义大纲：", "\n".join(job.outline)
        if job.subvi_info:
            yield "顶层端子/接口材料：", job.subvi_info

    def _reduce_evidence(self, records, room, job, stop_event, deadline):
        """Fold labelled evidence in isolated rounds until the final prompt fits."""
        instruction = ("请把以下材料压缩成可供父 VI 使用的分段事实笔记，限 {} 字。"
                       "保留 VI 名或页号、精确数值的来源和作用、分支条件、调用关系、"
                       "位宽、高低位来源、输出字段顺序、副作用与未核实项。区分声明与框图实证。\n").format(NOTE_CHARS)
        while records:
            text = "".join("\n\n" + label + "\n" + detail for label, detail in records)
            size = encoded_text_chars(text)
            if size <= room:
                return text
            capacity = self._evidence_room("analysis", instruction + "\n" + _NOTE_CORRECTION_PROMPT.format(limit=NOTE_CHARS))
            groups = []
            group = []
            used = 0
            for label, detail in records:
                prefix = "\n\n" + label + "\n"
                prefix_size = encoded_text_chars(prefix)
                if capacity <= prefix_size:
                    raise _Interrupted("failed", "模型输入预算无法容纳分片来源标识")
                for part in evidence_windows(detail, capacity - prefix_size, capacity):
                    part_size = prefix_size + encoded_text_chars(part)
                    if group and used + part_size > capacity:
                        groups.append("".join(group))
                        group, used = [], 0
                    group.append(prefix + part)
                    used += part_size
            if group:
                groups.append("".join(group))
            records = []
            for i, group_text in enumerate(groups, 1):
                self._check(stop_event, deadline)
                self._emit("page", {"vi_path": job.vi_path, "vi_name": job.vi_name,
                                    "current": i, "total": len(groups), "stage": "compress"})
                messages = [{"role": "system", "content": _SUBVI_SYSTEM_PROMPT},
                            {"role": "user", "content": instruction + group_text}]
                note = self._note_round(messages, stop_event, deadline)
                if note is None:
                    raise _Interrupted("failed", "VI 材料分片未形成有效事实笔记（{}/{}）".format(i, len(groups)))
                records.append(("分组事实笔记 {}/{}".format(i, len(groups)), note))
            if sum(encoded_text_chars("\n\n" + label + "\n" + note) for label, note in records) >= size:
                raise _Interrupted("failed", "VI 材料压缩未缩短，无法在预算内完成综合")
        return ""

    def _ask_with_continuation(
        self,
        messages: List[Dict[str, object]],
        stop_event: Any,
        deadline: float,
    ) -> str:
        """Allow bounded continuation only for the factual synthesis."""

        parts: List[str] = []
        for attempt in range(MAX_CONTINUATIONS + 1):
            self._check(stop_event, deadline)
            assistant = self._ask_with_retry(messages, stop_event, deadline)
            piece = str(assistant.get("content") or "")
            parts.append(piece)
            truncated = bool(assistant.get("truncated")) or str(
                assistant.get("finish_reason") or ""
            ) in {"length", "model_context_window_exceeded"}
            if not truncated:
                return "".join(parts)
            if not piece.strip():
                break
            if attempt < MAX_CONTINUATIONS:
                messages.append({"role": "assistant", "content": piece[-1000:]})
                messages.append({"role": "user", "content": _CONTINUATION_PROMPT})
        raise _Interrupted("failed", "事实综合回复持续截断")

    def _ask_with_retry(
        self,
        messages: List[Dict[str, object]],
        stop_event: Any,
        deadline: float,
    ) -> Dict[str, Any]:
        """Retry one provider-neutral model call after a routing failure."""

        last_error = ""
        for _attempt in range(2):
            self._check(stop_event, deadline)
            try:
                return self._ask_once(messages, stop_event)
            except _Interrupted:
                raise
            except Exception as exc:  # noqa: BLE001 - provider adapters vary
                last_error = "{}: {}".format(type(exc).__name__, exc)
                if self._stopped(stop_event):
                    raise _Interrupted("canceled", "用户停止") from exc
        raise _Interrupted("failed", "模型调用失败：{}".format(last_error))

    def _set_client_phase(self, phase):
        client = getattr(self._thread_client, 'value', None) or self.client
        setter = getattr(client, 'set_phase', None)
        if callable(setter):
            setter(phase)

    def _ask_once(
        self,
        messages: List[Dict[str, object]],
        stop_event: Any,
    ) -> Dict[str, Any]:
        client = getattr(self._thread_client, "value", None) or self.client
        configuration = getattr(client, 'run_configuration', None)
        if configuration is not None:
            limit = int(configuration.agent_fields['max_agent_rounds'])
            attempts = getattr(self._thread_client, 'model_attempts', 0)
            if attempts >= limit:
                raise _Interrupted('failed', '独立 VI 模型轮次预算耗尽（{}）'.format(limit))
            self._thread_client.model_attempts = attempts + 1
        turn = client._stream_turn(  # noqa: SLF001 - reuse provider-neutral router
            messages,
            stop_event,
            tools=None,
            mark_length=False,
            emit_content=False,
        )
        while True:
            try:
                next(turn)
            except StopIteration as completed:
                return completed.value  # type: ignore[return-value]

    @staticmethod
    def _collect_child_summaries(
        job: SubVIAnalysisJob,
        outcomes: Dict[str, SubVIAnalysisOutcome],
    ) -> List[ChildAnalysisSummary]:
        preseeded = {
            _path_key(item.vi_path): item
            for item in job.child_summaries
            if item.vi_path
        }
        summaries: List[ChildAnalysisSummary] = []
        seen = set()
        for raw_path in job.child_paths:
            key = _path_key(raw_path)
            if key in seen:
                continue
            seen.add(key)
            outcome = outcomes.get(key)
            if outcome is not None:
                summaries.append(
                    ChildAnalysisSummary(
                        vi_path=raw_path,
                        vi_name=outcome.job.vi_name or Path(raw_path).stem,
                        status=outcome.status,
                        compact_summary=(
                            outcome.compact_summary
                            if outcome.status in {"succeeded", "degraded"}
                            else ""
                        ),
                        critical_facts=(
                            list(outcome.critical_facts)
                            if outcome.status in {"succeeded", "degraded"}
                            else []
                        ),
                        fact_capture_complete=(
                            outcome.fact_capture_complete
                            if outcome.status in {"succeeded", "degraded"}
                            else False
                        ),
                    )
                )
                continue
            existing = preseeded.get(_path_key(raw_path))
            if existing is not None:
                summaries.append(existing)
            else:
                summaries.append(ChildAnalysisSummary(vi_path=raw_path))
        return summaries

    def _persist(self, outcome: SubVIAnalysisOutcome) -> str:
        """Persist successful or degraded outcomes; unstable polish fallbacks are not reusable."""

        if outcome.status not in {"succeeded", "degraded"}:
            return ""
        try:
            inspection_key = _inspection_key(Path(outcome.job.vi_path))
        except OSError:
            return ""
        artifact = subvi_analysis_path(
            self.output_root,
            _safe_stem(Path(outcome.job.vi_path).stem),
            sha256_text(_path_key(outcome.job.vi_path) + "\n" + outcome.job.pseudo_code)[:12],
        )
        payload = {
            "tool": "subvi_agent_analysis",
            "schema_version": ARTIFACT_SCHEMA_VERSION,
            "prompt_contract_version": PROMPT_CONTRACT_VERSION,
            "model_provenance": self.provenance,
            "analysis_input_hash": _analysis_input_hash(outcome.job),
            "vi_path": outcome.job.vi_path,
            "vi_name": outcome.job.vi_name,
            "depth": outcome.job.depth,
            "subvi_info": outcome.job.subvi_info,
            "outline": list(outcome.job.outline),
            "child_paths": list(outcome.job.child_paths),
            "child_summaries": [
                {
                    "vi_path": item.vi_path,
                    "vi_name": item.vi_name,
                    "status": item.status,
                    "compact_summary": item.compact_summary,
                    "critical_facts": list(item.critical_facts),
                    "fact_capture_complete": item.fact_capture_complete,
                }
                for item in outcome.job.child_summaries
            ],
            "status": outcome.status,
            "polish_status": outcome.polish_status,
            "degradation_reasons": outcome.degradation_reasons,
            "inspection_key": list(inspection_key),
            "pseudo_hash": sha256_text(outcome.job.pseudo_code)[:12],
            "pages": outcome.pages,
            "page_notes": outcome.page_notes,
            "coverage": {
                "total_chars": outcome.total_chars,
                "covered_chars": outcome.covered_chars,
                "evidence_kind": outcome.evidence_kind,
                "original_chars": len(outcome.job.pseudo_code),
                "coverage_complete": outcome.coverage_complete,
            },
            "grounded_draft": outcome.grounded_draft,
            "summary": outcome.summary,
            "compact_summary": outcome.compact_summary,
            "fact_schema_version": _FACT_SCHEMA_VERSION,
            "critical_facts": list(outcome.critical_facts),
            "fact_capture_complete": outcome.fact_capture_complete,
            "elapsed_seconds": outcome.elapsed_seconds,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            artifact.parent.mkdir(parents=True, exist_ok=True)
            write_output_text(artifact,
                json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
        except OSError:
            return ""
        return str(artifact)

    def _emit_done(self, outcome: SubVIAnalysisOutcome) -> None:
        self._emit(
            "done",
            {
                "vi_path": outcome.job.vi_path,
                "vi_name": outcome.job.vi_name,
                "status": outcome.status,
                "polish_status": outcome.polish_status,
                "cached": outcome.cached,
                "pages": outcome.pages,
                "artifact_file": outcome.artifact_path,
            },
        )

    def _emit(self, stage: str, payload: Dict[str, Any]) -> None:
        if self._on_progress is not None:
            try:
                self._on_progress(stage, dict(payload))
            except Exception:  # noqa: BLE001 - progress reporting must not fail analysis
                pass

    @staticmethod
    def _stopped(stop_event: Any) -> bool:
        return bool(
            stop_event is not None
            and getattr(stop_event, "is_set", lambda: False)()
        )

    def _check(self, stop_event: Any, deadline: float) -> None:
        if self._stopped(stop_event):
            raise _Interrupted("canceled", "用户停止")
        if time.monotonic() >= deadline:
            raise _Interrupted(
                "failed",
                "单 VI 分析超时（{}s）".format(int(self.timeout_seconds)),
            )


def _split_compact(
    summary: str,
    *,
    require_marker: bool = False,
) -> tuple[str, str, bool]:
    """Separate prose from the parent summary and expose any truncation."""

    if _COMPACT_MARKER in summary:
        full, _, compact = summary.partition(_COMPACT_MARKER)
        compact_text = compact.strip()
        truncated = len(compact_text) > COMPACT_CHARS
        return full.strip(), compact_text[:COMPACT_CHARS], truncated
    if require_marker:
        return "", "", False
    compact = _compact_fallback(summary)
    return summary.strip(), compact, len(summary.strip()) > COMPACT_CHARS


def _compact_fallback(summary: str) -> str:
    trimmed = summary.strip()[:COMPACT_CHARS].rstrip()
    return trimmed + ("…" if len(summary.strip()) > len(trimmed) else "")


def _analysis_input_hash(job: SubVIAnalysisJob) -> str:
    payload = {
        "parse_degraded": job.parse_degraded,
        "role": "root" if int(job.depth) == 0 else "subvi",
        "depth": int(job.depth),
        "vi_name": job.vi_name,
        "subvi_info": job.subvi_info,
        "outline": list(job.outline),
        "child_paths": [_path_key(path) for path in job.child_paths],
        "child_summaries": [
            {
                "vi_path": _path_key(item.vi_path),
                "vi_name": item.vi_name,
                "status": item.status,
                "compact_summary": item.compact_summary,
                "critical_facts": list(item.critical_facts),
                "fact_capture_complete": item.fact_capture_complete,
            }
            for item in job.child_summaries
        ],
    }
    return sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _page_count(total_chars: int) -> int:
    return (total_chars + PAGE_CHARS - 1) // PAGE_CHARS


def _inspection_key(vi_path: Path) -> tuple:
    stat = vi_path.stat()
    return (_path_key(vi_path), stat.st_mtime_ns, stat.st_size)

# Keep the historical public class identity used by pickle and existing clients.
SubVIAnalysisRunner.__module__ = "lv_trans.desktop_subvi_analysis"
