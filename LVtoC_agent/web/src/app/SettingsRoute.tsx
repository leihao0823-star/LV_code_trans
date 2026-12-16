/** Settings code is loaded only while its route is mounted; application owners stay outside. */
import { useEffect, useState, type ComponentType, type JSX } from "react";
import { WorkspaceHeader } from "../components/WorkspaceHeader";
import { Button } from "../components/Button";
import { useUiStore } from "../stores/ui";

type SettingsModule = { SettingsPage: ComponentType };
const loadSettingsPage = (): Promise<SettingsModule> => import("../features/settings/SettingsPage");

export function SettingsRoute({ loadPage = loadSettingsPage }: {
  loadPage?: () => Promise<SettingsModule>;
}): JSX.Element {
  const [Page, setPage] = useState<ComponentType | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const setPageRoute = useUiStore((state) => state.setPage);
  useEffect(() => {
    let active = true;
    void loadPage().then(
      (module) => { if (active) setPage(() => module.SettingsPage); },
      () => { if (active) setFailed(true); },
    );
    return () => { active = false; };
  }, [loadPage, attempt]);
  if (Page !== null) return <Page />;
  return <main className="wb-main" aria-label="设置中心">
    <WorkspaceHeader title="设置">
      <Button onClick={() => setPageRoute("workspace")}>返回工作区</Button>
    </WorkspaceHeader>
    <div className="wb-main-loading">
      <p role={failed ? "alert" : "status"}>{failed ? "设置页面加载失败，请重试或返回工作区。" : "正在加载设置…"}</p>
      {failed && <Button onClick={() => { setFailed(false); setAttempt((value) => value + 1); }}>重试加载设置</Button>}
    </div>
  </main>;
}
