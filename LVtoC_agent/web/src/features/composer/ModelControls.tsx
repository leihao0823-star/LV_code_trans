import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type CSSProperties, type RefObject, type JSX } from "react";
import { ChevronDown, Settings } from "lucide-react";
import { useUiStore } from "../../stores/ui";
import { Popover, SelectionItem } from "../../components/Popover";
import { Button } from "../../components/Button";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { ApiError } from "../../transport/http";
import type { ChatConnectionsDto, ConnectionSelectRequest, SettingsEffort } from "../../contracts/api";

const effortLabels: Record<SettingsEffort, string> = { off: "关闭", low: "低", medium: "中", high: "高", xhigh: "很高", max: "最高" };
const reasoningLabel = (effort: SettingsEffort, thinking: boolean, supported: boolean): string =>
  !supported ? "不适用" : !thinking ? "关闭" : effort === "off" ? "默认" : effortLabels[effort];
interface ReasoningChoice { id: string; model: string; effort: SettingsEffort; thinking: boolean }

/** Mutation ownership survives closing the picker; accepted runs keep their frozen configuration. */
export function ModelControls({ busy, onBusy, triggerRef }: { busy: boolean; onBusy: (value: boolean) => void; triggerRef?: RefObject<HTMLButtonElement | null> }): JSX.Element {
  const client = useQueryClient();
  const localAnchor = useRef<HTMLButtonElement>(null);
  const anchor = triggerRef ?? localAnchor;
  const setPage = useUiStore((state) => state.setPage);
  const [open, setOpen] = useState(false);
  const [pendingReasoning, setPendingReasoning] = useState<ReasoningChoice | null>(null);
  const [autoSaving, setAutoSaving] = useState(false);
  const queuedReasoning = useRef<ReasoningChoice | null>(null);
  const draining = useRef(false);
  const connections = useQuery({ queryKey: ["chat-connections"], queryFn: ({ signal }) => api.getConnections(signal) });
  const saving = useIsMutating({ mutationKey: ["settings-save", "chat"] }) > 0;
  const save = useMutation({
    mutationKey: ["settings-save", "chat"],
    mutationFn: (payload: ConnectionSelectRequest) => api.selectConnection(payload),
    onSuccess: (data, payload) => {
      client.setQueryData(["chat-connections"], data);
      void client.invalidateQueries({ queryKey: ["settings", "chat"] });
      void client.invalidateQueries({ queryKey: ["models"] });
      if (payload.reasoning_effort === undefined && payload.thinking_enabled === undefined) setOpen(false);
    },
  });
  useEffect(() => { onBusy(saving || autoSaving); }, [saving, autoSaving, onBusy]);
  const data = connections.data;
  const active = data?.items.find((item) => item.id === data.active_connection_id);
  const model = active?.models.find((item) => item.wire_id === data?.active_model);
  const label = model?.display_name ?? data?.active_model;
  const conflict = save.error instanceof ApiError && save.error.status === 409;
  const reasoning = pendingReasoning && pendingReasoning.id === active?.id && pendingReasoning.model === data?.active_model ? pendingReasoning : {
    effort: active?.reasoning_effort ?? "off", thinking: active?.thinking_enabled ?? false,
  };
  const efforts: SettingsEffort[] = model?.capabilities_known
    ? [...new Set(model.supported_efforts.filter((effort) => effort !== "off"))]
    : ["low", "medium", "high", "xhigh", "max"];
  const effortIndex = Math.max(0, efforts.indexOf(reasoning.effort));
  const canThink = model?.supports_thinking || model?.capabilities_known === false;
  const supported = efforts.length > 0 || !!canThink;
  const displayedReasoning = reasoningLabel(reasoning.effort, reasoning.thinking, supported);
  const reasoningDisabled = busy || save.isError || (saving && !autoSaving);
  const close = () => { setOpen(false); };
  const changeReasoning = (effort: SettingsEffort, thinking: boolean) => {
    if (!data || !active || !model || reasoningDisabled) return;
    if (!draining.current && effort === active.reasoning_effort && thinking === active.thinking_enabled) return;
    const choice = { id: active.id, model: model.wire_id, effort, thinking };
    queuedReasoning.current = choice;
    setPendingReasoning(choice);
    if (draining.current) return;
    draining.current = true;
    setAutoSaving(true);
    onBusy(true);
    // Serialize writes; only our last acknowledged response can advance CAS.
    // Closing the picker leaves this accepted interaction and its queue alive.
    void (async () => {
      let snapshot: ChatConnectionsDto = data;
      try {
        while (queuedReasoning.current) {
          const next = queuedReasoning.current;
          queuedReasoning.current = null;
          const connection = snapshot.items.find((item) => item.id === next.id);
          if (snapshot.active_connection_id !== next.id || snapshot.active_model !== next.model) break;
          if (connection?.reasoning_effort === next.effort && connection.thinking_enabled === next.thinking) continue;
          snapshot = await save.mutateAsync({ id: next.id, model: next.model,
            reasoning_effort: next.effort, thinking_enabled: next.thinking,
            expected_revision: snapshot.revision, expected_chat_revision: snapshot.chat_revision });
        }
      } catch {
        // A failed/unknown write must be reconciled explicitly, never replayed.
        queuedReasoning.current = null;
      } finally {
        draining.current = false;
        setPendingReasoning(null);
        setAutoSaving(false);
      }
    })();
  };
  return <div className="wb-model-controls">
    <button type="button" ref={anchor} className="wb-composer-summary" aria-label="选择对话模型" aria-haspopup="dialog" aria-expanded={open}
      disabled={saving || autoSaving} onClick={() => setOpen(true)} title={`选择模型；推理程度：${displayedReasoning}；自动保存，所有会话的下一轮生效`}>
      <span>{label ?? (connections.isError ? "模型加载失败" : "加载模型…")}</span>
      {active && <span className="wb-model-effort-badge" aria-label={`${autoSaving ? "保存中" : "已保存"}推理程度：${displayedReasoning}`}>{displayedReasoning}</span>}
      <ChevronDown size={12} aria-hidden />
    </button>
    <span role="status" className="wb-visually-hidden">{!open && (saving || autoSaving) ? "模型设置保存中，暂不能发送" : ""}</span>
    {save.isError && !open && <button type="button" className="wb-composer-summary wb-error-text" onClick={() => setOpen(true)}>模型设置失败，查看 / 重试</button>}
    <Popover open={open} anchor={anchor} title="选择模型" onClose={close} width={390} className="wb-composer-popover">
      {data === undefined ? <div role={connections.isError ? "alert" : "status"}>
        <p>{connections.isError ? "模型配置加载失败" : "加载模型…"}</p>
        <Button onClick={() => { void connections.refetch(); }}>重试</Button>
      </div> : <>
        <div className="wb-selection-list">
          {data.items.map((connection) => <section key={connection.id} aria-label={connection.name}>
            <p className="wb-model-group-name">{connection.name}</p>
            <div role="radiogroup" aria-label={`${connection.name} 模型`}>
              {connection.models.map((model) => {
                const selected = connection.id === data.active_connection_id && model.wire_id === data.active_model;
                return <div key={model.wire_id} className="wb-model-choice" data-selected={selected}><SelectionItem title={model.display_name}
                  description={model.display_name === model.wire_id ? undefined : model.wire_id}
                  selected={selected} disabled={busy || saving || autoSaving || save.isError}
                  onSelect={() => {
                    if (selected) { close(); return; }
                    onBusy(true);
                    save.mutate({ id: connection.id, model: model.wire_id,
                      expected_revision: data.revision, expected_chat_revision: data.chat_revision });
                  }} />{selected && <span className="wb-model-choice-effort" aria-hidden>{displayedReasoning}</span>}</div>;
              })}
            </div>
          </section>)}
        </div>
        {active && model && <section className="wb-effort-control wb-model-reasoning" aria-label="模型推理设置">
          <div className="wb-effort-heading"><span>推理程度</span><output aria-live="polite">{displayedReasoning}</output></div>
          <p className="wb-hint">{label} · 调整即自动保存</p>
          {efforts.length > 0 ? <>
            <div className="wb-effort-track" data-off={reasoning.effort === "off"}
              style={{ "--wb-effort-progress": `${efforts.length > 1 ? effortIndex / (efforts.length - 1) * 100 : 0}%` } as CSSProperties}>
              <div className="wb-effort-dots" aria-hidden>{efforts.map((effort) => <span key={effort} />)}</div>
              <input type="range" aria-label="模型推理程度" min={0} max={efforts.length - 1} step={1}
                value={effortIndex} aria-valuetext={effortLabels[efforts[effortIndex]!]} disabled={reasoningDisabled || efforts.length === 1}
                onChange={(event) => { const effort = efforts[Number(event.target.value)]!;
                  changeReasoning(effort, !!canThink); }} />
            </div>
            <div className="wb-effort-labels">{efforts.map((effort) => <button key={effort} type="button"
              aria-pressed={reasoning.effort === effort} disabled={reasoningDisabled}
              onClick={() => changeReasoning(effort, !!canThink)}>{effortLabels[effort]}</button>)}</div>
          </> : <p className="wb-hint">此模型没有可调节的推理程度。</p>}
          {canThink && <label className="wb-settings-check"><input type="checkbox" checked={reasoning.thinking}
            disabled={reasoningDisabled} onChange={(event) => changeReasoning(
              event.target.checked && reasoning.effort === "off" ? efforts[0] ?? "off" : reasoning.effort,
              event.target.checked)} />启用 Thinking</label>}
          {model.capabilities_known === false && <p className="wb-hint">模型能力尚未确认，实际支持以服务接口为准。</p>}
          <p role="status" className="wb-hint wb-model-save-status">{saving || autoSaving ? "模型设置保存中，暂不能发送"
            : save.isSuccess && save.variables.reasoning_effort !== undefined ? "推理设置已自动保存，下一轮生效。"
            : "调整后自动保存，下一轮生效。"}</p>
        </section>}
        {save.isError && <p role="alert">{conflict ? "模型配置已变更，请刷新后重新选择。" : `保存失败：${errorMessage(save.error)}；请刷新后重新选择。`}</p>}
        {save.isError && <Button disabled={saving || autoSaving || connections.isFetching} onClick={() => {
          void connections.refetch().then((result) => { if (!result.isError) save.reset(); });
        }}>刷新模型配置</Button>}
      </>}
      <div className="wb-model-picker-footer"><span className="wb-hint">所有会话 · 下一轮生效</span>
        <Button variant="ghost" disabled={saving || autoSaving} onClick={() => { close(); setPage("settings"); }}><Settings size={14} aria-hidden />管理模型配置</Button>
      </div>
    </Popover>
  </div>;
}
