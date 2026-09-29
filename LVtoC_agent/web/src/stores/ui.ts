/**
 * UI 偏好 store（设计 §9.1 状态归属表）。
 *
 * 只存非敏感偏好（主题/密度/栏宽/右栏开合/当前会话选择）；token、路径、
 * 密钥永不入内。localStorage 访问全部 try/catch——隐私模式/禁用存储下
 * 退化为内存态（§9.1：浏览器存储只做便利性，不做可靠状态）。
 */

import { create } from "zustand";

export type ThemeMode = "light" | "dark" | "system";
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
  rightPaneOpen: false,
  rightPaneWidth: 360,
  selectedConversationId: null,
};

export const useUiStore = create<UiStore>((set, get) => {
  const initial: UiPrefs = { ...defaults, ...loadPrefs() };
  savePrefs(initial);
  return {
    ...initial,
    // 页面导航只保留在内存，重开工作台仍进入会话。
    page: "workspace",
    setPage: (page) => { set({ page }); },
    setTheme: (theme) => {
      set({ theme });
      savePrefs({ ...get(), theme });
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
      savePrefs({ ...get() });
    },
    selectConversation: (id) => {
      set({ selectedConversationId: id });
      savePrefs({ ...get() });
    },
  };
});

function clampPaneWidth(width: number): number {
  return Math.min(560, Math.max(280, Math.round(width)));
}
