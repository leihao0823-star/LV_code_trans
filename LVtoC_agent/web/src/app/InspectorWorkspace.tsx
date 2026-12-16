import { useQuery } from "@tanstack/react-query";
import { Activity, Files, PanelRightClose, ScanLine } from "lucide-react";
import { useState } from "react";
import { activityPhase, runStatusLabel } from "../components/activityLabels";
import { Button } from "../components/Button";
import { ApprovalsPanel } from "../features/approvals/ApprovalsPanel";
import { ArtifactsPanel } from "../features/artifacts/ArtifactsPanel";
import { ToolRow } from "../features/transcript/Transcript";
import { readProjection, useRunsStore } from "../stores/runs";
import { useUiStore } from "../stores/ui";
import { api } from "../transport/client";
import { errorMessage } from "../transport/errors";
import type { JSX } from "react";

export function InspectorWorkspace({ conversationId, requestId, activeRequestId, onClose }: {
  conversationId: string | null; requestId: string | null; activeRequestId: string | null; onClose: () => void;
}): JSX.Element {
  const [tab, setTab] = useState<"activity" | "artifacts">("activity");
  const selectRun = useUiStore((state) => state.selectRun);
  const tail = useRunsStore((state) => requestId === null ? undefined : state.tails[requestId]);
  const run = useQuery({
    queryKey: ["run", conversationId, requestId],
    enabled: conversationId !== null && requestId !== null,
    queryFn: ({ signal }) => api.getRun(conversationId!, requestId!, signal),
    refetchInterval: requestId === activeRequestId && !tail?.projection.terminal ? 5000 : false,
  });
  const snapshot = run.data === undefined ? null : readProjection(run.data.projection, run.data.high_water);
  const projection = tail?.projection ?? snapshot;
  const current = requestId !== null && requestId === activeRequestId;
  return <aside className="wb-right-pane" aria-label="详情面板">
    <header className="wb-right-pane-head"><h2>检查工作区</h2><Button variant="ghost" aria-label="收起右栏" onClick={onClose}><PanelRightClose size={16} aria-hidden /></Button></header>
    <div className="wb-inspector-context"><span>{current ? "当前轮次" : requestId ? "历史轮次" : "尚未选择轮次"}</span>
      {!current && activeRequestId && <Button variant="ghost" onClick={() => selectRun(activeRequestId)}>返回当前轮次</Button>}
      {requestId && <code title={requestId}>{requestId.slice(0, 8)}</code>}
    </div>
    <nav className="wb-inspector-tabs" aria-label="检查分区">
      <Button variant={tab === "activity" ? "secondary" : "ghost"} aria-pressed={tab === "activity"} onClick={() => setTab("activity")}><Activity size={15} aria-hidden />活动</Button>
      <Button variant={tab === "artifacts" ? "secondary" : "ghost"} aria-pressed={tab === "artifacts"} onClick={() => setTab("artifacts")}><Files size={15} aria-hidden />工件</Button>
    </nav>
    <div className="wb-right-pane-body">
      {requestId === null ? <div className="wb-inspector-empty">
        <ScanLine size={30} aria-hidden />
        <strong>{tab === "artifacts" ? "查看本轮文件" : "跟踪运行进度"}</strong>
        <p className="wb-hint">发送消息后查看活动，或在历史消息旁选择“查看本轮”。</p>
      </div> : tab === "artifacts" ?
        <ArtifactsPanel key={`${conversationId}:${requestId}`} conversationId={conversationId} requestId={requestId} artifactIds={projection?.artifact_ids ?? []} /> : <>
          {run.isError && <p role="alert">轮次读取失败：{errorMessage(run.error)} <Button onClick={() => { void run.refetch(); }}>重试</Button></p>}
          {!projection && run.isPending && <p role="status">加载活动…</p>}
          <ApprovalsPanel conversationId={conversationId} requestId={requestId} hasPending={projection?.pending_approval != null} />
          {projection && <>
            <div className="wb-inspector-status" data-status={projection.status}><span className="wb-eyebrow">运行状态</span>
              <strong data-status={projection.status}>{runStatusLabel(projection.status)}</strong>
              {projection.phase && projection.phase !== projection.status && <small>{activityPhase(projection.phase, projection.phase)}</small>}</div>
            {projection.error && <p role="alert" className="wb-error-text">{projection.error}</p>}
            {projection.reasoning && <details className="wb-reasoning"><summary>思考过程</summary><div className="wb-reasoning-body">{projection.reasoning}</div></details>}
            {projection.tools.length > 0 && <section className="wb-tool-timeline"><h3 className="wb-panel-title">工具活动<span aria-hidden>{projection.tools.length}</span></h3>
              {projection.tools.map((tool) => <ToolRow key={tool.tool_call_id} tool={tool} ended={projection.terminal} />)}</section>}
            {projection.tools.length === 0 && <p className="wb-hint">此轮暂无工具活动。</p>}
            <p className="wb-hint">工具完成与文件生成不代表语法、编译、执行或行为等价已验证；以报告记录为准。</p>
          </>}
        </>}
    </div>
  </aside>;
}
