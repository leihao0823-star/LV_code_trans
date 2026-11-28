import { Activity, PanelLeft } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type CSSProperties } from "react";
import { Button } from "../components/Button";
import { Drawer } from "../components/Drawer";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { PaneSeparator } from "../components/PaneSeparator";
import { SettingsRoute } from "./SettingsRoute";
import { Sidebar, SidebarFooter } from "../features/sidebar/Sidebar";
import { useRunsStore } from "../stores/runs";
import { useUiStore } from "../stores/ui";
import { ConversationView } from "./ConversationView";
import { InspectorWorkspace } from "./InspectorWorkspace";
import { useConversations } from "./queries";
import type { JSX } from "react";

export function WorkspaceShell(): JSX.Element {
  // Discovery must stay mounted when navigation collapses or becomes a closed drawer.
  useConversations();
  const theme = useUiStore((state) => state.theme);
  const density = useUiStore((state) => state.density);
  const rightOpen = useUiStore((state) => state.rightPaneOpen);
  const rightWidth = useUiStore((state) => state.rightPaneWidth);
  const toggleRight = useUiStore((state) => state.toggleRightPane);
  const setWidth = useUiStore((state) => state.setRightPaneWidth);
  const persistWidth = useUiStore((state) => state.persistPaneWidth);
  const conversationId = useUiStore((state) => state.selectedConversationId);
  const selectedRunId = useUiStore((state) => state.selectedRunId);
  const page = useUiStore((state) => state.page);
  const pendingNavigation = useUiStore((state) => state.pendingNavigation);
  const dismissNavigation = useUiStore((state) => state.dismissNavigation);
  const confirmNavigation = useUiStore((state) => state.confirmNavigation);
  const [width, setViewportWidth] = useState(window.innerWidth);
  const [sidebarWanted, setSidebarWanted] = useState(true);
  const [navigationDrawer, setNavigationDrawer] = useState(false);
  const showRight = page === "workspace" && rightOpen && conversationId !== null;
  const detailDrawer = width < rightWidth + 52 + 640 + 5;
  const sidebarInline = sidebarWanted && width >= 260 + 640 + (showRight && !detailDrawer ? rightWidth + 5 : 0);
  const activeRequestId = useRunsStore((state) => conversationId === null ? null : state.activeByConversation[conversationId] ?? null);
  const inspectId = selectedRunId ?? activeRequestId;
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.dataset.density = density;
  }, [theme, density]);
  useEffect(() => {
    const resize = () => {
      setViewportWidth(window.innerWidth);
      const inlineDetail = showRight && window.innerWidth >= rightWidth + 52 + 640 + 5;
      if (sidebarWanted && window.innerWidth >= 260 + 640 + (inlineDetail ? rightWidth + 5 : 0)) {
        setNavigationDrawer(false);
      }
    };
    window.addEventListener("resize", resize);
    return () => window.removeEventListener("resize", resize);
  }, [sidebarWanted, showRight, rightWidth]);
  const drag = useRef({ active: false, x: 0, width: rightWidth });
  const startResize = useCallback((x: number) => { drag.current = { active: true, x, width: rightWidth }; }, [rightWidth]);
  useEffect(() => {
    const move = (event: PointerEvent) => { if (drag.current.active) setWidth(drag.current.width - event.clientX + drag.current.x); };
    const end = () => { if (drag.current.active) { drag.current.active = false; persistWidth(); } };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
    return () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", end); window.removeEventListener("pointercancel", end); };
  }, [setWidth, persistWidth]);
  const closeDetail = () => toggleRight(false);
  const inspector = <InspectorWorkspace key={`${conversationId}:${inspectId}`} conversationId={conversationId} requestId={inspectId} activeRequestId={activeRequestId} onClose={closeDetail} />;
  return <div className="wb-app" data-page={page} data-sidebar={sidebarInline ? "open" : "closed"}
    data-right-pane={showRight && !detailDrawer ? "open" : "closed"} style={{ "--wb-right-width": `${rightWidth}px` } as CSSProperties}>
    {sidebarInline ? <Sidebar onClose={() => setSidebarWanted(false)} /> : <aside className="wb-sidebar-collapsed" aria-label="侧栏导航">
      <Button variant="ghost" aria-label="展开侧栏" onClick={() => {
        if (width >= 260 + 640 + (showRight && !detailDrawer ? rightWidth + 5 : 0)) setSidebarWanted(true);
        else { toggleRight(false); setNavigationDrawer(true); }
      }}><PanelLeft size={18} aria-hidden /></Button>
      <SidebarFooter compact />
    </aside>}
    {page === "settings" ? <SettingsRoute /> : <div className="wb-workspace">
      {conversationId ? <ConversationView key={conversationId} conversationId={conversationId} /> : <main className="wb-main wb-main-empty">
        <header className="wb-main-header"><h1 className="wb-main-title">LV Agent 工作台</h1></header>
        <div className="wb-empty-state"><Activity className="wb-empty-symbol" aria-hidden /><h2>从一个 VI 或一个问题开始</h2><p>点击“新对话”，再选择附件或输入你的需求。</p><p className="wb-hint">例如：解析这个 VI 的数据流，或将算法转换为 Python。</p></div>
      </main>}
    </div>}
    {showRight && !detailDrawer && <><PaneSeparator width={rightWidth} min={280} max={560}
      setWidth={(value) => { setWidth(value); persistWidth(); }} onResizeStart={startResize} label="调整右栏宽度" />{inspector}</>}
    {navigationDrawer && !sidebarInline && <Drawer side="left" title="会话导航" onClose={() => setNavigationDrawer(false)}>
      <Sidebar onClose={() => setNavigationDrawer(false)} onNavigate={() => setNavigationDrawer(false)} />
    </Drawer>}
    {showRight && detailDrawer && !navigationDrawer && <Drawer side="right" title="检查工作区" onClose={closeDetail}>{inspector}</Drawer>}
    <ConfirmDialog open={pendingNavigation !== null} title="离开未保存的设置？" body="设置有未保存修改。离开将放弃本地编辑，不会改变已保存配置。" confirmLabel="放弃修改并离开" onConfirm={confirmNavigation} onCancel={dismissNavigation} />
  </div>;
}
