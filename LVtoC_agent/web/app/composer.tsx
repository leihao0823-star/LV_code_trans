"use client";

import type { KeyboardEvent, RefObject } from "react";
import type { useAgentChat } from "./chat-state";

type Chat = ReturnType<typeof useAgentChat>;
const size = (bytes: number) => bytes < 1024 ? `${bytes} B` : `${Math.ceil(bytes / 1024)} KB`;

export function Composer({ chat, textareaRef, fileRef }: {
  chat: Chat;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  fileRef: RefObject<HTMLInputElement | null>;
}) {
  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void chat.send();
    }
  };

  return (
    <footer className="composer-wrap">
      {!chat.isConfigured && (
        <button className="notice" onClick={() => chat.setSettingsOpen(true)}>
          <b>模型尚未接入</b><span>配置后即可开始对话</span><i>→</i>
        </button>
      )}
      <div className="composer">
        {!!chat.attachments.length && (
          <div className="files">
            {chat.attachments.map((file) => (
              <span key={file.name}>
                <i>TXT</i><b>{file.name}</b><small>{size(file.size)}</small>
                <button onClick={() => chat.removeFile(file.name)} aria-label={`移除${file.name}`}>×</button>
              </span>
            ))}
          </div>
        )}
        <textarea
          ref={textareaRef}
          value={chat.draft}
          rows={1}
          placeholder="输入问题、粘贴伪代码，或描述你的转换目标…"
          aria-label="发送给 LV Agent 的消息"
          onChange={(event) => chat.setDraft(event.target.value)}
          onKeyDown={onKeyDown}
        />
        <div className="composer-actions">
          <div>
            <input ref={fileRef} hidden type="file" multiple accept=".txt,.md,.json,.py,.c,.h,.hpp,.xml" onChange={chat.addFiles} />
            <button className="attach" onClick={() => fileRef.current?.click()}><span>＋</span>添加上下文</button>
            <small>Enter 发送 · Shift + Enter 换行</small>
          </div>
          {chat.isSending
            ? <button className="send stop" onClick={() => chat.stop()} aria-label="停止生成">■</button>
            : <button className="send" onClick={() => void chat.send()} disabled={!chat.draft.trim() && !chat.attachments.length} aria-label="发送消息">↑</button>}
        </div>
      </div>
      <p className="privacy">对话保存在本机；模型密钥不会写入项目文件。</p>
    </footer>
  );
}
