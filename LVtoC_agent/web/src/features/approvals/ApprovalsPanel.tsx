/**
 * 审批面板：所选轮次的待审批列表；与正文共享查询，runtime 驱动失效。
 * 持久投影的 pending 标记不保证后端重启后仍存在内存审批。
 */

import { useQuery } from "@tanstack/react-query";
import { api } from "../../transport/client";
import { ApprovalCard } from "./ApprovalCard";
import type { JSX } from "react";

interface ApprovalsPanelProps {
  conversationId: string | null;
  requestId: string | null;
  hasPending: boolean;
}

export function ApprovalsPanel({
  conversationId,
  requestId,
  hasPending,
}: ApprovalsPanelProps): JSX.Element {
  const approvals = useQuery({
    queryKey: ["approvals", requestId],
    enabled: conversationId !== null && requestId !== null && hasPending,
    refetchInterval: 2000,
    queryFn: ({ signal }) => {
      if (conversationId === null || requestId === null) {
        return { items: [] };
      }
      return api.listApprovals(conversationId, requestId, signal);
    },
  });

  const items = approvals.data?.items ?? [];
  return (
    <section className="wb-panel wb-approval-panel" data-pending={hasPending} aria-label="待审批">
      <h3 className="wb-panel-title">审批</h3>
      {!hasPending && <p className="wb-hint">当前没有待审批的操作。</p>}
      {hasPending && approvals.isPending && <p className="wb-hint" role="status">加载审批详情…</p>}
      {hasPending && approvals.isError && <p role="alert">审批详情加载失败。<button type="button" className="wb-button wb-button-secondary" onClick={() => { void approvals.refetch(); }}>重试</button></p>}
      {hasPending && approvals.isSuccess && items.length === 0 && <p className="wb-hint">此审批已失效或已处理；不能仅凭历史标记继续授权。</p>}
      {items.map((approval) => (
        <ApprovalCard key={approval.approval_id} approval={approval} />
      ))}
    </section>
  );
}
