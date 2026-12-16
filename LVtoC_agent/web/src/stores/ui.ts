/**
 * UI 偏好 store（设计 §9.1 状态归属表）。
 *
 * 只存非敏感偏好（主题/密度/栏宽/右栏开合/当前会话选择）；token、路径、
 * 密钥永不入内。localStorage 访问全部 try/catch——隐私模式/禁用存储下
 * 退化为内存态（§9.1：浏览器存储只做便利性，不做可靠状态）。
 */

import { create } from "zustand";

export type ThemeMode = "light" | "dark" | "system";

declare global {
  interface Window {
    lvAgentAppearance?: {
      readTheme(): ThemeMode | null;
      writeTheme(theme: ThemeMode): boolean;
    };
  }
}
export type Density = "comfortable" | "compact";
export type WorkbenchPage = "workspace" | "settings";

interface UiPrefs {
  theme: ThemeMode;
  density: Density;
  rightPaneOpen: boolean;
  rightPaneWidth: number;
  selectedConversationId: string | null;
}

interface UiStore extends UiPrefs {
  page: WorkbenchPage;
  selectedRunId: string | null;
  settingsDirty: boolean;
  settingsBusy: boolean;
  pendingNavigation: { page: WorkbenchPage; conversationId?: string | null } | null;
  transcriptViews: Record<string, { top: number; pinned: boolean }>;
  rememberTranscript: (id: string, top: number, pinned: boolean) => void;
  forgetTranscript: (id: string) => void;
  setSettingsGuard: (dirty: boolean, busy: boolean) => void;
  confirmNavigation: () => void;
  dismissNavigation: () => void;
  selectRun: (id: string | null) => void;
  persistPaneWidth: () => void;
  setPage: (page: WorkbenchPage) => void;
  setTheme: (theme: ThemeMode) => void;
  setDensity: (density: Density) => void;
  toggleRightPane: (open?: boolean) => void;
  setRightPaneWidth: (width: number) => void;
  selectConversation: (id: string | null) => void;
}

const STORAGE_KEY = "wb.ui.prefs.v1";

function loadPrefs(): Partial<UiPrefs> {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw === null) {
      return {};
    }
    const parsed = JSON.parse(raw) as unknown;
    if (typeof parsed !== "object" || parsed === null) {
      return {};
    }
    const record = parsed as Record<string, unknown>;
    const prefs: Partial<UiPrefs> = {};
    if (
      record["theme"] === "light" ||
      record["theme"] === "dark" ||
      record["theme"] === "system"
    ) {
      prefs.theme = record["theme"];
    }
    if (record["density"] === "comfortable" || record["density"] === "compact") {
      prefs.density = record["density"];
    }
    if (typeof record["rightPaneOpen"] === "boolean") {
      prefs.rightPaneOpen = record["rightPaneOpen"];
    }
    if (typeof record["rightPaneWidth"] === "number") {
      prefs.rightPaneWidth = record["rightPaneWidth"];
    }
    if (typeof record["selectedConversationId"] === "string") {
      prefs.selectedConversationId = record["selectedConversationId"];
    }
    return prefs;
  } catch {
    return {};
  }
}

function savePrefs(prefs: UiPrefs): void {
  try {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        theme: prefs.theme,
        density: prefs.density,
        rightPaneOpen: prefs.rightPaneOpen,
        rightPaneWidth: prefs.rightPaneWidth,
        selectedConversationId: prefs.selectedConversationId,
      }),
    );
  } catch {
    // 存储不可用：内存态即可
  }
}

const defaults: UiPrefs = {
  theme: "system",
  density: "comfortable",
  rightPaneOpen: window.innerWidth >= 1240,
  rightPaneWidth: 304,
  selectedConversationId: null,
};

export const useUiStore = create<UiStore>((set, get) => {
  const initial: UiPrefs = { ...defaults, ...loadPrefs() };
  const desktopTheme = window.lvAgentAppearance?.readTheme();
  if (desktopTheme) initial.theme = desktopTheme;
  savePrefs(initial);
  return {
    ...initial,
    // 页面导航只保留在内存，重开工作台仍进入会话。
    page: "workspace",
    selectedRunId: null,
    settingsDirty: false,
    settingsBusy: false,
    pendingNavigation: null,
    transcriptViews: {},
    rememberTranscript: (id, top, pinned) => {
      // Presentation-only, bounded and never persisted to browser storage.
      const entries = Object.entries(get().transcriptViews).filter(([key]) => key !== id).slice(-63);
      set({ transcriptViews: { ...Object.fromEntries(entries), [id]: { top, pinned } } });
    },
    forgetTranscript: (id) => {
      const remaining = { ...get().transcriptViews };
      delete remaining[id];
      set({ transcriptViews: remaining });
    },
    setSettingsGuard: (settingsDirty, settingsBusy) => set({ settingsDirty, settingsBusy }),
    dismissNavigation: () => set({ pendingNavigation: null }),
    confirmNavigation: () => {
      const pending = get().pendingNavigation;
      if (!pending || get().settingsBusy) return;
      set({ page: pending.page, ...(pending.conversationId !== undefined ? { selectedConversationId: pending.conversationId, selectedRunId: null } : {}),
        pendingNavigation: null, settingsDirty: false });
      savePrefs(get());
    },
    selectRun: (id) => { set({ selectedRunId: id, rightPaneOpen: true }); },
    persistPaneWidth: () => { savePrefs({ ...get() }); },
    setPage: (page) => {
      if (get().page === "settings" && page !== "settings") {
        if (get().settingsBusy) return;
        if (get().settingsDirty) { set({ pendingNavigation: { ...get().pendingNavigation, page } }); return; }
      }
      set({ page });
    },
    setTheme: (theme) => {
      set({ theme });
      savePrefs({ ...get(), theme });
      window.lvAgentAppearance?.writeTheme(theme);
    },
    setDensity: (density) => {
      set({ density });
      savePrefs({ ...get(), density });
    },
    toggleRightPane: (open) => {
      set({ rightPaneOpen: open ?? !get().rightPaneOpen });
      savePrefs({ ...get() });
    },
    setRightPaneWidth: (width) => {
      set({ rightPaneWidth: clampPaneWidth(width) });
    },
    selectConversation: (id) => {
      if (get().page === "settings") {
        if (get().settingsBusy) return;
        if (get().settingsDirty) { set({ pendingNavigation: { page: "workspace", conversationId: id } }); return; }
      }
      set({ selectedConversationId: id, selectedRunId: null });
      savePrefs({ ...get() });
    },
  };
});

function clampPaneWidth(width: number): number {
  return Math.min(560, Math.max(280, Math.round(width)));
}
