/**
 * 会话侧栏（§9.2）：新建/选择/删除会话（删除二次确认）；
 * 活跃徽标优先 runs store，并使用批量服务端摘要发现后台请求。
 */

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { MessageSquarePlus, PanelLeftClose, Settings, Trash2, MoreHorizontal } from "lucide-react";
import { useMemo, useState } from "react";
import { useConversations } from "../../app/queries";
import { composerController } from "../composer/ComposerController";
import { Button } from "../../components/Button";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import { Dialog } from "../../components/Dialog";
import { ContextMenu, type MenuPosition } from "../../components/ContextMenu";
import { errorMessage } from "../../transport/errors";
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
  const settingsGuard = useUiStore((state) => state.page === "settings" && (state.settingsDirty || state.settingsBusy));
  const setPage = useUiStore((state) => state.setPage);
  const selectedId = useUiStore((state) => state.selectedConversationId);
  const selectConversation = useUiStore((state) => state.selectConversation);
  const [pendingDelete, setPendingDelete] = useState<ConversationSummaryDto | null>(null);
  const [menu, setMenu] = useState<{ item: ConversationSummaryDto; position: MenuPosition } | null>(null);
  const [renaming, setRenaming] = useState<ConversationSummaryDto | null>(null);
  const [title, setTitle] = useState("");
  const rename = useMutation({
    mutationFn: async (item: ConversationSummaryDto) => {
      // List revisions may lag behind the composer's draft writes.
      const current = await api.getConversation(item.id);
      if (current.title !== item.title) throw new Error("名称已在其他窗口修改，请关闭后重新打开");
      return api.renameConversation(item.id, { title: title.trim(), expected_revision: current.revision });
    },
    onSuccess: () => {
      setRenaming(null);
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["conversation"] });
    },
    onError: () => { void queryClient.invalidateQueries({ queryKey: ["conversations"] }); },
  });

  const conversations = useConversations();
  const [filter, setFilter] = useState("");
  const items = useMemo(() => {
    const byId = new Map<string, ConversationSummaryDto>();
    for (const page of conversations.data?.pages ?? []) for (const item of page.items) byId.set(item.id, item);
    return [...byId.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at) || b.id.localeCompare(a.id));
  }, [conversations.data]);
  const filtered = items.filter((item) => item.title.toLocaleLowerCase().includes(filter.toLocaleLowerCase()));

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
    mutationFn: async (item: ConversationSummaryDto) => {
      const current = await api.getConversation(item.id);
      if (current.title !== item.title) throw new Error("名称已变更，请重新确认删除");
      return api.deleteConversation(item.id, current.revision);
    },
    onSuccess: (_result, item) => {
      setPendingDelete(null);
      const runIds = new Set(Object.values(useRunsStore.getState().tails)
        .filter((tail) => tail.conversationId === item.id).map((tail) => tail.requestId));
      for (const query of queryClient.getQueryCache().findAll({ queryKey: ["run", item.id] })) {
        const requestId = query.queryKey[2];
        if (typeof requestId === "string") runIds.add(requestId);
      }
      composerController.dropConversation(item.id);
      useUiStore.getState().forgetTranscript(item.id);
      useRunsStore.getState().dropConversation(item.id);
      queryClient.removeQueries({ predicate: ({ queryKey }) =>
        (queryKey[0] === "artifact-preview" && queryKey[1] === item.id) ||
        ((queryKey[0] === "approvals" || queryKey[0] === "artifacts") && typeof queryKey[1] === "string" && runIds.has(queryKey[1])) });
      void queryClient.cancelQueries({ queryKey: ["conversations"] });
      queryClient.removeQueries({ queryKey: ["conversation", item.id] });
      queryClient.removeQueries({ queryKey: ["messages", item.id] });
      queryClient.removeQueries({ queryKey: ["run", item.id] });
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
          disabled={settingsGuard}
          title={settingsGuard ? "请先保存设置，或返回工作区并确认放弃修改" : undefined}
          onClick={() => {
            if (!settingsGuard) create.mutate();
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
      <label className="wb-sidebar-search"><span className="wb-visually-hidden">筛选已加载会话</span>
        <input value={filter} placeholder="筛选已加载会话…" onChange={(event) => setFilter(event.target.value)} />
      </label>
      <nav className="wb-sidebar-list" aria-label="会话">
        {conversations.isLoading && <p className="wb-hint">加载中…</p>}
        {conversations.isError && (
          <p className="wb-error-text" role="alert">会话列表加载失败。<Button onClick={() => { void conversations.refetch(); }}>重试</Button></p>
        )}
        {filtered.map((item, index) => (
          <div key={item.id}>
          {dateGroup(item.updated_at) !== dateGroup(filtered[index - 1]?.updated_at) && <h2 className="wb-sidebar-group">{dateGroup(item.updated_at)}</h2>}
          <SidebarItem
            key={item.id}
            item={item}
            mutationBlocked={settingsGuard}
            selected={page === "workspace" && item.id === selectedId}
            onSelect={() => {
              selectConversation(item.id);
              setPage("workspace");
              onNavigate?.();
            }}
            onDelete={() => {
              if (!settingsGuard) setPendingDelete(item);
            }}
            onMenu={(position) => setMenu({ item, position })}
          />
          </div>
        ))}
        {conversations.hasNextPage && <Button busy={conversations.isFetchingNextPage} onClick={() => { void conversations.fetchNextPage(); }}>加载更早会话</Button>}
        {filter !== "" && filtered.length === 0 && <p className="wb-hint">已加载会话中没有匹配结果。</p>}
        {items.length === 0 && (
          <p className="wb-hint">还没有会话，点击“新对话”开始。</p>
        )}
      </nav>
      <SidebarFooter onNavigate={onNavigate} />
      {menu !== null && <ContextMenu position={menu.position} onClose={() => setMenu(null)}
        onRename={() => {
          rename.reset(); setTitle(menu.item.title); setRenaming(menu.item); setMenu(null);
        }}
        onDelete={() => { if (!settingsGuard) setPendingDelete(menu.item); setMenu(null); }} />}
      <Dialog open={renaming !== null} title="重命名会话" onClose={() => { if (!rename.isPending) setRenaming(null); }} width={400}>
        <form onSubmit={(event) => {
          event.preventDefault();
          if (renaming !== null && title.trim() !== "" && !rename.isPending) rename.mutate(renaming);
        }}>
          <label>会话名称<input aria-label="会话名称" value={title} maxLength={200} disabled={rename.isPending}
            onChange={(event) => setTitle(event.target.value)} /></label>
          {rename.isError && <p role="alert">重命名失败：{errorMessage(rename.error)}</p>}
          <Button type="submit" disabled={title.trim() === ""} busy={rename.isPending}>保存名称</Button>
        </form>
      </Dialog>
      {remove.isError && <p role="alert">删除失败：{errorMessage(remove.error)}</p>}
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
          if (pendingDelete !== null && !settingsGuard) {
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

function dateGroup(value: string | undefined): string {
  if (value === undefined) return "";
  const date = new Date(value);
  const today = new Date();
  if (!Number.isFinite(date.getTime())) return "更早";
  if (date.toDateString() === today.toDateString()) return "今天";
  today.setDate(today.getDate() - 1);
  if (date.toDateString() === today.toDateString()) return "昨天";
  return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long" }).format(date);
}

function SidebarItem({
  item,
  mutationBlocked,
  selected,
  onSelect,
  onDelete,
  onMenu,
}: {
  item: ConversationSummaryDto;
  mutationBlocked: boolean;
  selected: boolean;
  onSelect: () => void;
  onDelete: () => void;
  onMenu: (position: MenuPosition) => void;
}): JSX.Element {
  const activeStatus = useRunsStore((state) => {
    const requestId = state.activeByConversation[item.id];
    const tail = requestId === undefined ? undefined : state.tails[requestId];
    return tail?.projection.terminal === true ? undefined : (tail?.projection.status ?? item.active_run?.status);
  });

  return (
    <div
      className="wb-sidebar-item"
      data-selected={selected}
      data-active={activeStatus !== undefined}
      onContextMenu={(event) => { event.preventDefault(); onMenu({ x: event.clientX, y: event.clientY }); }}
      onKeyDown={(event) => {
        if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
          event.preventDefault();
          const rect = event.currentTarget.getBoundingClientRect();
          onMenu({ x: rect.left, y: rect.bottom });
        }
      }}
    >
      <button type="button" className="wb-sidebar-select" onClick={onSelect} aria-current={selected || undefined}>
        <span className="wb-sidebar-title">{item.title}</span>
        {activeStatus !== undefined && !isTerminalRunStatus(activeStatus) && (
          <span className="wb-badge" data-status={activeStatus}>
            {item.has_pending_approval || activeStatus === "awaiting_approval"
              ? "待审批"
              : activeStatus === "running"
                ? "运行中"
                : activeStatus === "canceling"
                  ? "取消中"
                  : "活动中"}
          </span>
        )}
      </button>
      <button type="button" className="wb-sidebar-delete" aria-label={"会话操作 ".concat(item.title)} aria-haspopup="menu" onClick={(event) => {
        const rect = event.currentTarget.getBoundingClientRect(); onMenu({ x: rect.left, y: rect.bottom });
      }}>
        <MoreHorizontal size={14} aria-hidden />
      </button>
      <button
        type="button"
        className="wb-sidebar-delete"
        aria-label={"删除会话 ".concat(item.title)}
        onClick={onDelete}
        disabled={item.deleted || mutationBlocked}
      >
        <Trash2 size={14} aria-hidden />
      </button>
    </div>
  );
}
