import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type JSX } from "react";
import { Cpu, Link2, MessageSquare, Plus, RefreshCw, Settings2, Shield } from "lucide-react";
import { Button } from "../../components/Button";
import { api } from "../../transport/client";
import { ApiError } from "../../transport/http";
import type { ChatConnectionDto, ChatConnectionsDto, SettingsEffort, SettingsProtocol } from "../../contracts/api";

type Model = ChatConnectionDto["models"][number];
type Guard = (dirty: boolean, busy: boolean) => void;

function validEndpoint(value: string): boolean {
  try {
    const parsed = new URL(value);
    return ["http:", "https:"].includes(parsed.protocol) && !parsed.username && !parsed.password && !parsed.search && !parsed.hash;
  } catch { return false; }
}

export function ConnectionSettings({ active, onBusy, onGuard }: { active: boolean; onBusy: (busy: boolean) => void; onGuard: Guard }): JSX.Element {
  const client = useQueryClient();
  const list = useQuery({ queryKey: ["chat-connections"], queryFn: ({ signal }) => api.getConnections(signal), enabled: active });
  const [edit, setEdit] = useState<{ connection: ChatConnectionDto | null; snapshot: ChatConnectionsDto } | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  useEffect(() => { onGuard(edit !== null, busy); }, [edit, busy, onGuard]);
  const changedBusy = (value: boolean) => { setBusy(value); onBusy(value); };
  const saved = (data: ChatConnectionsDto) => {
    client.setQueryData(["chat-connections"], data);
    void client.invalidateQueries({ queryKey: ["settings", "chat"] });
    void client.invalidateQueries({ queryKey: ["models"] });
    setEdit(null); setNotice("配置已保存；对话中可选择已添加的模型。");
  };
  const data = list.data;
  if (!data) return <div role={list.isError ? "alert" : "status"}>
    <p>{list.isError ? "模型配置加载失败" : "加载模型配置…"}</p><Button onClick={() => { void list.refetch(); }}>重试</Button>
  </div>;
  const current = data.items.find((item) => item.id === data.active_connection_id);
  return <section aria-labelledby="settings-chat">
    <h2 id="settings-chat" className="wb-visually-hidden">模型配置</h2>
    {edit === null ? <>
      <section className="wb-settings-card wb-model-summary">
        <h3><MessageSquare size={16} aria-hidden />当前聊天模型</h3>
        {current ? <div className="wb-current-model"><Cpu aria-hidden /><div><strong>{current.models.find((model) => model.wire_id === data.active_model)?.display_name || data.active_model}</strong>
          <small>{current.name} · {current.protocol === "openai" ? "OpenAI" : "Anthropic"} 兼容</small></div><span className="wb-connection-active">聊天使用中</span></div>
          : <p className="wb-hint">尚未选择聊天模型。</p>}
      </section>
      <section className="wb-settings-card"><div className="wb-connection-heading"><h3><Link2 size={16} aria-hidden />已保存配置</h3><Button variant="primary" onClick={() => { setNotice(""); setEdit({ connection: null, snapshot: data }); }}><Plus size={14} aria-hidden />添加配置</Button></div>
        {data.items.length === 0 && <p className="wb-hint">添加配置后，可在对话中选择模型。</p>}
        {data.items.map((connection) => <section key={connection.id} className="wb-connection-card" data-active={current?.id === connection.id} aria-label={`${connection.name} 配置`}>
          <div className="wb-connection-heading"><h3><Link2 size={16} aria-hidden />{connection.name}</h3>
            <Button onClick={() => setEdit({ connection, snapshot: data })}><Settings2 size={14} aria-hidden />编辑配置</Button></div>
          <dl className="wb-connection-facts">
            <div><dt>服务地址 · {connection.protocol === "openai" ? "OpenAI" : "Anthropic"} 兼容</dt><dd><code>{connection.base_url}</code></dd></div>
            <div><dt>凭据</dt><dd><Shield size={14} aria-hidden /> {connection.has_secret ? "API Key 已保存" : "未保存 API Key"}</dd></div>
            <div><dt>可用模型 · {connection.models.length}</dt><dd className="wb-connection-tags">{connection.models.map((model) => <span key={model.wire_id} title={model.wire_id}>{model.display_name}</span>)}</dd></div>
          </dl>
          <div className="wb-connection-refresh"><Button variant="ghost" onClick={() => setEdit({ connection, snapshot: data })}><RefreshCw size={13} aria-hidden />刷新模型</Button></div>
        </section>)}
      </section>
    </> : <ConnectionEditor key={edit.connection?.id ?? "new"} connection={edit.connection} snapshot={edit.snapshot}
      stale={data.revision !== edit.snapshot.revision || data.chat_revision !== edit.snapshot.chat_revision}
      active={active} onBusy={changedBusy} onSaved={saved} onCancel={() => setEdit(null)} />}
    {notice && <p role="status">{notice}</p>}
  </section>;
}

