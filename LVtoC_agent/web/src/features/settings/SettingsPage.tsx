import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import type { JSX } from "react";
import { Button } from "../../components/Button";
import { isChatSettings, type ChatSettingsFields, type ChatSettingsSnapshotDto, type SettingsEffort, type SettingsProtocol } from "../../contracts/api";
import { useUiStore, type ThemeMode } from "../../stores/ui";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { ApiError } from "../../transport/http";
import "../../styles/settings.css";

type Section = "appearance" | "chat";
const SECTIONS: Array<{ id: Section; label: string }> = [
  { id: "appearance", label: "外观" }, { id: "chat", label: "模型与连接" },
];

function chatFields(snapshot: ChatSettingsSnapshotDto): ChatSettingsFields {
  const fields = snapshot.fields;
  return {
    provider: fields["provider"] as ChatSettingsFields["provider"], model: String(fields["model"] ?? ""),
    base_url: String(fields["base_url"] ?? ""), protocol: fields["protocol"] as SettingsProtocol,
    reasoning_effort: fields["reasoning_effort"] as SettingsEffort,
    thinking_enabled: fields["thinking_enabled"] === true,
  };
}

export function SettingsPage(): JSX.Element {
  const [section, setSection] = useState<Section>("chat");
  const [busy, setBusy] = useState(false);
  const ui = useUiStore();
  const [guard, setLocalGuard] = useState({ dirty: false, busy: false });
  const chatGuard = useCallback((dirty: boolean, guardedBusy: boolean) => setLocalGuard({ dirty, busy: guardedBusy }), []);
  const setGuard = useUiStore((state) => state.setSettingsGuard);
  const dirty = guard.dirty;
  const guardedBusy = busy || guard.busy;
  useEffect(() => {
    setGuard(dirty, guardedBusy);
    const beforeUnload = (event: BeforeUnloadEvent) => { if (dirty || guardedBusy) { event.preventDefault(); event.returnValue = ""; } };
    window.addEventListener("beforeunload", beforeUnload);
    return () => { window.removeEventListener("beforeunload", beforeUnload); setGuard(false, false); };
  }, [dirty, guardedBusy, setGuard]);
  return (
    <main className="wb-main wb-settings-page" aria-label="设置中心">
      <header className="wb-settings-header">
        <div><h1>设置</h1><p className="wb-hint">外观与聊天模型</p></div>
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
          <div hidden={section !== "chat"}><ChatSettings active={section === "chat"} onBusy={setBusy} onGuard={chatGuard} /></div>
        </div>
      </div>
    </main>
  );
}

