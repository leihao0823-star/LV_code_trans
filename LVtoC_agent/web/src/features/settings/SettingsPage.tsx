import { useCallback, useEffect, useState } from "react";
import type { JSX } from "react";
import { ArrowLeft, Cable, HardDrive, Palette } from "lucide-react";
import { WorkspaceHeader } from "../../components/WorkspaceHeader";
import { Button } from "../../components/Button";
import { ConnectionSettings } from "./ConnectionSettings";
import { StorageSettings } from "./StorageSettings";
import { useUiStore } from "../../stores/ui";
import "../../styles/settings.css";

type Section = "appearance" | "chat" | "storage";
const icons = { appearance: Palette, chat: Cable, storage: HardDrive };
const SECTIONS: Array<{ id: Section; label: string; description: string }> = [
  { id: "appearance", label: "外观", description: "调整当前设备上的显示偏好。" }, { id: "chat", label: "模型与连接", description: "管理服务地址、凭据与可用的聊天模型。" },
  { id: "storage", label: "存储与缓存", description: "查看受管文件占用，调整空闲时的缓存回收策略。" },
];

export function SettingsPage(): JSX.Element {
  const [section, setSection] = useState<Section>("chat");
  const [busy, setBusy] = useState(false);
  const ui = useUiStore();
  const [guard, setLocalGuard] = useState({ dirty: false, busy: false });
  const [storageGuard, setStorageGuard] = useState({ dirty: false, busy: false });
  const updateStorageGuard = useCallback((dirty: boolean, guardedBusy: boolean) => setStorageGuard({ dirty, busy: guardedBusy }), []);
  const chatGuard = useCallback((dirty: boolean, guardedBusy: boolean) => setLocalGuard({ dirty, busy: guardedBusy }), []);
  const setGuard = useUiStore((state) => state.setSettingsGuard);
  const dirty = guard.dirty || storageGuard.dirty;
  const guardedBusy = busy || guard.busy || storageGuard.busy;
  useEffect(() => {
    setGuard(dirty, guardedBusy);
    const beforeUnload = (event: BeforeUnloadEvent) => { if (dirty || guardedBusy) { event.preventDefault(); event.returnValue = ""; } };
    window.addEventListener("beforeunload", beforeUnload);
    return () => { window.removeEventListener("beforeunload", beforeUnload); setGuard(false, false); };
  }, [dirty, guardedBusy, setGuard]);
  const current = SECTIONS.find((item) => item.id === section)!;
  return (
    <main className="wb-main wb-settings-page" aria-label="设置中心">
      <WorkspaceHeader title="设置中心">
        {dirty && <span className="wb-unsaved">未保存</span>}
        <Button variant="ghost" disabled={guardedBusy} onClick={() => ui.setPage("workspace")}>
          <ArrowLeft size={16} aria-hidden />返回工作区
        </Button>
      </WorkspaceHeader>
      <div className="wb-settings-scroll"><div className="wb-settings-sheet">
        <nav className="wb-settings-nav" aria-label="设置分类">
          {SECTIONS.map(({ id, label }) => {
            const Icon = icons[id];
            return <button type="button" key={id} disabled={guardedBusy}
              aria-current={section === id ? "page" : undefined} onClick={() => setSection(id)}>
              <Icon size={17} aria-hidden />{label}
            </button>;
          })}
        </nav>
        <div className="wb-settings-content">
          <header className="wb-settings-header">
            <h2>{current.label}</h2>
            <p className="wb-hint">{current.description}</p>
          </header>
          {section === "appearance" && <section aria-labelledby="settings-appearance">
            <h2 id="settings-appearance" className="wb-visually-hidden">外观偏好</h2>
            <fieldset className="wb-settings-card"><legend>主题</legend><div className="wb-theme-options">
              {([["system", "跟随系统"], ["light", "浅色"], ["dark", "深色"]] as const).map(([value, label]) =>
                <label key={value} className="wb-pref-option"><span className={`wb-theme-sample wb-theme-${value}`} aria-hidden />
                  <span><input type="radio" name="theme" checked={ui.theme === value} onChange={() => ui.setTheme(value)} />{label}</span></label>)}
            </div></fieldset>
            <fieldset className="wb-settings-card"><legend>界面密度</legend><div className="wb-connection-fields">
              {([["comfortable", "舒适"], ["compact", "紧凑"]] as const).map(([value, label]) =>
                <label key={value} className="wb-pref-option"><span><input type="radio" name="density" checked={ui.density === value} onChange={() => ui.setDensity(value)} />{label}</span></label>)}
            </div></fieldset>
          </section>}
          <div hidden={section !== "chat"}><ConnectionSettings active={section === "chat"} onBusy={setBusy} onGuard={chatGuard} /></div>
          <div hidden={section !== "storage"}><StorageSettings active={section === "storage"} onGuard={updateStorageGuard} /></div>
        </div>
      </div></div>
    </main>
  );
}