function ConnectionEditor({ connection, snapshot, stale, active, onBusy, onSaved, onCancel }: {
  connection: ChatConnectionDto | null; snapshot: ChatConnectionsDto; stale: boolean; active: boolean;
  onBusy: (busy: boolean) => void; onSaved: (data: ChatConnectionsDto) => void; onCancel: () => void;
}): JSX.Element {
  const [name, setName] = useState(connection?.name ?? "");
  const [baseUrl, setBaseUrl] = useState(connection?.base_url ?? "");
  const [protocol, setProtocol] = useState<SettingsProtocol>(connection?.protocol ?? "openai");
  const [secret, setSecret] = useState("");
  const [clearSecret, setClearSecret] = useState(false);
  const [options, setOptions] = useState<Model[]>(connection?.models ?? []);
  const [selected, setSelected] = useState(new Set(connection?.models.map((model) => model.wire_id) ?? []));
  const [phase, setPhase] = useState<"idle" | "waiting" | "loading" | "ready" | "error">(connection ? "waiting" : "idle");
  const [fetchNotice, setFetchNotice] = useState("");
  const [retry, setRetry] = useState(0);
  const [manual, setManual] = useState("");
  const [effort, setEffort] = useState<SettingsEffort>(connection?.reasoning_effort ?? "off");
  const [thinking, setThinking] = useState(connection?.thinking_enabled ?? false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const sequence = useRef(0);
  const [wasActive, setWasActive] = useState(active);
  if (wasActive !== active) {
    setWasActive(active);
    if (!active) setSecret("");
    setPhase(active && validEndpoint(baseUrl) ? "waiting" : "idle");
  }
  const loading = active && !stale && (phase === "waiting" || phase === "loading");
  const removesActiveModel = connection?.id === snapshot.active_connection_id && !selected.has(snapshot.active_model);
  const changeEndpoint = (url: string, nextProtocol: SettingsProtocol) => {
    setBaseUrl(url); setProtocol(nextProtocol); setSecret(""); setOptions([]); setSelected(new Set());
    setPhase(validEndpoint(url) ? "waiting" : "idle"); setFetchNotice("");
  };
  useEffect(() => {
    const current = ++sequence.current;
    const controller = new AbortController();
    if (!active || stale || !validEndpoint(baseUrl)) return;
    const timer = setTimeout(() => {
      setPhase("loading");
      // Credentials stay only in component state and this direct request, never in query/mutation caches.
      void api.discoverConnection({ id: connection?.id, base_url: baseUrl, protocol,
        expected_revision: snapshot.revision, expected_chat_revision: snapshot.chat_revision,
        clear_secret: clearSecret, ...(secret ? { secret } : {}) }, controller.signal).then((result) => {
        if (current !== sequence.current || controller.signal.aborted) return;
        if (result.source !== "remote") { setPhase("error"); setFetchNotice(result.notice); return; }
        setOptions((previous) => [...new Map([...previous, ...result.models].map((model) => [model.wire_id, model])).values()]);
        setPhase("ready"); setFetchNotice(`已获取 ${result.models.length} 个模型，请勾选需要添加的模型。`);
      }).catch((cause: unknown) => {
        if (current !== sequence.current || controller.signal.aborted) return;
        setPhase("error"); setFetchNotice(cause instanceof ApiError && cause.status === 409 ? "配置已变更，请取消编辑并重新打开。" : "模型获取失败，请检查地址与密钥后重试。");
      });
    }, 600);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [active, stale, baseUrl, protocol, secret, clearSecret, retry, connection?.id, snapshot.revision, snapshot.chat_revision]);
  const submit = async (remove: boolean) => {
    if (busy || stale || (!remove && (loading || selected.size === 0 || removesActiveModel))) return;
    setBusy(true); onBusy(true); setError("");
    try {
      const result = remove && connection ? await api.deleteConnection(connection.id, snapshot.revision, snapshot.chat_revision) : await api.saveConnection({
        id: connection?.id, name, base_url: baseUrl, protocol, expected_revision: snapshot.revision,
        expected_chat_revision: snapshot.chat_revision, reasoning_effort: effort, thinking_enabled: thinking,
        models: options.filter((model) => selected.has(model.wire_id)).map(({ wire_id, display_name }) => ({ wire_id, display_name })),
        clear_secret: clearSecret, ...(secret ? { secret } : {}),
      });
      setSecret(""); onSaved(result);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) setSecret("");
      setError(cause instanceof ApiError && cause.status === 409 ? "配置已变更，未覆盖其他修改。请取消编辑并重新打开。" : "配置保存失败，请检查所选模型与连接信息后重试。");
    } finally { setBusy(false); onBusy(false); }
  };
  const toggle = (wireId: string) => setSelected((previous) => {
    const next = new Set(previous); if (next.has(wireId)) next.delete(wireId); else next.add(wireId); return next;
  });
  return <form className="wb-connection-editor" onSubmit={(event) => { event.preventDefault(); void submit(false); }}>
    <section className="wb-settings-card"><h3><Link2 size={16} aria-hidden />{connection ? "编辑配置" : "添加配置"}</h3>
    <div className="wb-connection-fields">
      <label className="wb-settings-field">配置名称<input value={name} onChange={(event) => setName(event.target.value)} required maxLength={80} disabled={busy} placeholder="例如：公司网关、个人账号" /></label>
      <label className="wb-settings-field">接口协议<select value={protocol} disabled={busy} onChange={(event) => changeEndpoint(baseUrl, event.target.value as SettingsProtocol)}><option value="openai">OpenAI 兼容</option><option value="anthropic">Anthropic 兼容</option></select></label>
      <label className="wb-settings-field">服务地址<input type="url" value={baseUrl} onChange={(event) => changeEndpoint(event.target.value, protocol)} required maxLength={2048} disabled={busy} placeholder="https://your-api.example/v1" /></label>
    <label className="wb-settings-field">API Key<input type="password" autoComplete="new-password" value={secret} maxLength={8192} disabled={busy || clearSecret || !snapshot.secret_write} onChange={(event) => { setSecret(event.target.value); setPhase(validEndpoint(baseUrl) ? "waiting" : "idle"); }} placeholder={connection?.has_secret ? "留空保留已保存的密钥" : "无鉴权的本机回环接口可留空"} /></label>
    </div>
    {connection?.has_secret && <label className="wb-settings-check"><input type="checkbox" checked={clearSecret} disabled={busy || !snapshot.secret_write} onChange={(event) => { setClearSecret(event.target.checked); setSecret(""); setPhase(validEndpoint(baseUrl) ? "waiting" : "idle"); }} />清除此配置已保存的 API Key</label>}
    </section>
    <section className="wb-settings-card"><div className="wb-connection-heading"><h3><Cpu size={16} aria-hidden />选择要添加的模型</h3><Button variant="ghost" disabled={loading || busy || stale} onClick={() => { setPhase("waiting"); setRetry((value) => value + 1); }}>{phase === "error" ? "重试" : "重新获取"}</Button></div>
    <p className="wb-hint" role="status">{phase === "idle" ? "填写服务地址后自动获取模型列表，按连接要求填写 API Key。" : loading ? "正在自动获取模型…" : fetchNotice}</p>
    {options.length > 0 && <div className="wb-connection-models">
      <div className="wb-connection-heading"><label className="wb-settings-check"><input type="checkbox" checked={selected.size === options.length} disabled={busy || loading} onChange={(event) => setSelected(new Set(event.target.checked ? options.map((model) => model.wire_id) : []))} />全选</label><span className="wb-hint">已选 {selected.size} / {options.length}</span></div>
      {options.map((model) => <label key={model.wire_id} className="wb-connection-model"><input type="checkbox" checked={selected.has(model.wire_id)} disabled={busy || loading} onChange={() => toggle(model.wire_id)} /><span>{model.display_name}<small>{model.wire_id}</small></span></label>)}
    </div>}
    <details><summary>手动添加模型 ID</summary><div className="wb-settings-actions"><label className="wb-settings-field">模型 ID<input value={manual} onChange={(event) => setManual(event.target.value)} maxLength={256} disabled={busy || loading} /></label><Button disabled={busy || loading || !manual.trim()} onClick={() => {
      const id = manual.trim(); setOptions((previous) => previous.some((model) => model.wire_id === id) ? previous : [...previous, { wire_id: id, display_name: id, provider: "Custom", supported_efforts: [], supports_thinking: false, supports_tools: false, capabilities_known: false }]);
      setSelected((previous) => new Set([...previous, id])); setManual("");
    }}>添加模型</Button></div></details>
    <details><summary>高级参数</summary><label className="wb-settings-field">默认推理强度<select value={effort} disabled={busy} onChange={(event) => setEffort(event.target.value as SettingsEffort)}>{["off", "low", "medium", "high", "xhigh", "max"].map((value) => <option key={value} value={value}>{value}</option>)}</select></label><label className="wb-settings-check"><input type="checkbox" checked={thinking} disabled={busy} onChange={(event) => setThinking(event.target.checked)} />启用 Thinking</label><p className="wb-hint">实际支持情况以服务接口为准。</p></details>
    </section>
    {(error || stale || removesActiveModel) && <p role="alert">{error || (stale ? "配置已变更，请取消编辑并重新打开；本地输入仍保留。" : "请先在对话中切换模型，再移除当前正在使用的模型。")}</p>}
    <div className="wb-connection-heading wb-settings-savebar"><div>{connection && <Button variant="danger" disabled={busy || stale || connection.id === snapshot.active_connection_id} onClick={() => { void submit(true); }}>删除配置</Button>}</div><div className="wb-settings-actions"><Button disabled={busy} onClick={onCancel}>取消</Button><Button type="submit" variant="primary" busy={busy} disabled={busy || stale || loading || selected.size === 0 || removesActiveModel}>保存配置</Button></div></div>
  </form>;
}
