/** Bootstrap boundary and authenticated application owners. */
import { Activity } from "lucide-react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect, useLayoutEffect } from "react";
import { useSessionStore } from "../stores/session";
import { useRunsStore } from "../stores/runs";
import { useUiStore } from "../stores/ui";
import { composerController } from "../features/composer/ComposerController";
import { AuthLocked } from "./AuthLocked";
import { RunRuntime } from "./runtime/RunRuntime";
import { WorkspaceShell } from "./WorkspaceShell";
import type { JSX } from "react";

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 5_000 } },
});

export function App(): JSX.Element {
  const theme = useUiStore((state) => state.theme);
  const density = useUiStore((state) => state.density);
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.dataset.density = density;
  }, [theme, density]);
  const phase = useSessionStore((state) => state.phase);
  const bootstrap = useSessionStore((state) => state.bootstrap);
  useEffect(() => { void bootstrap(); }, [bootstrap]);
  useEffect(() => {
    if (phase !== "locked") return;
    void queryClient.cancelQueries();
    queryClient.clear();
    composerController.reset();
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    useUiStore.setState({ transcriptViews: {}, selectedRunId: null, settingsDirty: false, settingsBusy: false, pendingNavigation: null });
  }, [phase]);
  if (phase === "boot") return <div className="wb-boot" role="status"><Activity size={32} aria-hidden />正在启动工作台…</div>;
  if (phase === "locked") return <AuthLocked />;
  return <QueryClientProvider client={queryClient}>
    <RunRuntime />
    <WorkspaceShell />
  </QueryClientProvider>;
}
