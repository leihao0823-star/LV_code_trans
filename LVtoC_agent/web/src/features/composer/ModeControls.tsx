import { useIsMutating, useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type RefObject, type JSX } from "react";
import { Hand, Pencil, ListChecks, Zap, ChevronDown, Shield } from "lucide-react";
import type { AgentMode, ViPermissionMode, ConversationDetailDto } from "../../contracts/api";
import { Button } from "../../components/Button";
import { Popover, SelectionItem } from "../../components/Popover";
import { Dialog } from "../../components/Dialog";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import { api } from "../../transport/client";
import { ApiError } from "../../transport/http";
import { errorMessage } from "../../transport/errors";
import { composerController, useComposerStore } from "./ComposerController";

const MODES = [
  { id: "manual", title: "Manual", description: "受控转换生成文件时，逐次请求写入审批；不直接编辑源 VI。", Icon: Hand },
  { id: "edit", title: "Edit", description: "按本轮明确目标生成受控 Python/C 文件；仍遵守 VI 权限，不编辑源 VI。", Icon: Pencil },
  { id: "plan", title: "Plan", description: "规划与分析，可使用已授权的只读工具；禁止转换和写入。", Icon: ListChecks },
  { id: "auto", title: "Auto", description: "自动执行授权范围内的受控任务；不绕过转换意图、审批或资源门禁。", Icon: Zap },
] satisfies Array<{ id: AgentMode; title: string; description: string; Icon: typeof Hand }>;
const VI_MODES = [
  { id: "ask", title: "ASK · 访问前询问", description: "缺少 VI 或文件夹读取权限时先申请；已授权的项目或附件范围可直接使用。" },
  { id: "auto", title: "AUTO · 自动放行已有规则允许的访问", description: "沿现有单 VI 自动审批规则访问并记录；目录须项目、附件范围或单独申请，写入另受 Agent 模式和本轮目标控制。" },
  { id: "full", title: "FULL · 信任当前授权范围", description: "减少单 VI 访问询问；目录须项目、附件范围或审批，不绕过工具与转换目标门禁。" },
] satisfies Array<{ id: ViPermissionMode; title: string; description: string }>;
interface PolicyDraft { revision: number; agent: AgentMode; vi: ViPermissionMode }
export function ModeControls({ conversation, busy, onBusy, triggerRef }: { conversation: ConversationDetailDto; busy: boolean; onBusy: (value: boolean) => void; triggerRef?: RefObject<HTMLButtonElement | null> }): JSX.Element {
  const client = useQueryClient(); const localAnchor = useRef<HTMLButtonElement>(null);
  const anchor = triggerRef ?? localAnchor;
  const [open, setOpen] = useState(false); const [viOpen, setViOpen] = useState(false); const [full, setFull] = useState(false);
  const [draft, setDraft] = useState<PolicyDraft | null>(null); const [remote, setRemote] = useState<ConversationDetailDto | null>(null);
  const [refreshing, setRefreshing] = useState(false); const [refreshError, setRefreshError] = useState("");
  const baseline = useComposerStore((state) => state.entries[conversation.id]?.baseline.revision ?? conversation.revision);
  const current = draft ?? { revision: Math.max(baseline, conversation.revision), agent: conversation.agent_mode ?? "auto", vi: conversation.vi_permission_mode };
  const saving = useIsMutating({ mutationKey: ["policy-save", conversation.id] }) > 0;
  const save = useMutation({
    mutationKey: ["policy-save", conversation.id],
    mutationFn: async (value: PolicyDraft) => {
      await api.updatePolicy(conversation.id, { expected_revision: value.revision, agent_mode: value.agent, vi_permission_mode: value.vi });
      // Policy shares draft CAS. Only a full authoritative GET can advance the draft baseline.
      return api.getConversation(conversation.id);
    },
    onSuccess: (latest) => {
      client.setQueryData(["conversation", conversation.id], latest);
      composerController.hydrate(latest);
      setDraft(null); setRemote(null);
    },
  });
  useEffect(() => { onBusy(saving || refreshing); }, [saving, refreshing, onBusy]);
  const conflict = save.error instanceof ApiError && save.error.status === 409;
  const stale = draft !== null && draft.revision !== Math.max(baseline, conversation.revision);
  const disabled = busy || saving || refreshing;
  const mode = MODES.find((item) => item.id === (conversation.agent_mode ?? "auto"))!;
  const projectPolicy = !!conversation.project_id;
  const choose = (patch: Partial<PolicyDraft>) => { setDraft({ ...current, ...patch }); setRemote(null); };
  const refresh = async () => {
    setRefreshing(true); setRefreshError("");
    try { const latest = await api.getConversation(conversation.id); setRemote(latest);
      client.setQueryData(["conversation", conversation.id], latest); composerController.hydrate(latest);
    } catch (error) { setRefreshError(errorMessage(error)); } finally { setRefreshing(false); }
  };
  return <div className="wb-mode-controls">
    <button ref={anchor} type="button" className="wb-composer-summary" aria-label="Agent 模式" aria-haspopup="dialog" aria-expanded={open}
      onClick={() => setOpen(true)} disabled={saving} title={`Agent：${mode.title}；${projectPolicy ? "项目" : "会话"} VI 权限：${conversation.vi_permission_mode.toUpperCase()}`}><mode.Icon size={14} aria-hidden />{mode.title}<span className="wb-model-effort-badge">VI {conversation.vi_permission_mode.toUpperCase()}</span><ChevronDown size={12} aria-hidden /></button>
    {save.isError && !open && <button className="wb-composer-summary wb-error-text" onClick={() => setOpen(true)}>模式未保存</button>}
    <Popover open={open} anchor={anchor} title="Agent 模式" onClose={() => setOpen(false)} width={360} className="wb-composer-popover">
      <p className="wb-hint">本会话下一轮生效；运行和发送期间冻结。Agent 行为模式与 VI 访问权限互相独立。</p>
      <div role="radiogroup" aria-label="选择 Agent 模式" className="wb-selection-list">
        {MODES.map(({ id, title, description, Icon }) => <SelectionItem key={id} title={title} description={description} icon={<Icon size={18} aria-hidden />}
          selected={current.agent === id} disabled={disabled} onSelect={() => choose({ agent: id })} />)}
      </div>
      <section className="wb-popup-group" aria-label="VI 访问权限"><Button disabled={disabled || projectPolicy} onClick={() => setViOpen(true)}><Shield size={14} aria-hidden />{projectPolicy ? "项目" : "VI"} 访问权限 · {current.vi.toUpperCase()}</Button>
        <p className="wb-hint">{projectPolicy ? "VI 权限和源目录继承所属项目；此处只修改当前对话的 Agent 行为。" : "缺少读取权限时会申请授权；拒绝或取消后不会读取。"}</p></section>
      {save.isError && <p role="alert">模式保存失败：{errorMessage(save.error)}</p>}
      {refreshError && <p role="alert">刷新失败：{refreshError}</p>}
      {(conflict || stale) && <div role="alert"><p>会话策略或草稿修订已变更，本地模式选择已保留。刷新后明确重新应用或放弃。</p>
        <Button disabled={disabled} onClick={() => { void refresh(); }}>刷新会话策略</Button>
        <Button disabled={disabled || !remote} onClick={() => { if (draft && remote) setDraft({ ...draft, revision: remote.revision }); save.reset(); setRemote(null); }}>重新应用模式选择</Button>
        <Button disabled={disabled || !remote} onClick={() => { setDraft(null); save.reset(); setRemote(null); }}>放弃模式选择</Button>
      </div>}
      <Button variant="primary" disabled={disabled || !draft || conflict || stale} busy={saving} onClick={() => { if (draft) { onBusy(true); save.mutate({ ...draft }); } }}>保存会话模式</Button>
    </Popover>
    <Dialog open={viOpen} title="VI 访问权限" onClose={() => setViOpen(false)}>
      <div role="radiogroup" aria-label="VI 权限模式">{VI_MODES.map(({ id, title, description }) => <SelectionItem key={id} title={title} description={description}
        selected={current.vi === id} disabled={disabled} onSelect={() => { if (id === "full") setFull(true); else { choose({ vi: id }); setViOpen(false); } }} />)}</div>
      <p className="wb-hint">权限选择暂存，需在模式弹层保存后生效；源 VI 不会被编辑。</p>
    </Dialog>
    <ConfirmDialog open={full} title="信任当前 VI 授权范围" body="FULL 会减少单 VI 访问询问。仅在确认当前授权范围可信后启用；它不会授予任意文件夹扫描或转换目标权限。" confirmLabel="确认选择 FULL" acknowledgementLabel="我理解 FULL 将减少当前授权范围内的访问询问" danger busy={disabled}
      onCancel={() => setFull(false)} onConfirm={() => { choose({ vi: "full" }); setFull(false); setViOpen(false); }} />
  </div>;
}
