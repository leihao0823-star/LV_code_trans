/**
 * 输入区（§9.2/§9.3）：草稿防抖 PATCH + 409 冲突保留本地输入；
 * IME 组合中的 Enter 不发送、Shift+Enter 换行；busy 只锁当前会话；
 * 取消/强停（challenge 确认）区分；picker 附件（grant_id）。
 */

import { useMutation } from "@tanstack/react-query";
import { Paperclip, Send, Square, FolderOpen, File } from "lucide-react";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CompositionEvent,
  type KeyboardEvent,
} from "react";
import { Button } from "../../components/Button";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import type {
  ConversationDetailDto,
  ForceChallengeResponse,
  PickerResult,
} from "../../contracts/api";
import { api } from "../../transport/client";
import { ApiError } from "../../transport/http";
import { errorMessage } from "../../transport/errors";
import { useRunsStore } from "../../stores/runs";
import type { JSX } from "react";

const DEBOUNCE_MS = 500;
const ATTACHMENT_PURPOSE = "composer-attachment";
const TARGET_PURPOSE = "conversion-target";
const ACTIONS: Array<{ value: string; label: string }> = [
  { value: "chat", label: "聊天" },
  { value: "convert", label: "转换" },
];

interface ComposerProps {
  conversation: ConversationDetailDto;
  activeRequestId: string | null;
  busy: boolean;
  cancelRequested: boolean;
  onRevision: (revision: number) => void;
}

interface AttachmentChip {
  grant_id: string;
  kind: string;
  display_name: string;
}

