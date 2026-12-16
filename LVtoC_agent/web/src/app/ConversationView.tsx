import { WorkspaceHeader } from "../components/WorkspaceHeader";
/**
 * 中栏：会话详情 + 记录 + 输入区。
 * useRunStream 只登记身份，订阅由应用 RunRuntime 持有；busy 只对本会话生效。
 */

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { Folder, MessageSquare, PanelRight } from "lucide-react";
import { Button } from "../components/Button";
import { useUiStore } from "../stores/ui";
import { api } from "../transport/client";
import { errorMessage } from "../transport/errors";
import { captureRunDiscovery, useRunsStore } from "../stores/runs";
import { Composer } from "../features/composer/Composer";
import { Transcript } from "../features/transcript/Transcript";
import { useRunStream } from "../features/transcript/useRunStream";
import type { JSX } from "react";

interface ConversationViewProps {
  conversationId: string;
}

export function ConversationView({ conversationId }: ConversationViewProps): JSX.Element {
  const queryClient = useQueryClient();
  const detail = useQuery({
    queryKey: ["conversation", conversationId],
    queryFn: async ({ signal }) => {
      const discover = captureRunDiscovery();
      const conversation = await api.getConversation(conversationId, signal);
      if (!signal.aborted && conversation.active_run) discover(conversationId, conversation.active_run.request_id);
      return conversation;
    },
  });

  const toggleRight = useUiStore((state) => state.toggleRightPane);
  const rightOpen = useUiStore((state) => state.rightPaneOpen);
  const activeRequestId = useRunsStore(
    (state) => state.activeByConversation[conversationId] ?? null,
  );
  const tail = useRunsStore((state) =>
    activeRequestId === null ? undefined : state.tails[activeRequestId],
  );
  useRunStream(conversationId, activeRequestId);
  const busy = tail !== undefined && !tail.projection.terminal;

  // Policy uses the controller's shared draft revision; header no longer owns a second revision override.
  const onRevision = useCallback(() => undefined, []);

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

  const title = detail.data.title.startsWith("项目 · ") ? detail.data.title.slice(5) : detail.data.title;
  return (
    <main className="wb-main">
      <WorkspaceHeader title={title} location={detail.data.project_id
        ? <><Folder size={16} aria-hidden />项目工作区</>
        : <><MessageSquare size={16} aria-hidden />工作台</>}>
        {busy && <span className="wb-header-running"><span className="wb-spinner" aria-hidden />处理中</span>}
        <Button variant="ghost" aria-label={rightOpen ? "收起详情面板" : "展开详情面板"} aria-expanded={rightOpen} onClick={() => toggleRight(!rightOpen)}><PanelRight size={18} aria-hidden /></Button>
      </WorkspaceHeader>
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
    </main>
  );
}
