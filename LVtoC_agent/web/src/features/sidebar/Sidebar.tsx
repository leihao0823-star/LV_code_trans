/**
 * 会话侧栏（§9.2）：新建/选择/删除会话（删除二次确认）；
 * 活跃 run 徽标来自 runs store（非服务端轮询）。
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { MessageSquarePlus, PanelLeftClose, Settings, Trash2 } from "lucide-react";
import { useState } from "react";
import { Button } from "../../components/Button";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import type { ConversationSummaryDto } from "../../contracts/api";
import { isTerminalRunStatus } from "../../contracts/events";
import { api } from "../../transport/client";
import { useRunsStore } from "../../stores/runs";
import { useUiStore } from "../../stores/ui";
import type { JSX } from "react";

interface SidebarProps {
  onClose?: () => void;
  onNavigate?: () => void;
}

export function Sidebar({ onClose, onNavigate }: SidebarProps): JSX.Element {
  const queryClient = useQueryClient();
  const page = useUiStore((state) => state.page);
  const setPage = useUiStore((state) => state.setPage);
  const selectedId = useUiStore((state) => state.selectedConversationId);
  const selectConversation = useUiStore((state) => state.selectConversation);
  const [pendingDelete, setPendingDelete] = useState<ConversationSummaryDto | null>(null);

  const conversations = useQuery({
    queryKey: ["conversations"],
    queryFn: ({ signal }) => api.listConversations({}, signal),
  });

  const create = useMutation({
    mutationFn: () => api.createConversation({}),
    onSuccess: (created) => {
      selectConversation(created.id);
      setPage("workspace");
      onNavigate?.();
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    },
  });

  const remove = useMutation({
    mutationFn: (item: ConversationSummaryDto) =>
      api.deleteConversation(item.id, item.revision),
    onSuccess: (_result, item) => {
      setPendingDelete(null);
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      if (selectedId === item.id) {
        selectConversation(null);
      }
    },
  });

  return (
    <aside className="wb-sidebar" aria-label="会话列表">
      <div className="wb-sidebar-head">
        <Button
          variant="primary"
          busy={create.isPending}
          onClick={() => {
            create.mutate();
          }}
        >
          <MessageSquarePlus size={14} aria-hidden />
          新对话
        </Button>
        {onClose !== undefined && (
          <Button variant="ghost" aria-label="收起侧栏" onClick={onClose}>
            <PanelLeftClose size={16} aria-hidden />
          </Button>
        )}
      </div>
      <nav className="wb-sidebar-list" aria-label="会话">
        {conversations.isLoading && <p className="wb-hint">加载中…</p>}
        {conversations.isError && (
          <p className="wb-error-text">会话列表加载失败，请重试。</p>
        )}
        {conversations.data?.items.map((item) => (
          <SidebarItem
            key={item.id}
            item={item}
            selected={page === "workspace" && item.id === selectedId}
            onSelect={() => {
              selectConversation(item.id);
              setPage("workspace");
              onNavigate?.();
            }}
            onDelete={() => {
              setPendingDelete(item);
            }}
          />
        ))}
        {conversations.data?.items.length === 0 && (
          <p className="wb-hint">还没有会话，点击“新对话”开始。</p>
        )}
      </nav>
      <SidebarFooter onNavigate={onNavigate} />
      <ConfirmDialog
        open={pendingDelete !== null}
        title="删除会话"
        body={"将删除会话“".concat(
          pendingDelete?.title ?? "",
          "”及其全部消息记录；对应 run 与事件历史一并失效。",
        )}
        confirmLabel="删除"
        danger
        busy={remove.isPending}
        onConfirm={() => {
          if (pendingDelete !== null) {
            remove.mutate(pendingDelete);
          }
        }}
        onCancel={() => {
          setPendingDelete(null);
        }}
      />
    </aside>
  );
}

export function SidebarFooter({ compact = false, onNavigate }: {
  compact?: boolean;
  onNavigate?: (() => void) | undefined;
}): JSX.Element {
  const page = useUiStore((state) => state.page);
  const setPage = useUiStore((state) => state.setPage);
  return (
    <nav className="wb-sidebar-footer" aria-label="全局导航">
      <Button
        variant="ghost"
        className="wb-button wb-button-ghost wb-settings-link"
        aria-label="设置"
        title={compact ? "设置" : undefined}
        aria-current={page === "settings" ? "page" : undefined}
        onClick={() => {
          setPage("settings");
          onNavigate?.();
        }}
      >
        <Settings size={18} aria-hidden />
        {!compact && <span>设置</span>}
      </Button>
    </nav>
  );
}

function SidebarItem({
  item,
  selected,
  onSelect,
  onDelete,
}: {
  item: ConversationSummaryDto;
  selected: boolean;
  onSelect: () => void;
  onDelete: () => void;
}): JSX.Element {
  const activeStatus = useRunsStore((state) => {
    const requestId = state.activeByConversation[item.id];
    const tail = requestId === undefined ? undefined : state.tails[requestId];
    return tail?.projection.terminal === true ? undefined : tail?.projection.status;
  });

  return (
    <div
      className="wb-sidebar-item"
      data-selected={selected}
      data-active={activeStatus !== undefined}
    >
      <button type="button" className="wb-sidebar-select" onClick={onSelect} aria-current={selected || undefined}>
        <span className="wb-sidebar-title">{item.title}</span>
        {activeStatus !== undefined && !isTerminalRunStatus(activeStatus) && (
          <span className="wb-badge" data-status={activeStatus}>
            {activeStatus === "awaiting_approval"
              ? "待审批"
              : activeStatus === "running"
                ? "运行中"
                : activeStatus === "canceling"
                  ? "取消中"
                  : "活动中"}
          </span>
        )}
      </button>
      <button
        type="button"
        className="wb-sidebar-delete"
        aria-label={"删除会话 ".concat(item.title)}
        onClick={onDelete}
        disabled={item.deleted}
      >
        <Trash2 size={14} aria-hidden />
      </button>
    </div>
  );
}
