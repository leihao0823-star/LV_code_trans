/** Input presentation; the memory controller owns draft PATCH and run submission lifetimes. */
import { useIsMutating, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, ArrowUp, Square, SquareSlash, FolderOpen, File, BookOpen, SlidersHorizontal, Zap } from "lucide-react";
import { Popover } from "../../components/Popover";
import { ModeControls } from "./ModeControls";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CompositionEvent, type KeyboardEvent, type JSX } from "react";
import { Button } from "../../components/Button";
import { ModelControls } from "./ModelControls";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import type { ConversationDetailDto, ForceChallengeResponse } from "../../contracts/api";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { cancellationFeedback, composerController, useComposerStore } from "./ComposerController";
import { useRunsStore } from "../../stores/runs";
import { MessageQuote } from "../transcript/MessageQuote";

interface ComposerProps {
  conversation: ConversationDetailDto;
  activeRequestId: string | null;
  busy: boolean;
  cancelRequested: boolean;
  onRevision: (revision: number) => void;
}
interface LocalChallenge {
  response: ForceChallengeResponse;
  conversationId: string;
  requestId: string;
  token: symbol;
  expiresAt: number;
}
export function Composer({ conversation, activeRequestId, busy, cancelRequested, onRevision }: ComposerProps): JSX.Element {
  const id = conversation.id;
  const client = useQueryClient();
  const entry = useComposerStore((state) => state.entries[id]);
  const text = entry?.text ?? conversation.draft_text;
  const attachments = entry?.attachments ?? [];
  const cancelAttempt = activeRequestId ? entry?.cancellations[activeRequestId] : undefined;
  const cancelProjection = useRunsStore((state) => {
    const tail = activeRequestId ? state.tails[activeRequestId] : undefined;
    return tail?.conversationId === id ? tail.projection : undefined;
  });
  const cancellation = cancelAttempt ? cancellationFeedback(cancelAttempt, cancelProjection) : undefined;
  const pending = entry?.submission?.status === "submitting" || entry?.submission?.status === "uncertain";
  const [modelBusy, setModelBusy] = useState(false);
  const [policyBusy, setPolicyBusy] = useState(false);
  const settingsPending = useIsMutating({ mutationKey: ["settings-save", "chat"] }) > 0;
  const policyPending = useIsMutating({ mutationKey: ["policy-save", id] }) > 0;
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const attachmentAnchor = useRef<HTMLButtonElement>(null);
  const actionAnchor = useRef<HTMLButtonElement>(null);
  const modelAnchor = useRef<HTMLButtonElement>(null);
  const modeAnchor = useRef<HTMLButtonElement>(null);
  const [actionsOpen, setActionsOpen] = useState(false);
  const [actionSearch, setActionSearch] = useState("");
  const skillIds = entry?.skillIds ?? [];
  const skills = useQuery({ queryKey: ["skills"], queryFn: ({ signal }) => api.listSkills(signal), enabled: skillIds.length > 0 });
  const capabilities = useQuery({ queryKey: ["capabilities"], queryFn: ({ signal }) => api.capabilities(signal), retry: false });
  const forceAvailable = capabilities.isSuccess && capabilities.data.features.force_cancel === true;
  const skillTitle = (skillId: string) => skills.data?.skills.find((skill) => skill.id === skillId)?.title ?? skillId;
  const [challenge, setChallenge] = useState<LocalChallenge | null>(null);
  const [scope, setScope] = useState({ id, requestId: activeRequestId, token: Symbol() });
  if (scope.id !== id || scope.requestId !== activeRequestId) {
    setScope({ id, requestId: activeRequestId, token: Symbol() });
  }
  const [forceBusyToken, setForceBusyToken] = useState<symbol | null>(null);
  const forceBusy = forceBusyToken === scope.token;
  const [forceFailure, setForceFailure] = useState<{ token: symbol; message: string } | null>(null);
  const forceError = forceFailure?.token === scope.token ? forceFailure.message : "";
  const composingRef = useRef(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const mountRef = useRef<symbol | null>(null);
  const identityRef = useRef<symbol | null>(null);
  useLayoutEffect(() => {
    identityRef.current = scope.token;
    return () => { identityRef.current = null; };
  }, [scope.token]);

  useEffect(() => {
    composerController.hydrate(conversation);
  }, [conversation]);
  useEffect(() => {
    const token = composerController.mount(id);
    mountRef.current = token;
    const save = (): void => { void composerController.flush(id); };
    window.addEventListener("pagehide", save);
    return () => {
      window.removeEventListener("pagehide", save);
      mountRef.current = null;
      composingRef.current = false;
      composerController.leave(id, token);
    };
  }, [id]);
  const quoteFocus = entry?.quoteFocusRequest ?? 0;
  const focusedQuote = useRef({ id, request: quoteFocus });
  useEffect(() => {
    if (focusedQuote.current.id === id && quoteFocus > focusedQuote.current.request) inputRef.current?.focus();
    focusedQuote.current = { id, request: quoteFocus };
  }, [id, quoteFocus]);
  const baselineRevision = entry?.baseline.revision;
  useEffect(() => {
    if (baselineRevision !== undefined) onRevision(Math.max(baselineRevision, conversation.revision));
  }, [baselineRevision, conversation.revision, id, onRevision]);
  useLayoutEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    const resize = () => {
      const computed = window.getComputedStyle(input);
      const bound = Number.parseFloat(computed.maxHeight) || 240;
      const minimum = Number.parseFloat(computed.minHeight) || 64;
      input.style.height = "auto";
      input.style.height = `${Math.min(bound, Math.max(minimum, input.scrollHeight))}px`;
      input.style.overflowY = input.scrollHeight > bound ? "auto" : "hidden";
    };
    resize();
    window.addEventListener("resize", resize);
    window.visualViewport?.addEventListener("resize", resize);
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(resize) : null;
    if (input.parentElement) observer?.observe(input.parentElement);
    return () => { window.removeEventListener("resize", resize); window.visualViewport?.removeEventListener("resize", resize); observer?.disconnect(); };
  }, [text, id]);
  useEffect(() => {
    if (!challenge) return;
    const timer = window.setTimeout(() => { setChallenge(null); }, Math.max(0, challenge.expiresAt - Date.now()));
    return () => { window.clearTimeout(timer); };
  }, [challenge]);

  const submit = useCallback(() => {
    if (busy || modelBusy || policyBusy || settingsPending || policyPending || pending || entry?.picking) return;
    void composerController.submit(id, () => {
      void client.invalidateQueries({ queryKey: ["messages", id] });
      void client.invalidateQueries({ queryKey: ["conversations"] });
      void client.invalidateQueries({ queryKey: ["conversation", id] });
    });
  }, [busy, modelBusy, policyBusy, settingsPending, policyPending, pending, entry?.picking, id, client]);
  const onCompositionEnd = useCallback((event: CompositionEvent<HTMLTextAreaElement>) => {
    composingRef.current = false;
    composerController.edit(id, event.currentTarget.value);
  }, [id]);
  const onKeyDown = useCallback((event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || composingRef.current || event.keyCode === 229) return;
    event.preventDefault();
    submit();
  }, [submit]);
  const onForceChallenge = useCallback(() => {
    const token = scope.token;
    if (!forceAvailable || !activeRequestId || !mountRef.current || !cancelRequested) return;
    const requestId = activeRequestId;
    setForceFailure(null);
    void api.forceChallenge(id, requestId).then((response) => {
      if (identityRef.current === token) {
        const issued = Date.parse(response.issued_at);
        const expiresAt = Math.min(Date.now() + 60_000, Number.isFinite(issued) ? issued + 60_000 : Date.now() + 60_000);
        if (expiresAt > Date.now()) setChallenge({ response, conversationId: id, requestId, token, expiresAt });
      }
    }).catch((error: unknown) => {
      if (identityRef.current === token) setForceFailure({ token, message: errorMessage(error) });
    });
  }, [id, activeRequestId, cancelRequested, scope.token, forceAvailable, setChallenge]);
  const currentChallenge = forceAvailable && challenge && challenge.conversationId === id && challenge.requestId === activeRequestId &&
    challenge.token === scope.token ? challenge : null;
  const onForceConfirm = useCallback(() => {
    if (!forceAvailable || !currentChallenge || forceBusy || currentChallenge.expiresAt <= Date.now() || identityRef.current !== currentChallenge.token) return;
    const captured = currentChallenge;
    setForceBusyToken(captured.token);
    setChallenge(null); // Consume once; never keep a challenge across runs or retries.
    void api.forceCancel(captured.conversationId, captured.requestId, { challenge_id: captured.response.challenge_id, confirmed: true })
      .catch((error: unknown) => {
        if (identityRef.current === captured.token) setForceFailure({ token: captured.token, message: errorMessage(error) });
      }).finally(() => {
        if (identityRef.current === captured.token) setForceBusyToken(null);
      });
  }, [currentChallenge, forceBusy, forceAvailable, setChallenge]);
  const quickActions = [
    { title: "添加附件", Icon: Plus, target: "attachment", disabled: busy || pending || !!entry?.picking },
    { title: "选择模型", Icon: SlidersHorizontal, target: "model", disabled: settingsPending },
    { title: "执行模式", Icon: Zap, target: "mode", disabled: policyPending },
  ];

  return (
    <div className="wb-composer" data-busy={busy || pending}>
      {(entry?.conflict || entry?.saveError || busy || entry?.submission?.status === "uncertain" || entry?.submission?.status === "failed" || entry?.pickerError || forceError || cancellation) && <div className="wb-composer-notices">
        {entry?.conflict && <div role="status">
          <p className="wb-error-text">草稿已在其他窗口更新；本地输入已保留。刷新后请选择重新应用或放弃，继续编辑不会覆盖远端草稿。</p>
          <Button variant="ghost" onClick={() => { void composerController.refreshConflict(id); }}>刷新远端草稿</Button>
          {entry.remote && <>
            <p className="wb-hint">远端草稿：{entry.remote.draft_text || "（空）"}</p>
            {entry.remote.draft_quote && <MessageQuote quote={entry.remote.draft_quote} />}
            <Button variant="secondary" onClick={() => { composerController.resolveConflict(id, "reapply"); }}>重新应用本地草稿</Button>
            <Button variant="ghost" onClick={() => { composerController.resolveConflict(id, "discard"); }}>放弃本地草稿</Button>
          </>}
        </div>}
        {entry?.saveError && <p className="wb-error-text" role="status">草稿未保存：{entry.saveError}
          {!entry.conflict && <Button variant="ghost" onClick={() => { void composerController.flush(id); }}>重试保存</Button>}
        </p>}
        {busy && <p className="wb-hint">{cancelRequested ? "正在等待取消生效…" : "本会话有请求进行中，仍可编辑下一条消息。"}</p>}
        {busy && !forceAvailable && <p className="wb-hint" role="status">
          {capabilities.isPending ? "正在确认安全强停能力…" : capabilities.isError ? "无法确认安全强停能力；请使用普通取消。" : "当前客户端不支持安全进程强停；请使用普通取消。"}
        </p>}
        {entry?.submission?.status === "uncertain" && <p className="wb-error-text" role="status">
          发送结果尚未确认，本地输入已保留；为避免重复执行，不会自动重新发送。
          <Button variant="ghost" onClick={() => { void composerController.reconcile(id); }}>检查发送结果</Button>
        </p>}
        {entry?.submission?.status === "failed" && <div className="wb-error-text" role="alert">
          <p>发送失败：{entry.submission.error}{!entry.submission.attachmentMismatch && "；如有附件，请重新选择后发送。"}</p>
          {entry.submission.attachmentMismatch && <>
            <p className="wb-hint">正文和已有附件已保留。选择正文中那个 VI 的实际位置后，再点击发送。</p>
            <Button variant="secondary" disabled={busy || pending || !!entry.picking} onClick={() => {
              if (mountRef.current) void composerController.pick(id, mountRef.current, "file");
            }}>选择目标 VI</Button>
            <Button variant="ghost" disabled={busy || pending || !!entry.picking} onClick={() => {
              if (mountRef.current) void composerController.pick(id, mountRef.current, "folder");
            }}>选择源文件夹</Button>
          </>}
        </div>}
        {entry?.pickerError && <p className="wb-error-text" role="alert">选择文件失败：{entry.pickerError}</p>}
        {forceError && <p className="wb-error-text" role="alert">停止失败：{forceError}</p>}
        {cancellation && <div role={cancellation.status === "uncertain" || cancellation.status === "failed" ? "alert" : "status"}>
          <p>{cancellation.message}</p>
          {cancellation.status !== "submitting" && <Button variant="ghost" busy={cancellation.checking}
            onClick={() => { if (activeRequestId) void composerController.checkCancellation(id, activeRequestId); }}>检查取消状态</Button>}
        </div>}
      </div>}
      {(attachments.length > 0 || skillIds.length > 0) && <div className="wb-composer-chips" aria-label="附件与技能">
        {attachments.map((chip) => <span key={chip.grant_id} className="wb-chip">
          {chip.kind === "folder" ? <FolderOpen size={12} aria-hidden /> : <File size={12} aria-hidden />}{chip.display_name}
          <button type="button" aria-label={`移除附件 ${chip.display_name}`} onClick={() => { composerController.removeAttachment(id, chip.grant_id); }}>×</button>
        </span>)}
        {skillIds.map((skillId) => <span key={skillId} className="wb-chip wb-skill-chip"><BookOpen size={12} aria-hidden />{skillTitle(skillId)}
          <button type="button" aria-label={`移除技能 ${skillTitle(skillId)}`} onClick={() => composerController.setSkills(id, skillIds.filter((value) => value !== skillId))}>×</button>
        </span>)}
      </div>}
      {entry?.quote && <MessageQuote quote={entry.quote} onRemove={() => composerController.setQuote(id, null)} />}
      <textarea ref={inputRef} className="wb-composer-input" value={text}
        placeholder={busy || pending ? "仍可编辑下一条消息…" : "输入消息；Enter 发送，Shift+Enter 换行"}
        aria-label="消息输入" onChange={(event) => { composerController.edit(id, event.target.value); }}
        onKeyDown={onKeyDown} onCompositionStart={() => { composingRef.current = true; }} onCompositionEnd={onCompositionEnd} rows={2} />
      <div className="wb-composer-toolbar">
        <div className="wb-composer-tools">
          <button type="button" className="wb-composer-summary wb-composer-add" ref={attachmentAnchor} aria-label="添加附件" aria-haspopup="dialog" aria-expanded={attachmentsOpen}
            disabled={busy || pending || !!entry?.picking} onClick={() => setAttachmentsOpen(true)}><Plus size={16} aria-hidden /><span>附件</span></button>
          <button type="button" className="wb-composer-summary wb-composer-icon" ref={actionAnchor} aria-label="快捷操作" title="快捷操作" aria-haspopup="dialog" aria-expanded={actionsOpen}
            onClick={() => { setActionSearch(""); setActionsOpen(true); }}><SquareSlash size={16} aria-hidden /></button>
          <ModelControls busy={busy || pending} onBusy={setModelBusy} triggerRef={modelAnchor} />
        </div>
        <div className="wb-composer-send">
        <ModeControls key={id} conversation={conversation} busy={busy || pending} onBusy={setPolicyBusy} triggerRef={modeAnchor} />
        {busy ? <>
          <Button variant="secondary" onClick={() => { if (activeRequestId) void composerController.requestCancel(id, activeRequestId); }}
            busy={cancellation?.status === "submitting"} disabled={!activeRequestId || !!cancellation}>
            <Square size={14} aria-hidden />取消
          </Button>
          <Button variant="danger" onClick={onForceChallenge} disabled={!forceAvailable || !cancelRequested || forceBusy}>强制停止</Button>
        </> : <Button variant="primary" className="wb-composer-submit" aria-label="发送" title="发送消息" onClick={submit} busy={entry?.submission?.status === "submitting"}
          disabled={!text.trim() || modelBusy || policyBusy || settingsPending || policyPending || !!entry?.picking || pending}><ArrowUp size={18} aria-hidden /></Button>}
        </div>
      </div>
      <Popover open={actionsOpen} anchor={actionAnchor} title="快捷操作" onClose={() => setActionsOpen(false)} width={300} className="wb-composer-popover">
        <label className="wb-popup-search">搜索操作<input type="search" value={actionSearch} onChange={(event) => setActionSearch(event.target.value)} placeholder="筛选操作…" /></label>
        <div className="wb-quick-actions">{quickActions.filter((action) => action.title.includes(actionSearch)).map(({ title, Icon, target, disabled }) =>
          <Button key={title} variant="ghost" disabled={disabled} onClick={() => {
            setActionsOpen(false);
            const trigger = target === "attachment" ? attachmentAnchor : target === "model" ? modelAnchor : modeAnchor;
            trigger.current?.click();
          }}><Icon size={16} aria-hidden />{title}</Button>)}</div>
        {quickActions.every((action) => !action.title.includes(actionSearch)) && <p role="status" className="wb-hint">没有匹配的操作。</p>}
      </Popover>
      <Popover open={attachmentsOpen} anchor={attachmentAnchor} title="添加本地 VI 附件" onClose={() => setAttachmentsOpen(false)} width={300} className="wb-composer-popover">
        <p className="wb-hint">通过原生选择器授权，不上传文件或输入任意路径。</p>
        <Button variant="ghost" disabled={busy || pending || !!entry?.picking} onClick={() => { setAttachmentsOpen(false); if (mountRef.current) void composerController.pick(id, mountRef.current, "file"); }} aria-label="添加文件附件"><File size={16} aria-hidden />选择 VI 文件</Button>
        <Button variant="ghost" disabled={busy || pending || !!entry?.picking} onClick={() => { setAttachmentsOpen(false); if (mountRef.current) void composerController.pick(id, mountRef.current, "folder"); }} aria-label="选择文件夹"><FolderOpen size={16} aria-hidden />选择 VI 文件夹</Button>
      </Popover>
      <ConfirmDialog open={currentChallenge !== null} title="强制停止运行"
        body={currentChallenge ? `以下进行中的工作将被立即中断且无法恢复：${currentChallenge.response.impact}` : ""}
        confirmLabel="强制停止" danger busy={forceBusy} onConfirm={onForceConfirm} onCancel={() => { setChallenge(null); }} />
    </div>
  );
}
