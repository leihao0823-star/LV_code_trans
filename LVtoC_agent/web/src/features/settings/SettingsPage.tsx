import { useCallback, useEffect, useState } from "react";
import type { JSX } from "react";
import { Button } from "../../components/Button";
import { ConnectionSettings } from "./ConnectionSettings";
import { StorageSettings } from "./StorageSettings";
import { useUiStore, type ThemeMode } from "../../stores/ui";
import "../../styles/settings.css";

type Section = "appearance" | "chat" | "storage";
const SECTIONS: Array<{ id: Section; label: string }> = [
  { id: "appearance", label: "外观" }, { id: "chat", label: "模型与连接" },
  { id: "storage", label: "存储与缓存" },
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
  return (
    <main className="wb-main wb-settings-page" aria-label="设置中心">
      <header className="wb-settings-header">
        <div><h1>设置</h1><p className="wb-hint">外观、聊天模型与存储</p></div>
        <Button disabled={guardedBusy} onClick={() => ui.setPage("workspace")}>返回工作区</Button>
      </header>
      <div className="wb-settings-body">
        <nav className="wb-settings-nav" aria-label="设置分类">
          {SECTIONS.map(({ id, label }) => <button type="button" key={id} disabled={guardedBusy}
            aria-current={section === id ? "page" : undefined} onClick={() => setSection(id)}>{label}</button>)}
        </nav>
        <div className="wb-settings-content">
          {section === "appearance" && <section aria-labelledby="settings-appearance">
            <h2 id="settings-appearance">外观</h2><p className="wb-hint">仅保存在当前浏览器，不影响模型配置。</p>
            <label className="wb-settings-field">主题<select value={ui.theme} onChange={(event) => ui.setTheme(event.target.value as ThemeMode)}>
              <option value="system">跟随系统</option><option value="light">浅色</option><option value="dark">深色</option>
            </select></label>
            <label className="wb-settings-field">密度<select value={ui.density} onChange={(event) => ui.setDensity(event.target.value as "comfortable" | "compact")}>
              <option value="comfortable">舒适</option><option value="compact">紧凑</option>
            </select></label>
          </section>}
          <div hidden={section !== "chat"}><ConnectionSettings active={section === "chat"} onBusy={setBusy} onGuard={chatGuard} /></div>
          <div hidden={section !== "storage"}><StorageSettings active={section === "storage"} onGuard={updateStorageGuard} /></div>
        </div>
      </div>
    </main>
  );
}
