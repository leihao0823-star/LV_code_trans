/**
 * 设置对话框（§7.2 末段/§9.2）：chat / conversion 两个 scope 分页。
 * 字段编辑走 PATCH + expected_revision；secret write-only：
 * - capabilities.secret_write=false（conversion DPAPI 适配完成前）→
 *   隐藏写入 UI 并如实说明，不假装可写；
 * - 环境变量来源字段只读展示（服务端拒绝写入）；
 * - 提交成功后清空 secret 输入框，仅显示 has_secret 状态。
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Eye, EyeOff, KeyRound } from "lucide-react";
import { useState } from "react";
import { Button } from "../../components/Button";
import { Dialog } from "../../components/Dialog";
import type { SettingsSnapshotDto } from "../../contracts/api";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { useUiStore, type ThemeMode } from "../../stores/ui";
import type { JSX } from "react";

const SCOPES = ["chat", "conversion"] as const;
type Scope = (typeof SCOPES)[number];

interface SettingsDialogProps {
  open: boolean;
  onClose: () => void;
}

export function SettingsDialog({ open, onClose }: SettingsDialogProps): JSX.Element {
  const [scope, setScope] = useState<Scope>("chat");
  const [secretInput, setSecretInput] = useState("");
  const [secretVisible, setSecretVisible] = useState(false);
  const [savedNotice, setSavedNotice] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const theme = useUiStore((state) => state.theme);
  const density = useUiStore((state) => state.density);
  const setTheme = useUiStore((state) => state.setTheme);
  const setDensity = useUiStore((state) => state.setDensity);

  const snapshot = useQuery({
    queryKey: ["settings", scope],
    enabled: open,
    queryFn: ({ signal }) => api.getSettings(scope, signal),
  });

  // 关闭时清空一次性状态：渲染期对照上一次 open（props 调整模式）。
  const [wasOpen, setWasOpen] = useState(open);
  if (open !== wasOpen) {
    setWasOpen(open);
    if (!open) {
      setSecretInput("");
      setSecretVisible(false);
      setSavedNotice(null);
    }
  }

  const [draft, setDraft] = useState<Record<string, string>>({});
  // 快照到达时填充可编辑字段的初值：按 snapshot.data 身份对照（同一对象
  // 不重复填充，编辑中的草稿不被 refetch 覆盖——保存成功后 invalidate 产生
  // 新身份才重填）。
  const [draftSource, setDraftSource] = useState(snapshot.data);
  if (snapshot.data !== draftSource) {
    setDraftSource(snapshot.data);
    if (snapshot.data !== undefined) {
      const next: Record<string, string> = {};
      for (const [key, value] of Object.entries(snapshot.data.fields)) {
        next[key] = value === null ? "" : String(value);
      }
      setDraft(next);
    }
  }

  const save = useMutation({
    mutationFn: (payload: { revision: number }) =>
      api.updateSettings(scope, {
        expected_revision: payload.revision,
        fields: editableChanges(snapshot.data, draft),
      }),
    onSuccess: () => {
      setSavedNotice("设置已保存");
      void queryClient.invalidateQueries({ queryKey: ["settings", scope] });
    },
  });

  const writeSecret = useMutation({
    mutationFn: (value: string) => {
      if (snapshot.data === undefined) {
        throw new Error("设置尚未加载");
      }
      return api.setSettingsSecret(scope, { value, expected_revision: snapshot.data.revision });
    },
    onSuccess: () => {
      setSecretInput(""); // 成功即清空：界面只保留 has_secret 状态
      setSavedNotice("密钥已保存");
      void queryClient.invalidateQueries({ queryKey: ["settings", scope] });
    },
  });

  const clearSecret = useMutation({
    mutationFn: () => api.clearSettingsSecret(scope),
    onSuccess: () => {
      setSavedNotice("密钥已清除");
      void queryClient.invalidateQueries({ queryKey: ["settings", scope] });
    },
  });

  const data = snapshot.data;
  const secretWritable = data?.capabilities["secret_write"] === true;

  return (
    <Dialog
      open={open}
      title="设置"
      onClose={onClose}
      width={560}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            关闭
          </Button>
          <Button
            variant="primary"
            busy={save.isPending}
            disabled={data === undefined || !hasEditableChanges(data, draft)}
            onClick={() => {
              if (data !== undefined) {
                save.mutate({ revision: data.revision });
              }
            }}
          >
            保存修改
          </Button>
        </>
      }
    >
      <div className="wb-settings-tabs" role="tablist" aria-label="设置范围">
        {SCOPES.map((item) => (
          <button
            key={item}
            type="button"
            role="tab"
            aria-selected={scope === item}
            className="wb-settings-tab"
            data-active={scope === item}
            onClick={() => {
              setScope(item);
            }}
          >
            {item === "chat" ? "聊天模型" : "转换服务"}
          </button>
        ))}
      </div>

      <section className="wb-settings-section" aria-label="界面偏好">
        <h4>界面</h4>
        <div className="wb-field">
          <label htmlFor="wb-theme">主题</label>
          <select
            id="wb-theme"
            value={theme}
            onChange={(event) => {
              setTheme(event.target.value as ThemeMode);
            }}
          >
            <option value="system">跟随系统</option>
            <option value="light">浅色</option>
            <option value="dark">深色</option>
          </select>
        </div>
        <div className="wb-field">
          <label htmlFor="wb-density">密度</label>
          <select
            id="wb-density"
            value={density}
            onChange={(event) => {
              setDensity(event.target.value as "comfortable" | "compact");
            }}
          >
            <option value="comfortable">舒适</option>
            <option value="compact">紧凑</option>
          </select>
        </div>
      </section>

      {snapshot.isLoading && <p className="wb-hint">加载设置…</p>}
      {snapshot.isError && (
        <p className="wb-error-text" role="alert">
          设置读取失败：{errorMessage(snapshot.error)}
        </p>
      )}

      {data !== undefined && (
        <>
          <section className="wb-settings-section" aria-label="配置字段">
            <h4>配置字段（修订 {data.revision}）</h4>
            {Object.entries(data.fields).map(([key, value]) => {
              const source = provenanceOf(data, key);
              const readOnly = source !== null;
              return (
                <div className="wb-field" key={key}>
                  <label htmlFor={"wb-field-".concat(key)}>
                    {key}
                    {readOnly && <span className="wb-hint">（{source} 提供，只读）</span>}
                  </label>
                  <input
                    id={"wb-field-".concat(key)}
                    className="wb-input"
                    value={readOnly ? valueToString(value) : (draft[key] ?? "")}
                    readOnly={readOnly}
                    disabled={readOnly}
                    onChange={(event) => {
                      setDraft((current) => ({ ...current, [key]: event.target.value }));
                    }}
                  />
                </div>
              );
            })}
          </section>

          <section className="wb-settings-section" aria-label="密钥">
            <h4>密钥</h4>
            <p className="wb-hint">
              <KeyRound size={12} aria-hidden /> 密钥只写不读：保存后界面不再显示内容。
              {data.has_secret ? "当前已配置密钥。" : "当前未配置密钥。"}
            </p>
            {!secretWritable ? (
              <p className="wb-hint">
                当前部署不支持在此写入密钥（{scope === "conversion" ? "DPAPI 适配未接入" : "服务能力关闭"}），请按既有配置方式设置。
              </p>
            ) : (
              <div className="wb-field">
                <label htmlFor="wb-secret">{data.has_secret ? "替换密钥" : "设置密钥"}</label>
                <div className="wb-secret-row">
                  <input
                    id="wb-secret"
                    className="wb-input"
                    type={secretVisible ? "text" : "password"}
                    autoComplete="off"
                    value={secretInput}
                    onChange={(event) => {
                      setSecretInput(event.target.value);
                    }}
                  />
                  <Button
                    variant="ghost"
                    aria-label={secretVisible ? "隐藏密钥" : "显示密钥"}
                    onClick={() => {
                      setSecretVisible(!secretVisible);
                    }}
                  >
                    {secretVisible ? <EyeOff size={14} aria-hidden /> : <Eye size={14} aria-hidden />}
                  </Button>
                  <Button
                    variant="primary"
                    disabled={secretInput === ""}
                    busy={writeSecret.isPending}
                    onClick={() => {
                      writeSecret.mutate(secretInput);
                    }}
                  >
                    保存密钥
                  </Button>
                  {data.has_secret && (
                    <Button
                      variant="danger"
                      busy={clearSecret.isPending}
                      onClick={() => {
                        clearSecret.mutate();
                      }}
                    >
                      清除
                    </Button>
                  )}
                </div>
              </div>
            )}
          </section>
        </>
      )}

      {savedNotice !== null && (
        <p className="wb-hint" role="status">{savedNotice}</p>
      )}
      {save.isError && (
        <p className="wb-error-text" role="alert">保存失败：{errorMessage(save.error)}</p>
      )}
      {writeSecret.isError && (
        <p className="wb-error-text" role="alert">密钥保存失败：{errorMessage(writeSecret.error)}</p>
      )}
      {clearSecret.isError && (
        <p className="wb-error-text" role="alert">密钥清除失败：{errorMessage(clearSecret.error)}</p>
      )}
    </Dialog>
  );
}

function valueToString(value: string | number | boolean | null): string {
  if (value === null) {
    return "";
  }
  return String(value);
}

function provenanceOf(data: SettingsSnapshotDto, field: string): string | null {
  for (const item of data.provenance) {
    if (item.field === field && item.source === "env") {
      return item.name;
    }
  }
  return null;
}

function editableChanges(
  snapshot: SettingsSnapshotDto | undefined,
  draft: Record<string, string>,
): Record<string, unknown> {
  if (snapshot === undefined) {
    return {};
  }
  const changes: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(snapshot.fields)) {
    const current = valueToString(value);
    const edited = draft[key];
    if (edited !== undefined && edited !== current) {
      changes[key] = typedValue(snapshot, key, edited);
    }
  }
  return changes;
}

function hasEditableChanges(
  snapshot: SettingsSnapshotDto,
  draft: Record<string, string>,
): boolean {
  return Object.keys(editableChanges(snapshot, draft)).length > 0;
}

function typedValue(
  snapshot: SettingsSnapshotDto,
  key: string,
  edited: string,
): unknown {
  const original = Object.entries(snapshot.fields).find(([field]) => field === key)?.[1];
  if (typeof original === "number" && edited.trim() !== "" && !Number.isNaN(Number(edited))) {
    return Number(edited);
  }
  if (typeof original === "boolean") {
    return edited === "true";
  }
  return edited;
}