function ChatSettings({ active, onBusy, onGuard }: { active: boolean; onBusy: (busy: boolean) => void; onGuard: (dirty: boolean, busy: boolean) => void }): JSX.Element {
  const client = useQueryClient();
  const snapshot = useQuery({ queryKey: ["settings", "chat"], queryFn: ({ signal }) => api.getSettings("chat", signal) });
  // A null draft follows the cache, including a warm first mount. Once edited, the
  // captured revision and fields remain together until an explicit user action.
  const [edit, setEdit] = useState<{ fields: ChatSettingsFields; revision: number } | null>(null);
  const [custom, setCustom] = useState(false);
  const [notice, setNotice] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [refreshed, setRefreshed] = useState(false);
  const [secretBusy, setSecretBusy] = useState(false);
  const save = useMutation({
    mutationKey: ["settings-save", "chat"],
    mutationFn: (payload: { scope: "chat"; revision: number; fields: ChatSettingsFields }) =>
      api.updateSettings(payload.scope, { expected_revision: payload.revision, fields: payload.fields }),
    onSuccess: (data, payload) => {
      client.setQueryData(["settings", payload.scope], data);
      setEdit(null); setCustom(false); setRefreshed(false); setNotice("聊天配置已保存，下一次运行生效。");
    },
    onSettled: () => onBusy(false),
  });
  const discovery = useQuery({
    queryKey: ["models", snapshot.data?.revision],
    enabled: active && snapshot.data !== undefined && edit === null,
    queryFn: ({ signal }) => api.discoverModels(snapshot.data!.revision, signal),
    staleTime: 5 * 60 * 1000, retry: false,
  });
  useEffect(() => { onGuard(edit !== null, save.isPending || secretBusy || refreshing); }, [edit, save.isPending, secretBusy, refreshing, onGuard]);
  const data = snapshot.data && isChatSettings(snapshot.data) ? snapshot.data : undefined;
  if (data === undefined) return <p role={snapshot.isError ? "alert" : "status"}>
    {snapshot.isError ? `设置读取失败：${errorMessage(snapshot.error)}` : "加载聊天设置…"}
    {snapshot.isError && <Button onClick={() => { void snapshot.refetch(); }}>重试</Button>}
  </p>;
  const catalog = data.catalog;
  if (catalog === null) return <p role="alert">服务未提供聊天模型目录，无法编辑配置。</p>;
  const fields = edit?.fields ?? chatFields(data);
  const provider = catalog.providers.find((item) => item.name === fields.provider);
  const sameService = fields.provider === data.fields["provider"] && fields.base_url === data.fields["base_url"] && fields.protocol === data.fields["protocol"];
  const models = sameService && discovery.data !== undefined ? discovery.data.models : catalog.models.filter((item) => item.provider === fields.provider);
  const model = models.find((item) => item.wire_id === fields.model);
  const isCustom = custom || model === undefined;
  const dirty = edit !== null;
  const busy = save.isPending || secretBusy || refreshing;
  const conflict = save.error instanceof ApiError && save.error.code === "stale_revision";
  const stale = edit !== null && edit.revision !== data.revision;
  const change = (patch: Partial<ChatSettingsFields>): void => {
    setEdit({ revision: edit?.revision ?? data.revision, fields: { ...fields, ...patch } });
    setNotice(""); setRefreshed(false);
  };
  const refresh = async (): Promise<void> => {
    setRefreshing(true); onBusy(true);
    try {
      const latest = await api.getSettings("chat");
      client.setQueryData(["settings", "chat"], latest); setRefreshed(true);
    } catch (error) { setNotice(`刷新失败：${errorMessage(error)}`); }
    finally { setRefreshing(false); onBusy(false); }
  };
  return <section aria-labelledby="settings-chat">
    <h2 id="settings-chat">模型与连接</h2>
    <p className="wb-hint">聊天配置在下一次运行生效。</p>
    <p role="status">{busy ? "正在处理…" : dirty ? "聊天配置有未保存修改" : `已保存配置 · 修订 ${data.revision}`}</p>
    <Button disabled={dirty || busy || discovery.isFetching} onClick={() => { void discovery.refetch(); }}>刷新服务商模型</Button>
    {discovery.isFetching && <p role="status">正在拉取已保存服务的模型列表…</p>}
    {(discovery.isError || discovery.data?.source === "catalog") && <p role="status">模型列表拉取不可用，已保留内置目录和自定义模型入口。</p>}
    <form onSubmit={(event) => {
      event.preventDefault();
      if (!dirty || busy || conflict || stale) return;
      onBusy(true); setNotice("");
      save.mutate({ scope: "chat", revision: edit.revision, fields: { ...fields } });
    }}>
      <fieldset disabled={busy} className="wb-settings-fields">
        <label className="wb-settings-field">服务商<select value={fields.provider} onChange={(event) => {
          const next = catalog.providers.find((item) => item.name === event.target.value);
          if (next === undefined) return;
          const nextModel = catalog.models.find((item) => item.provider === next.name && item.wire_id === next.default_model);
          setCustom(false);
          change({ provider: next.name, model: next.default_model, base_url: next.base_url,
            protocol: (next.protocols[0] ?? fields.protocol) as SettingsProtocol,
            reasoning_effort: (nextModel?.supported_efforts.includes(fields.reasoning_effort) ? fields.reasoning_effort : nextModel?.supported_efforts[0] ?? "off") as SettingsEffort,
            thinking_enabled: nextModel?.supports_thinking === true && fields.thinking_enabled });
        }}>{catalog.providers.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}</select></label>
        <label className="wb-settings-field">模型<select value={isCustom ? "__custom__" : fields.model} onChange={(event) => {
          if (event.target.value === "__custom__") { setCustom(true); change({ model: "" }); return; }
          setCustom(false);
          const next = models.find((item) => item.wire_id === event.target.value);
          change({ model: event.target.value, thinking_enabled: next?.supports_thinking === true && fields.thinking_enabled,
            reasoning_effort: (next?.supported_efforts.includes(fields.reasoning_effort) ? fields.reasoning_effort : next?.supported_efforts[0] ?? "off") as SettingsEffort });
        }}>{models.map((item) => <option key={item.wire_id} value={item.wire_id}>{item.display_name}</option>)}<option value="__custom__">自定义模型 ID</option></select></label>
        {isCustom && <label className="wb-settings-field">自定义模型 ID<input required maxLength={200} value={fields.model} onChange={(event) => change({ model: event.target.value })} /></label>}
        <label className="wb-settings-field">推理强度<select value={fields.reasoning_effort} disabled={model !== undefined && model.capabilities_known !== false && model.supported_efforts.length === 0}
          onChange={(event) => change({ reasoning_effort: event.target.value as SettingsEffort })}>
          {catalog.reasoning_efforts.map((item) => <option key={item} value={item} disabled={model !== undefined && model.capabilities_known !== false && !model.supported_efforts.includes(item)}>{item}</option>)}
        </select></label>
        <label className="wb-settings-check"><input type="checkbox" checked={fields.thinking_enabled} disabled={model !== undefined && model.capabilities_known !== false && !model.supports_thinking}
          onChange={(event) => change({ thinking_enabled: event.target.checked })} />启用 Thinking</label>
        <details className="wb-settings-advanced"><summary>高级连接设置</summary>
          <label className="wb-settings-field">服务地址（Base URL）<input type="url" required value={fields.base_url} onChange={(event) => change({ base_url: event.target.value })} /></label>
          <label className="wb-settings-field">协议<select value={fields.protocol} onChange={(event) => change({ protocol: event.target.value as SettingsProtocol })}>
            {(provider?.protocols ?? catalog.protocols).map((item) => <option key={item} value={item}>{item}</option>)}
          </select></label>
          <p className="wb-hint">仅使用官方地址或可信的本地连接；不要在地址中填写凭据。</p>
        </details>
        <Button type="submit" variant="primary" disabled={!dirty || conflict || stale || fields.model.trim() === ""} busy={save.isPending}>保存聊天配置</Button>
      </fieldset>
    </form>
    {save.isError && <p role="alert">保存失败：{errorMessage(save.error)}</p>}
    {(conflict || stale) && <div className="wb-settings-conflict" role="alert">
      <p>配置已在其他窗口更新。本地草稿已保留，请刷新最新版本，再明确选择重新应用草稿或放弃修改。</p>
      <div className="wb-settings-actions">
        <Button disabled={busy} onClick={() => { void refresh(); }}>刷新最新配置</Button>
        <Button disabled={!refreshed || busy} onClick={() => {
          if (edit !== null) setEdit({ ...edit, revision: data.revision });
          save.reset(); setRefreshed(false); setNotice("草稿已重新应用，请检查后保存。");
        }}>重新应用草稿</Button>
        <Button disabled={!refreshed || busy} onClick={() => { setEdit(null); setCustom(false); save.reset(); setRefreshed(false); }}>放弃草稿</Button>
      </div>
    </div>}
    {notice !== "" && <p role="status">{notice}</p>}
    {active && <details className="wb-settings-advanced"><summary>API 密钥 {data.has_secret ? "· 已配置" : "· 未配置"}</summary>
      <SecretSettings key={`${data.revision}:${fields.provider}:${fields.base_url}:${fields.protocol}`} snapshot={data}
        blocked={dirty || busy || stale || conflict} onBusy={(value) => { setSecretBusy(value); onBusy(value); }} />
    </details>}
  </section>;
}

