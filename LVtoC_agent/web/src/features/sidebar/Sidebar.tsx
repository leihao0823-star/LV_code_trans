/**
 * 会话侧栏（§9.2）：新建/选择/删除会话（删除二次确认）；
 * 活跃徽标优先 runs store，并使用批量服务端摘要发现后台请求。
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, Plus, MessageSquare, PanelLeftClose, Settings, Trash2, MoreHorizontal, Search, X, Folder, FolderPlus, SquarePen, ChevronDown } from "lucide-react";
import { useId, useMemo, useRef, useState } from "react";
import { useConversations } from "../../app/queries";
import { composerController } from "../composer/ComposerController";
import { Button } from "../../components/Button";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import { Dialog } from "../../components/Dialog";
import { ContextMenu, type MenuPosition } from "../../components/ContextMenu";
import { errorMessage } from "../../transport/errors";
import type { ConversationSummaryDto, ProjectDetailDto, ProjectFolderDto, WorkspaceProjectDto } from "../../contracts/api";
import { isTerminalRunStatus } from "../../contracts/events";
import { api } from "../../transport/client";
import { useRunsStore } from "../../stores/runs";
import { useUiStore } from "../../stores/ui";
import type { JSX } from "react";

interface SidebarProps {
  onClose?: () => void;
  onNavigate?: () => void;
}

interface WorkspaceProject { name: string; folder: string; conversationId: string }
const PROJECTS_KEY = "lv-agent-workspace-projects-v1";
const PROJECT_TITLE_PREFIX = "项目 · ";

function readProjects(): WorkspaceProject[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(PROJECTS_KEY) ?? "[]");
    if (!Array.isArray(value)) return [];
    return value.filter((item): item is WorkspaceProject =>
      typeof item === "object" && item !== null && typeof item.name === "string" &&
      typeof item.folder === "string" && typeof item.conversationId === "string");
  } catch { return []; }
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
  const renameFormId = useId();
  const [title, setTitle] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [projectOpen, setProjectOpen] = useState(false);
  const [editing, setEditing] = useState<ProjectDetailDto | null>(null);
  const [projectName, setProjectName] = useState("");
  const projectNameEdited = useRef(false);
  const [projectBusy, setProjectBusy] = useState(false);
  const [projectError, setProjectError] = useState("");
  const [projectFolder, setProjectFolder] = useState<ProjectFolderDto | null>(null);
  const [legacyProjects] = useState(readProjects);
  const [activeProjectId, setActiveProjectId] = useState<string | null>(null);
  const projectList = useQuery({ queryKey: ["projects"], queryFn: ({ signal }) => api.listProjects(signal), staleTime: 0 });
  const [projectsExpanded, setProjectsExpanded] = useState(true);
  const [recentExpanded, setRecentExpanded] = useState(true);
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
  const searchRef = useRef<HTMLInputElement>(null);
  const items = useMemo(() => {
    const byId = new Map<string, ConversationSummaryDto>();
    for (const page of conversations.data?.pages ?? []) for (const item of page.items) byId.set(item.id, item);
    return [...byId.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at) || b.id.localeCompare(a.id));
  }, [conversations.data]);
  const projects = projectList.data?.items ?? [];
  const visibleProjects: WorkspaceProjectDto[] = [
    ...projects,
    ...items.filter((item) => item.title.startsWith(PROJECT_TITLE_PREFIX) && !projects.some((project) => project.conversation_ids.includes(item.id)))
      .map((item) => ({ id: `legacy:${item.id}`, name: legacyProjects.find((project) => project.conversationId === item.id)?.name ?? item.title.slice(PROJECT_TITLE_PREFIX.length),
        folder: legacyProjects.find((project) => project.conversationId === item.id)?.folder ?? "", conversation_ids: [item.id] })),
  ];
  const projectConversationIds = new Set(visibleProjects.flatMap((project) => project.conversation_ids));
  const filtered = items.filter((item) => !projectConversationIds.has(item.id) && item.title.toLocaleLowerCase().includes(filter.toLocaleLowerCase()));

  const create = useMutation({
    mutationFn: () => api.createConversation({}),
    onSuccess: (created) => {
      setActiveProjectId(null);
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
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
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

  const discardProjectFolder = async (): Promise<void> => {
    if (projectFolder === null) return;
    await api.discardProjectFolder(projectFolder.selection_id);
    setProjectFolder(null);
  };

  const closeProject = async (): Promise<void> => {
    if (projectBusy) return;
    setProjectBusy(true); setProjectError("");
    try {
      await discardProjectFolder();
      setProjectOpen(false);
    } catch (error) {
      setProjectError(`无法取消项目：${errorMessage(error)}`);
    } finally { setProjectBusy(false); }
  };

  const pickProjectFolder = async (): Promise<void> => {
    if (projectBusy || projectFolder !== null) return;
    setProjectBusy(true); setProjectError("");
    try {
      const selected = await api.selectProjectFolder();
      setProjectFolder(selected);
      setProjectName((current) => projectNameEdited.current && current.trim() ? current : selected.display_name.slice(0, 200));
    } catch (error) {
      setProjectError(`文件夹未添加：${errorMessage(error)}`);
    } finally { setProjectBusy(false); }
  };

  const openEditProject = async (project: WorkspaceProjectDto): Promise<void> => {
    setProjectBusy(true); setProjectError("");
    try {
      const detail = await api.projectDetail(project.id);
      setEditing(detail); setProjectName(detail.name); setProjectFolder(null);
      projectNameEdited.current = true;
      setProjectOpen(true);
    } catch (error) {
      setProjectError(errorMessage(error));
    } finally { setProjectBusy(false); }
  };

  const saveProject = async (): Promise<void> => {
    const name = projectName.trim();
    const selected = projectFolder;
    if (!name || projectBusy) return;
    if (selected === null && !editing?.source_path) { setProjectError("请先添加源文件夹"); return; }
    setProjectBusy(true); setProjectError("");
    try {
      if (editing !== null) {
        await api.editProject(editing.id, { name, expected_revision: editing.revision,
          ...(selected === null ? {} : { selection_id: selected.selection_id }) });
        setProjectFolder(null); setProjectOpen(false); setEditing(null);
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: ["projects"] }),
          queryClient.invalidateQueries({ queryKey: ["conversation"] }),
          queryClient.invalidateQueries({ queryKey: ["conversations"] }),
        ]);
        return;
      }
      if (selected === null) return;
      const project = await api.createProject({ name, selection_id: selected.selection_id });
      queryClient.setQueryData<{ items: WorkspaceProjectDto[] }>(["projects"], (current) => ({ items: [...(current?.items ?? []), project] }));
      setActiveProjectId(project.id);
      selectConversation(null);
      setPage("workspace");
      setProjectFolder(null);
      setProjectOpen(false);
      onNavigate?.();
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
    } catch (error) {
      setProjectError(`项目未保存：${errorMessage(error)}`);
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
    } finally { setProjectBusy(false); }
  };

  const createProjectChat = useMutation({
    mutationFn: async (project: WorkspaceProjectDto) => {
      const created = await api.createProjectConversation(project.id);
      const detail = await api.getConversation(created.conversation.id);
      composerController.hydrate(detail);
      return { project, conversationId: detail.id };
    },
    onSuccess: ({ project, conversationId }) => {
      setActiveProjectId(project.id);
      selectConversation(conversationId); setPage("workspace"); onNavigate?.();
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    },
  });

  return (
    <aside className="wb-sidebar" aria-label="工作区导航">
      <div className="wb-sidebar-head">
        <div className="wb-brand"><Activity aria-hidden /><span>LV Agent<small>WORKBENCH</small></span></div>
        {onClose !== undefined && (
          <Button variant="ghost" className="wb-sidebar-toggle" aria-label="收起侧栏" title="收起侧栏" onClick={onClose}>
            <PanelLeftClose size={16} aria-hidden />
          </Button>
        )}
      </div>
      <Button variant="primary" className="wb-new-chat" busy={create.isPending} disabled={settingsGuard} aria-label="新对话" onClick={() => { if (!settingsGuard) create.mutate(); }}><Plus size={16} aria-hidden />新对话</Button>
      <button type="button" className="wb-search-trigger" aria-expanded={searchOpen} onClick={() => { setSearchOpen(!searchOpen); if (!searchOpen) window.setTimeout(() => searchRef.current?.focus(), 0); }}><Search size={16} aria-hidden />搜索会话<ChevronDown size={14} aria-hidden /></button>
      {searchOpen && <div className="wb-sidebar-search">
        <Search size={13} aria-hidden />
        <input ref={searchRef} type="search" aria-label="筛选已加载会话" title="搜索已加载的会话" value={filter} placeholder="搜索会话…" onChange={(event) => setFilter(event.target.value)} />
        <button type="button" aria-label={filter ? "清空会话筛选" : "关闭搜索"} onClick={() => {
          if (filter) { setFilter(""); searchRef.current?.focus(); }
          else setSearchOpen(false);
        }}><X size={13} aria-hidden /></button>
      </div>}
      <nav className="wb-sidebar-list" aria-label="会话">
        {conversations.isLoading && <p className="wb-hint">加载中…</p>}
        {conversations.isError && (
          <p className="wb-error-text" role="alert">会话列表加载失败。<Button onClick={() => { void conversations.refetch(); }}>重试</Button></p>
        )}
        <div className="wb-sidebar-section-head"><button type="button" aria-expanded={projectsExpanded} onClick={() => setProjectsExpanded(!projectsExpanded)}>项目 <ChevronDown size={12} aria-hidden /></button>
          <button type="button" aria-label="创建项目" disabled={settingsGuard || projectBusy} onClick={() => { setEditing(null); projectNameEdited.current = false; setProjectName(""); setProjectFolder(null); setProjectError(""); setProjectOpen(true); }}><Plus size={13} aria-hidden /></button></div>
        {!projectOpen && projectError && <p role="alert" className="wb-error-text">{projectError}</p>}
        {projectList.isError && <p className="wb-error-text" role="alert">项目列表加载失败。<Button onClick={() => { void projectList.refetch(); }}>重试项目列表</Button></p>}
        {createProjectChat.isError && <p className="wb-error-text" role="alert">新对话创建失败：{errorMessage(createProjectChat.error)}</p>}
        {projectsExpanded && visibleProjects.map((project) => <div key={project.id} className="wb-sidebar-project">
          <div className="wb-sidebar-project-head"><button type="button" className="wb-sidebar-project-name" aria-current={activeProjectId === project.id || project.conversation_ids.includes(selectedId ?? "") ? "page" : undefined} title={project.folder || project.name} onClick={() => { setActiveProjectId(project.id); selectConversation(project.conversation_ids[0] ?? null); setPage("workspace"); onNavigate?.(); }}><Folder size={13} aria-hidden /><span>{project.name}</span></button>
            <button type="button" className="wb-sidebar-action" title="编辑项目" aria-label={`编辑项目 ${project.name}`} disabled={settingsGuard || projectBusy} onClick={() => { void openEditProject(project); }}><Settings size={13} aria-hidden /></button>
            {!project.id.startsWith("legacy:") && <button type="button" className="wb-sidebar-action" aria-label={`在${project.name}中新建对话`} disabled={settingsGuard || createProjectChat.isPending} onClick={() => createProjectChat.mutate(project)}><SquarePen size={13} aria-hidden /></button>}</div>
          {items.filter((item) => project.conversation_ids.includes(item.id)).map((item) => <SidebarItem key={item.id} item={item} mutationBlocked={settingsGuard} selected={page === "workspace" && item.id === selectedId}
            onSelect={() => { selectConversation(item.id); setPage("workspace"); onNavigate?.(); }} onDelete={() => { if (!settingsGuard) setPendingDelete(item); }} onMenu={(position) => setMenu({ item, position })} />)}
        </div>)}
        <div className="wb-sidebar-section-head"><button type="button" aria-expanded={recentExpanded} onClick={() => setRecentExpanded(!recentExpanded)}>最近 <ChevronDown size={12} aria-hidden /></button></div>
        {recentExpanded && filtered.map((item) => (
          <div key={item.id}>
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
        {conversations.hasNextPage && <Button variant="ghost" className="wb-sidebar-load" busy={conversations.isFetchingNextPage} onClick={() => { void conversations.fetchNextPage(); }}>加载更早会话</Button>}
        {filter !== "" && filtered.length === 0 && <p className="wb-hint">已加载会话中没有匹配结果。</p>}
        {items.length === 0 && <p className="wb-hint">还没有会话，点击“新对话”开始。</p>}
      </nav>
      <SidebarFooter onNavigate={onNavigate} />
      <Dialog open={projectOpen} title={editing ? "编辑项目" : "创建项目"} onClose={() => { void closeProject(); }} width={520} className="wb-project-dialog">
        <form className="wb-project-form" onSubmit={(event) => { event.preventDefault(); void saveProject(); }}>
          <label className="wb-project-name"><span className="wb-sr-only">项目名称</span><Folder size={16} aria-hidden /><input autoFocus maxLength={200} value={projectName} disabled={projectBusy} placeholder="项目名称" onChange={(event) => { projectNameEdited.current = true; setProjectName(event.target.value); }} /></label>
          <span className="wb-project-folder-label">源文件夹</span>
          <div className="wb-project-folder">
            <span>{projectFolder?.source_path ?? (editing?.source_path || "在此电脑上添加文件夹")}</span>
            {projectFolder === null
              ? <Button variant="ghost" className="wb-project-folder-action" disabled={projectBusy} onClick={() => { void pickProjectFolder(); }}><FolderPlus size={14} aria-hidden />{editing ? "更换目录" : "添加"}</Button>
              : <Button variant="ghost" className="wb-project-folder-action" disabled={projectBusy} onClick={() => { setProjectBusy(true); void discardProjectFolder().catch((error: unknown) => setProjectError(`无法移除文件夹：${errorMessage(error)}`)).finally(() => setProjectBusy(false)); }}><X size={14} aria-hidden />移除</Button>}
          </div>
          {projectError && <p role="alert" className="wb-error-text">{projectError}</p>}
          <div className="wb-project-form-actions"><Button variant="ghost" disabled={projectBusy} onClick={() => { void closeProject(); }}>取消</Button><Button type="submit" variant="primary" busy={projectBusy} disabled={!projectName.trim() || (!editing?.source_path && projectFolder === null)}>{editing ? "保存项目" : "创建项目"}</Button></div>
        </form>
      </Dialog>
      {menu !== null && <ContextMenu position={menu.position} onClose={() => setMenu(null)}
        onRename={() => {
          rename.reset(); setTitle(menu.item.title); setRenaming(menu.item); setMenu(null);
        }}
        onDelete={() => { if (!settingsGuard) setPendingDelete(menu.item); setMenu(null); }} />}
      <Dialog open={renaming !== null} title="重命名会话" onClose={() => { if (!rename.isPending) setRenaming(null); }}
        width={400} className="wb-rename-dialog" footer={<>
          <Button disabled={rename.isPending} onClick={() => setRenaming(null)}>取消</Button>
          <Button form={renameFormId} type="submit" variant="primary" disabled={!title.trim()} busy={rename.isPending}>保存名称</Button>
        </>}>
        <form id={renameFormId} onSubmit={(event) => {
          event.preventDefault();
          if (renaming !== null && title.trim() !== "" && !rename.isPending) rename.mutate(renaming);
        }}>
          <label className="wb-rename-field">会话名称
            <input className="wb-input" value={title} maxLength={200} disabled={rename.isPending}
              onChange={(event) => setTitle(event.target.value)} />
          </label>
          {rename.isError && <p role="alert" className="wb-error-text">重命名失败：{errorMessage(rename.error)}</p>}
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
        className="wb-settings-link"
        aria-label="设置"
        title={compact ? "设置" : undefined}
        aria-current={page === "settings" ? "page" : undefined}
        onClick={() => {
          setPage("settings");
          onNavigate?.();
        }}
      >
        <Settings size={13} aria-hidden />
        {!compact && <span>设置</span>}
      </Button>
    </nav>
  );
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
      <button type="button" className="wb-sidebar-select" onClick={onSelect} title={item.title} aria-current={selected || undefined}>
        <MessageSquare size={13} className="wb-sidebar-conversation-icon" aria-hidden />
        <span className="wb-sidebar-title">{item.title.startsWith(PROJECT_TITLE_PREFIX) ? item.title.slice(PROJECT_TITLE_PREFIX.length) : item.title}</span>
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
      <button type="button" className="wb-sidebar-action" title="会话操作" aria-label={"会话操作 ".concat(item.title)} aria-haspopup="menu" onClick={(event) => {
        const rect = event.currentTarget.getBoundingClientRect(); onMenu({ x: rect.left, y: rect.bottom });
      }}>
        <MoreHorizontal size={14} aria-hidden />
      </button>
      <button
        type="button"
        className="wb-sidebar-action wb-sidebar-delete"
        title="删除会话"
        aria-label={"删除会话 ".concat(item.title)}
        onClick={onDelete}
        disabled={item.deleted || mutationBlocked}
      >
        <Trash2 size={14} aria-hidden />
      </button>
    </div>
  );
}
