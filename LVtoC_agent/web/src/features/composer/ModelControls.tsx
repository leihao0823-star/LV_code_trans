import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type CSSProperties, type RefObject, type JSX } from "react";
import { ChevronDown, Settings } from "lucide-react";
import { useUiStore } from "../../stores/ui";
import { isChatSettings, type SettingsEffort } from "../../contracts/api";
import { Popover, SelectionItem } from "../../components/Popover";
import { Button } from "../../components/Button";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { ApiError } from "../../transport/http";

const EFFORT_LABELS: Record<SettingsEffort, string> = {
  off: "关闭", low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max",
};
const EFFORT_STEPS = ["low", "medium", "high", "xhigh", "max"] as const;
interface ModelDraft { revision: number; model: string; reasoning_effort: SettingsEffort; thinking_enabled: boolean }
function effortValue(value: unknown): SettingsEffort {
  return value === "low" || value === "medium" || value === "high" || value === "xhigh" || value === "max" ? value : "off";
}

/** Mutation owner stays mounted when the popover closes. Shared global chat CAS, not a per-conversation model. */
export function ModelControls({ busy, onBusy, triggerRef }: { busy: boolean; onBusy: (value: boolean) => void; triggerRef?: RefObject<HTMLButtonElement | null> }): JSX.Element {
  const client = useQueryClient();
  const localAnchor = useRef<HTMLButtonElement>(null);
  const anchor = triggerRef ?? localAnchor;
  const effortId = useId();
  const setPage = useUiStore((state) => state.setPage);
  const [open, setOpen] = useState(false); const [search, setSearch] = useState("");
  const [draft, setDraft] = useState<ModelDraft | null>(null);
  const [refreshed, setRefreshed] = useState(false);
  const settings = useQuery({ queryKey: ["settings", "chat"], queryFn: ({ signal }) => api.getSettings("chat", signal) });
  const snapshot = settings.data && isChatSettings(settings.data) ? settings.data : undefined;
  const discovery = useQuery({
    queryKey: ["models", snapshot?.revision], enabled: snapshot !== undefined,
    queryFn: ({ signal }) => api.discoverModels(snapshot!.revision, signal), staleTime: 5 * 60 * 1000, retry: false,
  });
  const saving = useIsMutating({ mutationKey: ["settings-save", "chat"] }) > 0;
  const save = useMutation({
    mutationKey: ["settings-save", "chat"],
    mutationFn: (value: ModelDraft) => api.updateSettings("chat", { expected_revision: value.revision,
      fields: { model: value.model, reasoning_effort: value.reasoning_effort, thinking_enabled: value.thinking_enabled } }),
    onSuccess: (data) => { client.setQueryData(["settings", "chat"], data); setDraft(null); setRefreshed(false); },
  });
  useEffect(() => { onBusy(saving); }, [saving, onBusy]);
  const modelId = String(snapshot?.fields["model"] ?? "");
  const current = draft ?? { revision: snapshot?.revision ?? 0, model: modelId,
    reasoning_effort: effortValue(snapshot?.fields["reasoning_effort"]), thinking_enabled: snapshot?.fields["thinking_enabled"] === true };
  const models = discovery.data?.models ?? snapshot?.catalog?.models.filter((m) => m.provider === snapshot.fields["provider"]) ?? [];
  const selected = models.find((m) => m.wire_id === current.model);
  const unknown = selected === undefined || selected.capabilities_known === false;
  const efforts = unknown ? snapshot?.catalog?.reasoning_efforts ?? [] : selected.supported_efforts;
  const conflict = save.error instanceof ApiError && save.error.status === 409;
  const stale = draft !== null && snapshot !== undefined && draft.revision !== snapshot.revision;
  const disabled = busy || saving;
  const effortIndex = Math.max(0, EFFORT_STEPS.findIndex((value) => value === current.reasoning_effort));
  const effortDisabled = disabled || !EFFORT_STEPS.some((value) => efforts.includes(value));
  const unsupported = current.reasoning_effort !== "off" && !efforts.includes(current.reasoning_effort);
  const change = (patch: Partial<ModelDraft>) => { setDraft({ ...current, ...patch }); setRefreshed(false); };
  const filtered = models.filter((m) => `${m.display_name} ${m.wire_id}`.toLocaleLowerCase().includes(search.toLocaleLowerCase()));
  return <div className="wb-model-controls">
    <button type="button" ref={anchor} className="wb-composer-summary" aria-label="选择对话模型" aria-haspopup="dialog" aria-expanded={open}
      onClick={() => setOpen(true)} disabled={saving} title="模型与推理强度；所有会话的下一轮生效">
      <span>{snapshot ? models.find((m) => m.wire_id === modelId)?.display_name ?? modelId : settings.isError ? "模型加载失败" : "加载模型…"}</span>
      {snapshot && <span className="wb-model-effort">· {EFFORT_LABELS[effortValue(snapshot.fields["reasoning_effort"])]}</span>}
      <ChevronDown size={12} aria-hidden />
    </button>
    {draft && <span className="wb-hint" aria-label="模型选择尚未保存">未保存</span>}
    {saving && <span role="status" className="wb-hint">模型保存中，暂不能发送</span>}
    {save.isError && !open && <button type="button" className="wb-composer-summary wb-error-text" onClick={() => setOpen(true)}>模型未保存，查看 / 重试</button>}
    <Popover open={open} anchor={anchor} title="聊天模型与推理" onClose={() => setOpen(false)} width={400} className="wb-composer-popover">
      <p className="wb-hint">全局聊天设置，所有会话的下一轮生效。</p>
      <Button variant="ghost" disabled={saving || draft !== null} onClick={() => { setOpen(false); setPage("settings"); }}><Settings size={14} aria-hidden />打开模型设置中心</Button>
      {draft && <p className="wb-hint">先保存或放弃本地选择，再打开设置中心。</p>}
      <label className="wb-popup-search">搜索模型<input type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="名称或模型 ID" /></label>
      {snapshot === undefined ? <p role={settings.isError ? "alert" : "status"}>{settings.isError ? "模型设置加载失败" : "加载模型…"}
        <Button onClick={() => { void settings.refetch(); }}>重试</Button></p> : <>
        {discovery.isFetching && <p role="status" className="wb-hint">正在读取已保存服务的模型…</p>}
        {(discovery.isError || discovery.data?.source === "catalog") && <p className="wb-hint" role="status">模型拉取不可用，显示内置目录。</p>}
        <div role="radiogroup" aria-label="对话模型" className="wb-selection-list">
          <SelectionItem title={models.find((m) => m.wire_id === current.model)?.display_name ?? current.model} description={`${current.model} · 当前选择${unknown ? " · 能力未知" : ""}`}
            selected disabled={disabled} onSelect={() => undefined} />
          {filtered.filter((m) => m.wire_id !== current.model).map((m) => <SelectionItem key={m.wire_id} title={m.display_name} description={m.wire_id} selected={false} disabled={disabled}
            onSelect={() => change({ model: m.wire_id,
              reasoning_effort: m.supported_efforts.includes(current.reasoning_effort) ? current.reasoning_effort : m.supported_efforts[0] ?? "off",
              thinking_enabled: m.supports_thinking && current.thinking_enabled })} />)}
        </div>
        {filtered.length === 0 && <p role="status">未找到匹配模型；当前自定义模型仍保留。</p>}
        {models.length === 0 && <p role="status">服务模型列表为空，保留已保存模型。</p>}
        <section className="wb-effort-control" aria-label="推理设置">
          <div className="wb-effort-heading"><label htmlFor={effortId}>推理强度</label><output htmlFor={effortId}>{EFFORT_LABELS[current.reasoning_effort]}</output></div>
          <div className="wb-effort-track" data-off={current.reasoning_effort === "off"} style={{ "--wb-effort-progress": `${effortIndex * 25}%` } as CSSProperties}>
            <div className="wb-effort-dots" aria-hidden>{EFFORT_STEPS.map((value) => <span key={value} />)}</div>
            <input id={effortId} type="range" min={0} max={4} step={1} value={effortIndex} disabled={effortDisabled}
              aria-label="对话推理强度" aria-valuetext={EFFORT_LABELS[current.reasoning_effort]} aria-describedby={`${effortId}-help`}
              onChange={(e) => change({ reasoning_effort: EFFORT_STEPS[Number(e.target.value)]!, thinking_enabled: unknown || selected?.supports_thinking === true })} />
          </div>
          <div className="wb-effort-labels">{EFFORT_STEPS.map((value) => <button key={value} type="button" aria-label={`推理强度 ${value}`} aria-pressed={current.reasoning_effort === value}
            disabled={disabled || !efforts.includes(value)} onClick={() => change({ reasoning_effort: value, thinking_enabled: unknown || selected?.supports_thinking === true })}>{value}</button>)}</div>
          <p id={`${effortId}-help`} className="wb-hint">{current.reasoning_effort === "off" ? "当前推理已关闭；选择档位后启用。" : "滑动或点击选择档位；使用方向键微调。"}</p>
          {unsupported && <p role="alert" className="wb-error-text">当前模型不支持 {current.reasoning_effort}，请选择可用档位。</p>}
          <p className="wb-hint">实际推理预算由服务商决定，部分档位可能使用相同预算。</p>
        </section>
        <label className="wb-settings-check"><input type="checkbox" checked={current.thinking_enabled} disabled={disabled || (!unknown && !selected?.supports_thinking)}
          onChange={(e) => change({ thinking_enabled: e.target.checked })} />启用 Thinking</label>
        {unknown && <p className="wb-hint">模型能力未知；推理设置请以服务商支持为准。</p>}
        {save.isError && <p role="alert">保存失败：{errorMessage(save.error)}</p>}
        {(conflict || stale) && <div role="alert"><p>配置已变更，本地选择已保留。刷新后明确重新应用或放弃；不会自动覆盖。</p>
          <Button disabled={disabled || settings.isFetching} onClick={() => { void settings.refetch().then((result) => { if (!result.isError) setRefreshed(true); }); }}>刷新模型配置</Button>
          <Button disabled={!refreshed || disabled} onClick={() => { if (draft) setDraft({ ...draft, revision: snapshot.revision }); save.reset(); setRefreshed(false); }}>重新应用模型选择</Button>
          <Button disabled={!refreshed || disabled} onClick={() => { setDraft(null); save.reset(); setRefreshed(false); }}>放弃模型选择</Button>
        </div>}
        <div className="wb-popup-actions">
          {draft && <Button disabled={disabled} onClick={() => { setDraft(null); save.reset(); setRefreshed(false); }}>放弃未保存模型选择</Button>}
          <Button variant="primary" disabled={disabled || draft === null || conflict || stale || unsupported} busy={saving}
            onClick={() => { if (draft) { onBusy(true); save.mutate({ ...draft }); } }}>保存模型选择</Button>
        </div>
      </>}
    </Popover>
  </div>;
}
