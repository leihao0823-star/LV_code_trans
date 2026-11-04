import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type RefObject, type JSX } from "react";
import { ChevronDown, Settings } from "lucide-react";
import { useUiStore } from "../../stores/ui";
import { Popover, SelectionItem } from "../../components/Popover";
import { Button } from "../../components/Button";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { ApiError } from "../../transport/http";
import type { ConnectionSelectRequest } from "../../contracts/api";

/** Mutation ownership survives closing the picker; accepted runs keep their frozen configuration. */
export function ModelControls({ busy, onBusy, triggerRef }: { busy: boolean; onBusy: (value: boolean) => void; triggerRef?: RefObject<HTMLButtonElement | null> }): JSX.Element {
  const client = useQueryClient();
  const localAnchor = useRef<HTMLButtonElement>(null);
  const anchor = triggerRef ?? localAnchor;
  const setPage = useUiStore((state) => state.setPage);
  const [open, setOpen] = useState(false);
  const connections = useQuery({ queryKey: ["chat-connections"], queryFn: ({ signal }) => api.getConnections(signal) });
  const saving = useIsMutating({ mutationKey: ["settings-save", "chat"] }) > 0;
  const save = useMutation({
    mutationKey: ["settings-save", "chat"],
    mutationFn: (payload: ConnectionSelectRequest) => api.selectConnection(payload),
    onSuccess: (data) => {
      client.setQueryData(["chat-connections"], data);
      void client.invalidateQueries({ queryKey: ["settings", "chat"] });
      void client.invalidateQueries({ queryKey: ["models"] });
      setOpen(false);
    },
  });
  useEffect(() => { onBusy(saving); }, [saving, onBusy]);
  const data = connections.data;
  const active = data?.items.find((item) => item.id === data.active_connection_id);
  const label = active?.models.find((model) => model.wire_id === data?.active_model)?.display_name ?? data?.active_model;
  const conflict = save.error instanceof ApiError && save.error.status === 409;
  return <div className="wb-model-controls">
    <button type="button" ref={anchor} className="wb-composer-summary" aria-label="选择对话模型" aria-haspopup="dialog" aria-expanded={open}
      disabled={saving} onClick={() => setOpen(true)} title="选择模型；所有会话的下一轮生效">
      <span>{label ?? (connections.isError ? "模型加载失败" : "加载模型…")}</span><ChevronDown size={12} aria-hidden />
    </button>
    {saving && <span role="status" className="wb-hint">模型切换中，暂不能发送</span>}
    {save.isError && !open && <button type="button" className="wb-composer-summary wb-error-text" onClick={() => setOpen(true)}>切换失败，查看 / 重试</button>}
    <Popover open={open} anchor={anchor} title="选择模型" onClose={() => setOpen(false)} width={390} className="wb-composer-popover">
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
                return <SelectionItem key={model.wire_id} title={model.display_name}
                  description={model.display_name === model.wire_id ? undefined : model.wire_id}
                  selected={selected} disabled={busy || saving || conflict}
                  onSelect={() => {
                    if (selected) { setOpen(false); return; }
                    onBusy(true);
                    save.mutate({ id: connection.id, model: model.wire_id,
                      expected_revision: data.revision, expected_chat_revision: data.chat_revision });
                  }} />;
              })}
            </div>
          </section>)}
        </div>
        {save.isError && <p role="alert">{conflict ? "模型配置已变更，请刷新后重新选择。" : `切换失败：${errorMessage(save.error)}`}</p>}
        {conflict && <Button disabled={saving || connections.isFetching} onClick={() => {
          void connections.refetch().then((result) => { if (!result.isError) save.reset(); });
        }}>刷新模型配置</Button>}
      </>}
      <div className="wb-model-picker-footer"><span className="wb-hint">所有会话 · 下一轮生效</span>
        <Button variant="ghost" disabled={saving} onClick={() => { setOpen(false); setPage("settings"); }}><Settings size={14} aria-hidden />管理模型配置</Button>
      </div>
    </Popover>
  </div>;
}
