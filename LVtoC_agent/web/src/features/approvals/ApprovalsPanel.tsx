/**
 * 审批面板（§9.2 右栏）：当前会话活跃 run 的待审批列表。
 * 数据经轮询 GET approvals（SSE 事件驱动刷新在 transcript 内完成）。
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
    queryKey: ["approvals-panel", requestId],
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
    <section className="wb-panel" aria-label="待审批">
      <h3 className="wb-panel-title">审批</h3>
      {!hasPending && <p className="wb-hint">当前没有待审批的操作。</p>}
      {hasPending && items.length === 0 && (
        <p className="wb-hint">加载审批详情…</p>
      )}
      {items.map((approval) => (
        <ApprovalCard key={approval.approval_id} approval={approval} />
      ))}
    </section>
  );
}
