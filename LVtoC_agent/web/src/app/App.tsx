/**
 * 应用装配（§9.1）：bootstrap 门槛 → 认证锁定 / 工作台三栏。
 * 主题/密度写入 documentElement；右栏键盘/指针两种调宽；窄屏侧栏抽屉。
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { PanelLeft, PanelRight, Settings as SettingsIcon } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "../components/Button";
import { PaneSeparator } from "../components/PaneSeparator";
import { ApprovalsPanel } from "../features/approvals/ApprovalsPanel";
import { ArtifactsPanel } from "../features/artifacts/ArtifactsPanel";
import { SettingsDialog } from "../features/settings/SettingsDialog";
import { Sidebar } from "../features/sidebar/Sidebar";
import { useRunsStore } from "../stores/runs";
import { useSessionStore } from "../stores/session";
import { useUiStore } from "../stores/ui";
import { AuthLocked } from "./AuthLocked";
import { ConversationView } from "./ConversationView";
import type { JSX } from "react";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 5_000 },
  },
});

export function App(): JSX.Element {
  const phase = useSessionStore((state) => state.phase);
  const bootstrap = useSessionStore((state) => state.bootstrap);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  if (phase === "boot") {
    return <div className="wb-boot">正在启动工作台…</div>;
  }
  if (phase === "locked") {
    return <AuthLocked />;
  }
  return (
    <QueryClientProvider client={queryClient}>
      <Workbench />
    </QueryClientProvider>
  );
}

function Workbench(): JSX.Element {
  const theme = useUiStore((state) => state.theme);
  const density = useUiStore((state) => state.density);
  const rightPaneOpen = useUiStore((state) => state.rightPaneOpen);
  const rightPaneWidth = useUiStore((state) => state.rightPaneWidth);
  const toggleRightPane = useUiStore((state) => state.toggleRightPane);
  const setRightPaneWidth = useUiStore((state) => state.setRightPaneWidth);
  const selectedConversationId = useUiStore((state) => state.selectedConversationId);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(true);

  useEffect(() => {
    const root = document.documentElement;
    root.dataset.theme = theme;
    root.dataset.density = density;
  }, [theme, density]);

  const activeRequestId = useRunsStore((state) =>
    selectedConversationId === null
      ? null
      : (state.activeByConversation[selectedConversationId] ?? null),
  );
  const tail = useRunsStore((state) =>
    activeRequestId === null ? undefined : state.tails[activeRequestId],
  );

  // 指针拖拽调宽：按下时记录起点，move 期间换算宽度
  const dragRef = useRef({ dragging: false, startX: 0, startWidth: rightPaneWidth });
  const onResizeStart = useCallback((clientX: number) => {
    dragRef.current = {
      dragging: true,
      startX: clientX,
      startWidth: rightPaneWidth,
    };
  }, [rightPaneWidth]);

  useEffect(() => {
    const onMove = (event: MouseEvent) => {
      if (!dragRef.current.dragging) {
        return;
      }
      setRightPaneWidth(
        dragRef.current.startWidth - (event.clientX - dragRef.current.startX),
      );
    };
    const onUp = () => {
      dragRef.current.dragging = false;
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, [setRightPaneWidth]);

  return (
    <div
      className="wb-app"
      data-right-pane={rightPaneOpen ? "open" : "closed"}
      data-sidebar={sidebarOpen ? "open" : "closed"}
      style={{ "--wb-right-width": `${rightPaneWidth}px` } as React.CSSProperties}
    >
      {sidebarOpen ? (
        <Sidebar onClose={() => { setSidebarOpen(false); }} />
      ) : (
        <div className="wb-sidebar-collapsed">
          <Button variant="ghost" aria-label="展开侧栏" onClick={() => { setSidebarOpen(true); }}>
            <PanelLeft size={16} aria-hidden />
          </Button>
        </div>
      )}

      {selectedConversationId === null ? (
        <div className="wb-main wb-main-empty">
          <header className="wb-main-header">
            <h1 className="wb-main-title">LV Agent 工作台</h1>
          </header>
          <div className="wb-main-body">
            <p className="wb-transcript-empty">从左侧选择或新建一个会话开始。</p>
          </div>
        </div>
      ) : (
        <ConversationView conversationId={selectedConversationId} />
      )}

      {rightPaneOpen && (
        <PaneSeparator
          width={rightPaneWidth}
          min={280}
          max={560}
          setWidth={setRightPaneWidth}
          onResizeStart={onResizeStart}
          label="调整右栏宽度"
        />
      )}

      {rightPaneOpen && (
        <aside className="wb-right-pane" aria-label="详情面板">
          <div className="wb-right-pane-head">
            <h2>详情</h2>
            <Button variant="ghost" aria-label="收起右栏" onClick={() => { toggleRightPane(false); }}>
              <PanelRight size={16} aria-hidden />
            </Button>
          </div>
          <div className="wb-right-pane-body">
            <ApprovalsPanel
              conversationId={selectedConversationId}
              requestId={activeRequestId}
              hasPending={tail?.projection.pending_approval != null}
            />
            <ArtifactsPanel
              conversationId={selectedConversationId}
              requestId={activeRequestId}
              artifactIds={tail?.projection.artifact_ids ?? []}
            />
          </div>
        </aside>
      )}

      <div className="wb-floating-actions">
        <Button
          variant="ghost"
          aria-label="打开设置"
          onClick={() => { setSettingsOpen(true); }}
        >
          <SettingsIcon size={16} aria-hidden />
        </Button>
        <Button
          variant="ghost"
          aria-label={rightPaneOpen ? "收起详情面板" : "展开详情面板"}
          aria-expanded={rightPaneOpen}
          onClick={() => { toggleRightPane(); }}
        >
          <PanelRight size={16} aria-hidden />
        </Button>
      </div>

      <SettingsDialog
        open={settingsOpen}
        onClose={() => { setSettingsOpen(false); }}
      />
    </div>
  );
}
