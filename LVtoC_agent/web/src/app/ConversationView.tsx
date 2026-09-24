/**
 * 中栏：会话详情 + 记录 + 输入区。
 * 活跃 run 的订阅驱动在这里挂载（useRunStream）；busy 只对本会话生效。
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useState } from "react";
import { api } from "../transport/client";
import { errorMessage } from "../transport/errors";
import { useRunsStore } from "../stores/runs";
import { Composer } from "../features/composer/Composer";
import { Transcript } from "../features/transcript/Transcript";
import { useRunStream } from "../features/transcript/useRunStream";
import type { JSX } from "react";

const VI_MODES = [
  { value: "ask", label: "访问 VI 前询问" },
  { value: "auto", label: "只读自动 / 写入询问" },
  { value: "full", label: "完全信任" },
];

interface ConversationViewProps {
  conversationId: string;
}

export function ConversationView({ conversationId }: ConversationViewProps): JSX.Element {
  const queryClient = useQueryClient();
  const detail = useQuery({
    queryKey: ["conversation", conversationId],
    queryFn: ({ signal }) => api.getConversation(conversationId, signal),
  });

  const activeRequestId = useRunsStore(
    (state) => state.activeByConversation[conversationId] ?? null,
  );
  const tail = useRunsStore((state) =>
    activeRequestId === null ? undefined : state.tails[activeRequestId],
  );
  useRunStream(conversationId, activeRequestId);
  const busy = tail !== undefined && !tail.projection.terminal;

  const [revisionOverride, setRevisionOverride] = useState<number | null>(null);
  const onRevision = useCallback((revision: number) => {
    setRevisionOverride(revision);
  }, []);

  const policy = useMutation({
    mutationFn: (mode: string) => {
      const base = revisionOverride ?? detail.data?.revision ?? 0;
      return api.updatePolicy(conversationId, {
        vi_permission_mode: mode,
        expected_revision: base,
      });
    },
    onSuccess: () => {
      setRevisionOverride(null);
      void queryClient.invalidateQueries({ queryKey: ["conversation", conversationId] });
    },
  });

  if (detail.isLoading) {
    return <div className="wb-main-loading wb-hint">加载会话…</div>;
  }
  if (detail.isError || detail.data === undefined) {
    return (
      <div className="wb-main-error" role="alert">
        <p className="wb-error-text">会话加载失败：{errorMessage(detail.error)}</p>
        <button
          type="button"
          className="wb-button wb-button-secondary"
          onClick={() => {
            void queryClient.invalidateQueries({ queryKey: ["conversation", conversationId] });
          }}
        >
          重试
        </button>
      </div>
    );
  }

  return (
    <div className="wb-main">
      <header className="wb-main-header">
        <h1 className="wb-main-title">{detail.data.title}</h1>
        <label className="wb-vi-mode">
          <span className="wb-hint">VI 权限</span>
          <select
            value={detail.data.vi_permission_mode}
            disabled={policy.isPending || busy}
            aria-label="VI 权限模式"
            onChange={(event) => {
              policy.mutate(event.target.value);
            }}
          >
            {VI_MODES.map((mode) => (
              <option key={mode.value} value={mode.value}>
                {mode.label}
              </option>
            ))}
          </select>
        </label>
      </header>
      {policy.isError && (
        <p className="wb-error-text wb-main-policy-error" role="alert">
          权限模式修改失败：{errorMessage(policy.error)}
        </p>
      )}
      <div className="wb-main-body">
        <Transcript conversationId={conversationId} activeRequestId={activeRequestId} />
        <Composer
          conversation={detail.data}
          activeRequestId={activeRequestId}
          busy={busy}
          cancelRequested={tail?.projection.cancel_requested === true}
          onRevision={onRevision}
        />
      </div>
    </div>
  );
}