function SecretSettings({ snapshot, blocked, onBusy }: { snapshot: ChatSettingsSnapshotDto; blocked: boolean; onBusy: (busy: boolean) => void }): JSX.Element {
  const client = useQueryClient();
  const [value, setValue] = useState("");
  const [notice, setNotice] = useState("");
  // Deliberately not a React Query mutation: no secret ever enters mutation
  // variables, mutation cache, query data or persisted browser preferences.
  const submit = async (remove: boolean): Promise<void> => {
    if (blocked) return;
    onBusy(true); setNotice("");
    try {
      if (remove) await api.clearSettingsSecret("chat", undefined, snapshot.revision);
      else await api.setSettingsSecret("chat", { value, expected_revision: snapshot.revision });
      setValue(""); setNotice(remove ? "密钥已清除" : "密钥已保存");
      await client.invalidateQueries({ queryKey: ["settings", "chat"] });
      await client.invalidateQueries({ queryKey: ["models"] });
    } catch (error) {
      // Do not render an arbitrary server message next to a secret input.
      setNotice(error instanceof ApiError && error.code === "stale_revision" ? "服务配置已变更，密钥未写入。请刷新配置后重试。" : "密钥操作失败，请稍后重试。");
      if (error instanceof ApiError && error.code === "stale_revision") {
        setValue(""); await client.invalidateQueries({ queryKey: ["settings", "chat"] });
      }
    } finally { onBusy(false); }
  };
  return <section className="wb-settings-secret" aria-label="聊天密钥">
    <h3>API 密钥</h3>
    <p className="wb-hint">只写不读，按已保存的服务商与地址隔离。{snapshot.has_secret ? "当前服务已配置密钥。" : "当前服务未配置密钥。"}</p>
    {!snapshot.capabilities["secret_write"] ? <p>当前部署不支持写入聊天密钥。</p> : <>
      {blocked && <p className="wb-hint">请先保存聊天配置，再设置该服务的密钥。</p>}
      <label className="wb-settings-field">新 API 密钥<input type="password" autoComplete="new-password" value={value} disabled={blocked} onChange={(event) => setValue(event.target.value)} /></label>
      <div className="wb-settings-actions"><Button disabled={blocked || value.trim() === ""} onClick={() => { void submit(false); }}>保存密钥</Button>
        <Button variant="danger" disabled={blocked || !snapshot.has_secret} onClick={() => { void submit(true); }}>清除密钥</Button></div>
    </>}
    {notice !== "" && <p role="status">{notice}</p>}
  </section>;
}
