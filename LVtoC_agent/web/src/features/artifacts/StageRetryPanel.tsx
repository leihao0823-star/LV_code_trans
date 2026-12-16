/** Choices are live owner capabilities, never historical execution authority. */
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Button } from "../../components/Button";
import { useRunsStore } from "../../stores/runs";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import type { JSX } from "react";

const names = { semantic: "语义", codegen: "生成", review: "审查" };
const statuses = { waiting: "等待选择", queued: "已提交选择", executing: "正在恢复选定阶段", recovered: "选定阶段已恢复",
  rejected: "材料、政策或执行检查未通过", expired: "材料等待窗口已过期", cancelled: "已取消", unavailable: "缺少受支持的阶段材料" };

export function StageRetryPanel({ conversationId, requestId }: { conversationId: string; requestId: string }): JSX.Element {
  return <StageRetrySession key={`${conversationId}/${requestId}`} conversationId={conversationId} requestId={requestId} />;
}

function StageRetrySession({ conversationId, requestId }: { conversationId: string; requestId: string }): JSX.Element {
  const terminal = useRunsStore((state) => state.tails[requestId]?.projection.terminal);
  const current = useRef(true);
  const keys = useRef(new Map<string, string>());
  const submitting = useRef(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const query = useQuery({ queryKey: ["stage-choices", conversationId, requestId],
    queryFn: ({ signal }) => api.getStageChoices(conversationId, requestId, signal),
    refetchInterval: (state) => terminal === false || state.state.data?.items.some((item) =>
      item.status === "waiting" || item.status === "queued" || item.status === "executing") ? 1000 : false,
    refetchOnWindowFocus: false, retry: false, staleTime: 0 });
  const refetch = query.refetch;
  useEffect(() => {
    current.current = true;
    return () => { current.current = false; };
  }, []);
  useEffect(() => {
    if (terminal) void refetch();
  }, [terminal, refetch]);
  async function submit(ticket: string): Promise<void> {
    if (submitting.current || terminal || query.isFetching || query.isError) return;
    const item = query.data?.items.find((choice) => choice.ticket === ticket);
    if (!item?.can_submit || item.status !== "waiting") return;
    const key = keys.current.get(ticket) ?? crypto.randomUUID();
    keys.current.set(ticket, key);
    submitting.current = true;
    setPending(true);
    setError("");
    try {
      await api.selectStage(conversationId, requestId, ticket, key);
    } catch (failure) {
      if (current.current) setError(errorMessage(failure));
    } finally {
      if (current.current) {
        submitting.current = false;
        setPending(false);
        void query.refetch();
      }
    }
  }
  const data = !query.isError && !query.isFetching ? query.data : undefined;
  return <section className="wb-report-section" aria-label="阶段恢复">
    <h5>阶段恢复</h5>
    <p>仅恢复原请求的选定阶段；不重新运行完整流程，不恢复已撤销资格。</p>
    <Button variant="ghost" disabled={query.isFetching || pending} onClick={() => { void query.refetch(); }}>刷新阶段材料</Button>
    {query.isError && <p role="alert">阶段材料读取失败：{errorMessage(query.error)}</p>}
    {error && <p role="alert">阶段选择未确认：{error}</p>}
    {data && data.items.length === 0 && <p>当前没有可恢复的合格阶段材料；历史诊断不能作为重试输入。</p>}
    {data && <ul>{data.items.map((item) => <li key={item.ticket}>
      {names[item.stage]}（{item.recipe}）：{statuses[item.status]}
      {item.status === "waiting" && <p>失败后最多等待 {data.wait_seconds} 秒；执行前仍会核对材料、原政策和取消状态。</p>}
      <Button disabled={!item.can_submit || item.status !== "waiting" || terminal === true || pending}
        onClick={() => { void submit(item.ticket); }}>重试所选阶段：{names[item.stage]}</Button>
      {item.effects_applied && <p>已应用原请求允许的 SDK 效果。</p>}
      {item.status === "unavailable" && <p>需原请求仍有效、原生产器支持独立材料消费且效果可以安全应用；正式发布或外部提取材料不能借此自动取得重试资格。</p>}
      {item.reason && <details><summary>原因代码</summary>{item.reason}</details>}
      <p>此记录不代表工件已发布或行为验证通过。</p>
    </li>)}</ul>}
  </section>;
}
