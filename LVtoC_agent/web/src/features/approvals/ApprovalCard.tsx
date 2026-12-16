/**
 * 审批卡片（§9.3）：transcript 内联与右栏共用。
 * 展示 ApprovalSnapshot 的 summary（服务端已脱敏，无 raw args）；
 * approve/deny 走 /approvals/{id}/decision，结果由 SSE 事件回推。
 */

import { useMutation } from "@tanstack/react-query";
import { Check, ShieldCheck, X } from "lucide-react";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { Button } from "../../components/Button";
import { activityLabel } from "../../components/activityLabels";
import type { ApprovalSnapshotDto } from "../../contracts/api";
import type { JSX } from "react";

interface ApprovalCardProps {
  approval: ApprovalSnapshotDto;
}

export function ApprovalCard({ approval }: ApprovalCardProps): JSX.Element {
  const decision = useMutation({
    mutationFn: (value: "approved" | "denied") =>
      api.decideApproval(approval.approval_id, {
        conversation_id: approval.conversation_id,
        request_id: approval.request_id,
        decision: value,
      }),
  });

  const decided = approval.state === "approved" || approval.state === "denied";

  return (
    <section
      className="wb-approval-card"
      data-state={approval.state}
      aria-label="待审批操作"
    >
      <header className="wb-approval-head">
        <ShieldCheck size={18} aria-hidden />
        <strong className="wb-approval-tool">{activityLabel(approval.tool_name)}</strong>
        <span className="wb-approval-kind">{approval.kind}</span>
      </header>
      <dl className="wb-approval-summary">
        {Object.entries(approval.summary).map(([key, value]) => (
          <div key={key} className="wb-approval-row">
            <dt>{key}</dt>
            <dd>{formatValue(value)}</dd>
          </div>
        ))}
      </dl>
      {!decided && (
        <footer className="wb-approval-actions">
          <Button
            variant="primary"
            disabled={decision.isPending}
            busy={decision.isPending && decision.variables === "approved"}
            onClick={() => {
              decision.mutate("approved");
            }}
          >
            <Check size={14} aria-hidden />
            允许
          </Button>
          <Button
            variant="danger"
            disabled={decision.isPending}
            busy={decision.isPending && decision.variables === "denied"}
            onClick={() => {
              decision.mutate("denied");
            }}
          >
            <X size={14} aria-hidden />
            拒绝
          </Button>
        </footer>
      )}
      {decided && (
        <footer className="wb-approval-actions">
          <span className="wb-hint">
            已{approval.state === "approved" ? "允许" : "拒绝"}
          </span>
        </footer>
      )}
      {decision.isError && (
        <p className="wb-error-text" role="alert">
          决策提交失败：{errorMessage(decision.error)}
        </p>
      )}
    </section>
  );
}

function formatValue(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (value === null || value === undefined) {
    return "—";
  }
  return JSON.stringify(value);
}