export function Composer({
  conversation,
  activeRequestId,
  busy,
  cancelRequested,
  onRevision,
}: ComposerProps): JSX.Element {
  const [text, setText] = useState(conversation.draft_text);
  const [conflict, setConflict] = useState(false);
  const [attachments, setAttachments] = useState<AttachmentChip[]>([]);
  const [action, setAction] = useState("chat");
  const [targetGrant, setTargetGrant] = useState<AttachmentChip | null>(null);
  const [forceChallenge, setForceChallenge] = useState<ForceChallengeResponse | null>(null);
  const [forceBusy, setForceBusy] = useState(false);
  const composingRef = useRef(false);
  // 服务端已保存的基线（revision + 已存文本）：决定是否值得 PATCH 与
  // expected_revision。会话切换时整体重置（见下）。
  const [baseline, setBaseline] = useState({
    revision: conversation.revision,
    text: conversation.draft_text,
  });

  // 会话切换：重置本地草稿与基线。外部 refetch 的草稿/revision 变化不在
  // 这里应用——否则会覆盖正在输入的本地文本；外部冲突经 409 提示。
  // 渲染期对照 conversation.id（props 调整模式，避免 effect 内同步 setState）。
  const [appliedConversationId, setAppliedConversationId] = useState(conversation.id);
  if (conversation.id !== appliedConversationId) {
    setAppliedConversationId(conversation.id);
    setText(conversation.draft_text);
    setBaseline({ revision: conversation.revision, text: conversation.draft_text });
    setConflict(false);
    setAttachments([]);
    setTargetGrant(null);
  }

  // 防抖保存草稿：只 PATCH 真实变化；409 保留本地输入并提示冲突
  useEffect(() => {
    if (text === baseline.text) {
      return;
    }
    const timer = window.setTimeout(() => {
      void api
        .updateDraft(conversation.id, {
          text,
          expected_revision: baseline.revision,
        })
        .then((response) => {
          setBaseline({ revision: response.revision, text });
          onRevision(response.revision);
          setConflict(false);
        })
        .catch((error: unknown) => {
          if (error instanceof ApiError && error.status === 409) {
            setConflict(true); // 本地输入保留，由用户决定覆盖或重取
            return;
          }
          // 网络等失败：不打扰输入，下次变更再试
        });
    }, DEBOUNCE_MS);
    return () => {
      window.clearTimeout(timer);
    };
  }, [text, baseline, conversation.id, onRevision]);

  const send = useMutation({
    mutationFn: (message: string) =>
      api.createRun(conversation.id, {
        message,
        action: action === "chat" ? null : action,
        target: targetGrant === null ? null : targetGrant.grant_id,
        attachment_grant_ids: attachments.map((item) => item.grant_id),
        idempotency_key: null,
      }),
  });

  const beginTail = useRunsStore((state) => state.beginTail);
  const cancel = useMutation({
    mutationFn: () => {
      if (activeRequestId === null) {
        throw new Error("没有进行中的请求");
      }
      return api.cancelRun(conversation.id, activeRequestId);
    },
  });

  const pickFile = useMutation({
    mutationFn: (kind: "file" | "folder") =>
      api.requestPicker({
        kind,
        purpose: kind === "folder" && action === "convert" ? TARGET_PURPOSE : ATTACHMENT_PURPOSE,
        conversation_id: conversation.id,
      }),
  });

  const onCompositionStart = useCallback(() => {
    composingRef.current = true;
  }, []);

  const onCompositionEnd = useCallback((event: CompositionEvent<HTMLTextAreaElement>) => {
    composingRef.current = false;
    setText(event.currentTarget.value);
  }, []);

  const submit = useCallback(() => {
    const message = text.trim();
    if (message === "" || busy || send.isPending) {
      return;
    }
    send.mutate(message, {
      onSuccess: (run) => {
        beginTail(conversation.id, run.request_id, undefined);
        setText("");
        setAttachments([]);
        setTargetGrant(null);
        // 清空服务端草稿（best effort，冲突时下次输入覆盖）
        void api
          .updateDraft(conversation.id, {
            text: "",
            expected_revision: baseline.revision,
          })
          .then((response) => {
            setBaseline({ revision: response.revision, text: "" });
            onRevision(response.revision);
          })
          .catch(() => undefined);
      },
    });
  }, [text, busy, send, conversation.id, beginTail, onRevision, baseline.revision]);

  const onKeyDown = useCallback(
    (event: KeyboardEvent<HTMLTextAreaElement>) => {
      if (event.key !== "Enter") {
        return;
      }
      if (event.shiftKey) {
        return; // Shift+Enter 换行：交给默认行为
      }
      if (event.nativeEvent.isComposing || composingRef.current) {
        return; // IME 组合中的 Enter 是候选确认，不发送
      }
      event.preventDefault();
      submit();
    },
    [submit],
  );

  const onPicked = useCallback(
    (result: PickerResult, kind: string) => {
      const chip: AttachmentChip = {
        grant_id: result.grant_id,
        kind: result.kind,
        display_name: result.display_name,
      };
      if (kind === "folder" && action === "convert") {
        setTargetGrant(chip);
        return;
      }
      setAttachments((current) => [...current, chip]);
    },
    [action],
  );

  const onForceChallenge = useCallback(() => {
    if (activeRequestId === null) {
      return;
    }
    void api
      .forceChallenge(conversation.id, activeRequestId)
      .then(setForceChallenge)
      .catch(() => undefined);
  }, [conversation.id, activeRequestId]);

  const onForceConfirm = useCallback(() => {
    if (forceChallenge === null || activeRequestId === null) {
      return;
    }
    setForceBusy(true);
    void api
      .forceCancel(conversation.id, activeRequestId, {
        challenge_id: forceChallenge.challenge_id,
        confirmed: true,
      })
      .catch(() => undefined)
      .finally(() => {
        setForceBusy(false);
        setForceChallenge(null);
      });
  }, [forceChallenge, conversation.id, activeRequestId]);

  return (
    <div className="wb-composer" data-busy={busy}>
      {(busy || conflict || pickFile.isError || send.isError) && (
        <div className="wb-composer-notices">
          {conflict && (
            <p className="wb-error-text" role="status">
              草稿已在其他窗口更新；本地输入已保留，继续编辑将以本窗口为准。
            </p>
          )}
          {busy && !cancelRequested && (
            <p className="wb-hint">本会话有请求进行中，完成后可继续发送。</p>
          )}
          {busy && cancelRequested && (
            <p className="wb-hint">正在等待取消生效…</p>
          )}
          {send.isError && (
            <p className="wb-error-text" role="alert">发送失败：{errorMessage(send.error)}</p>
          )}
          {pickFile.isError && (
            <p className="wb-error-text" role="alert">选择文件失败：{errorMessage(pickFile.error)}</p>
          )}
        </div>
      )}

      <div className="wb-composer-chips" aria-label="附件">
        {attachments.map((chip) => (
          <span key={chip.grant_id} className="wb-chip">
            {chip.kind === "folder" ? <FolderOpen size={12} aria-hidden /> : <File size={12} aria-hidden />}
            {chip.display_name}
            <button
              type="button"
              aria-label={"移除附件 ".concat(chip.display_name)}
              onClick={() => {
                setAttachments((current) => current.filter((c) => c.grant_id !== chip.grant_id));
              }}
            >
              ×
            </button>
          </span>
        ))}
        {targetGrant !== null && (
          <span className="wb-chip" data-role="target">
            目标：{targetGrant.display_name}
            <button
              type="button"
              aria-label="移除转换目标"
              onClick={() => {
                setTargetGrant(null);
              }}
            >
              ×
            </button>
          </span>
        )}
      </div>

      <div className="wb-composer-toolbar">
        <label className="wb-composer-action">
          动作
          <select
            value={action}
            onChange={(event) => {
              setAction(event.target.value);
            }}
            disabled={busy}
          >
            {ACTIONS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <Button
          variant="ghost"
          disabled={busy || pickFile.isPending}
          busy={pickFile.isPending && pickFile.variables === "file"}
          onClick={() => {
            pickFile.mutate("file", { onSuccess: (r) => onPicked(r, "file") });
          }}
          aria-label="添加文件附件"
        >
          <Paperclip size={14} aria-hidden />
          文件
        </Button>
        <Button
          variant="ghost"
          disabled={busy || pickFile.isPending}
          busy={pickFile.isPending && pickFile.variables === "folder"}
          onClick={() => {
            pickFile.mutate("folder", { onSuccess: (r) => onPicked(r, "folder") });
          }}
          aria-label="选择文件夹"
        >
          <FolderOpen size={14} aria-hidden />
          文件夹
        </Button>
        <span className="wb-composer-spacer" />
        {busy ? (
          <>
            <Button variant="secondary" onClick={() => {
              cancel.mutate();
            }} busy={cancel.isPending}>
              <Square size={14} aria-hidden />
              取消
            </Button>
            <Button variant="danger" onClick={onForceChallenge} disabled={!cancelRequested}>
              强制停止
            </Button>
          </>
        ) : (
          <Button variant="primary" onClick={submit} busy={send.isPending} disabled={text.trim() === ""}>
            <Send size={14} aria-hidden />
            发送
          </Button>
        )}
      </div>

      <textarea
        className="wb-composer-input"
        value={text}
        placeholder={busy ? "等待当前请求结束（草稿仍可编辑）…" : "输入消息；Enter 发送，Shift+Enter 换行"}
        aria-label="消息输入"
        aria-disabled={busy || undefined}
        onChange={(event) => {
          setText(event.target.value);
        }}
        onKeyDown={onKeyDown}
        onCompositionStart={onCompositionStart}
        onCompositionEnd={onCompositionEnd}
        rows={4}
      />

      <ConfirmDialog
        open={forceChallenge !== null}
        title="强制停止运行"
        body={
          forceChallenge === null
            ? ""
            : "以下进行中的工作将被立即中断且无法恢复：".concat(
                forceChallenge.impact.join("；"),
              )
        }
        confirmLabel="强制停止"
        danger
        busy={forceBusy}
        onConfirm={onForceConfirm}
        onCancel={() => {
          setForceChallenge(null);
        }}
      />
    </div>
  );
}
