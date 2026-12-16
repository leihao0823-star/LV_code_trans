/** Current root-owned observations; unavailable data never falls back to stale success. */
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { deliveryAction } from "./deliveryActions";
import { StageRetryPanel } from "./StageRetryPanel";
import { Button } from "../../components/Button";
import { useRunsStore } from "../../stores/runs";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import type { JSX } from "react";

const statusText = { pending: "尚未交付", published: "已观察到发布记录", blocked: "交付受阻", export_failed: "导出失败" };
const stageText = { extract: "提取", semantic: "语义", codegen: "生成", optimize: "优化", review: "审查", golden: "Golden" };
const producerText = { success: "返回成功", failed: "失败", degraded: "降级", cancelled: "已取消", not_implemented: "未实现", unknown: "无结果记录" };
const checkText = { syntax: "静态检查", compile: "编译", execute: "执行", equivalence: "行为比较" };
const checkState = { passed: "生产器记录通过", failed: "失败", not_run: "未执行", not_implemented: "未实现" };

export function RunDiagnosticsPanel({ conversationId, requestId }: { conversationId: string; requestId: string }): JSX.Element {
  const queryClient = useQueryClient();
  const terminal = useRunsStore((state) => state.tails[requestId]?.projection.terminal);
  const query = useQuery({
    queryKey: ["run-diagnostics", conversationId, requestId],
    queryFn: ({ signal }) => api.getRunDiagnostics(conversationId, requestId, signal),
    refetchInterval: terminal === false ? 5000 : false,
    refetchOnWindowFocus: false,
    staleTime: 0,
    retry: false,
  });
  useEffect(() => {
    if (terminal) void queryClient.invalidateQueries({ queryKey: ["run-diagnostics", conversationId, requestId] });
  }, [terminal, conversationId, requestId, queryClient]);
  const data = !query.isError && !query.isFetching ? query.data : undefined;
  return <section className="wb-report-section" aria-label="运行诊断">
    <h4>运行诊断</h4>
    <StageRetryPanel key={`${conversationId}/${requestId}`} conversationId={conversationId} requestId={requestId} />
    {query.isFetching && <p role="status" className="wb-hint">正在核对当前运行诊断…</p>}
    {query.isError && <p role="alert">运行诊断读取失败：{errorMessage(query.error)}</p>}
    <Button variant="ghost" disabled={query.isFetching} onClick={() => { void query.refetch(); }}>刷新诊断</Button>
    {data?.availability === "unavailable" && <p className="wb-hint">当前没有可读取的可信运行诊断。</p>}
    {data?.availability === "available" && <>
      <p className="wb-hint">观察时间：{data.observed_at}。当前访问仍须核验；运行结束不等于各目标验证完成。</p>
      <p className="wb-hint">下列依赖来自发布计划声明，尚未证明真实 VI 依赖已完整验证。</p>
      {data.units.length === 0 && <p>当前没有展示的目标组件。</p>}
      {data.runtime_conversion && <section aria-label="阶段与目标检查观察">
        <h5>最近转换：{data.runtime_conversion.label}</h5>
        <p>以下来自实际生产器，覆盖本次转换的 {data.runtime_conversion.source_count} 个输入选择；目标检查可能汇总多个组件，不代表当前发布资格或独立可信行为证明。</p>
        {data.runtime_conversion.scope_cancelled && <p>原作用域已取消，已有观察不能用于继续执行。</p>}
        {data.runtime_conversion.stages.length === 0 && <p>没有阶段结果记录。</p>}
        <ol>{data.runtime_conversion.stages.map((stage, index) => <li key={index}>{stageText[stage.stage]}：{producerText[stage.status]} · {stage.attempts} 次尝试</li>)}</ol>
        {data.runtime_conversion.stages_truncated && <p>仅显示最近 {data.runtime_conversion.stages.length} / {data.runtime_conversion.total_stages} 条阶段结果。</p>}
        <ul>{data.runtime_conversion.targets.map((target) => <li key={target.target}>{target.target === "python" ? "Python" : "C"}：{producerText[target.status]}
          <ul>{(["syntax", "compile", "execute", "equivalence"] as const).map((kind) => {
            const check = target.checks.find((item) => item.kind === kind);
            return <li key={kind}>{checkText[kind]}：{check ? checkState[check.state] : "未记录"}</li>;
          })}</ul>
        </li>)}</ul>
      </section>}
      {data.runtime_dependency && <section aria-label="运行中观察到的依赖计划">
        <h5>最近观察到的运行计划</h5>
        <p>{data.runtime_dependency.origin === "declared" ? "来源：显式声明" : data.runtime_dependency.origin === "legacy_dependency" ? "来源：批量解析结果汇总" : "来源：项目扫描材料"}；未验证源同一性或依赖完整性。累计观察 {data.runtime_dependency.observation_count} 次，此处仅展示最近一次。</p>
        {data.runtime_dependency.cyclic && <p>记录包含循环依赖，不能据此认定受支持。</p>}
        <ul>{data.runtime_dependency.nodes.map((node) => <li key={node.id}>{node.label}{node.root && "（根）"}
          <ul>{node.requires.map((id, index) => <li key={`${index}:${id}`}>{node.label} → {data.runtime_dependency?.nodes.find((item) => item.id === id)?.label ?? "未展示节点"}</li>)}</ul>
        </li>)}</ul>
        {data.runtime_dependency.dependencies_truncated && <p>依赖展示达到数量上限，未展示部分仍未知。</p>}
        <ul aria-label="依赖缺口">{data.runtime_dependency.frontier.map((issue, index) => <li key={index}>{issue.label}：{deliveryAction(issue.reason)}<details><summary>原因代码</summary>{issue.reason}</details></li>)}</ul>
        {data.runtime_dependency.frontier_truncated && <p>另有依赖缺口未展示。</p>}
      </section>}
      <ul>{data.units.map((unit) => <li key={unit.id}>
        <strong>{unit.label}</strong><span> · {unit.target === "python" ? "Python" : "C"} · {statusText[unit.status]}</span>
        <p className="wb-hint">组件级独立证据未在此展开；上方生产器观察不能替代本组件资格。</p>
        {unit.reasons.length > 0 && <ul aria-label="所需材料与处理动作">{unit.reasons.map((reason, index) => <li key={`${index}:${reason}`}>{deliveryAction(reason)}<details><summary>原因代码</summary>{reason}</details></li>)}</ul>}
        {unit.reasons_truncated && <p>另有原因未展示。</p>}
        <details><summary>声明依赖 · {unit.total_nodes} 个节点 / {unit.total_edges} 条关系</summary>
          <ul>{unit.nodes.map((node) => <li key={node.id}>
            {node.label}{node.root && "（根）"}
            <ul>{node.requires.map((id) => <li key={id}>{node.label} → {unit.nodes.find((item) => item.id === id)?.label ?? "未展示节点"}</li>)}</ul>
          </li>)}</ul>
          {unit.dependencies_truncated && <p>依赖展示已达到数量上限，不能据此判断完整闭包。</p>}
        </details>
      </li>)}</ul>
      {data.units_truncated && <p>展示 {data.units.length} / {data.total_units} 个组件，未展示部分不视为通过。</p>}
    </>}
      {data && (data.assessment_history?.length ?? 0) > 0 && <details><summary>历史资格评估 · {data.total_assessments} 条记录</summary>
        <p>{data?.history_source === "externally_pinned_snapshot" && "来源：外部固定摘要绑定的历史快照；当前资格不可用。"}以下来自已持久化评估，仅表示当时观察；不代表已经发布或当前仍有资格。来源版本号不是时间戳。</p>
        <ul>{data.assessment_history?.map((item, index) => <li key={index}>{item.label} · {item.target === "python" ? "Python" : "C"} · {item.status === "allowed" ? "当时允许" : item.status === "blocked" ? "当时受阻" : item.status === "canceled" ? "当时已取消" : item.status === "not_requested" ? "当时未请求" : "当时失败"} · 版本 {item.revision}
          <ul>{item.reasons.map((reason, reasonIndex) => <li key={reasonIndex}>{deliveryAction(reason)}</li>)}</ul>
          {item.reasons_truncated && <p>另有历史原因未展示。</p>}
        </li>)}</ul>
        {data.assessment_history_truncated && <p>仅展示最近的有限记录，早期记录未在此展开。</p>}
      </details>}
  </section>;
}
