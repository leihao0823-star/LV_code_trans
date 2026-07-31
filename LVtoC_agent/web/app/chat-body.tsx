"use client";

import type { RefObject } from "react";
import type { useAgentChat } from "./chat-state";
import { MessageContent } from "./message-content";

type Chat = ReturnType<typeof useAgentChat>;

const suggestions = [
  ["理解", "分析 VI 逻辑", "请帮我分析一段 LabVIEW VI 的伪代码，识别数据流、状态和关键依赖。"],
  ["迁移", "规划 C 转换", "请帮我规划一个 VI 到 C 的迁移方案，重点关注类型、循环和状态保持。"],
  ["审查", "检查生成代码", "请审查我生成的代码，找出可能偏离 LabVIEW 行为的边界条件和风险。"],
];

const time = (timestamp: number) => new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit", minute: "2-digit",
}).format(timestamp);

export function ChatBody({ chat, textareaRef }: {
  chat: Chat;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
}) {
  const current = chat.activeConversation!;
  if (!current.messages.length) {
    return (
      <section className="empty">
        <p className="index">01 / LV AGENT</p>
        <div className="hero">
          <div>
            <span className="emblem">LV<i /></span>
            <h1>把复杂的 VI，<br />变成<em>清晰的代码</em></h1>
          </div>
          <p>从程序框图理解到 Python / C 转换，保持数据流、类型和状态语义。你负责目标，我负责把路径说清楚。</p>
        </div>
        <div className="suggestions">
          {suggestions.map(([eyebrow, title, prompt], index) => (
            <button key={title} onClick={() => { chat.setDraft(prompt); textareaRef.current?.focus(); }}>
              <span>0{index + 1}</span><small>{eyebrow}</small><strong>{title}</strong><i>↗</i>
            </button>
          ))}
        </div>
      </section>
    );
  }

  return (
    <section className="messages" aria-live="polite">
      <div className="conversation-head"><span>{time(current.updatedAt)}</span><strong>{current.title}</strong></div>
      {current.messages.map((message) => (
        <article className={`message ${message.role} ${message.error ? "error" : ""}`} key={message.id}>
          <div className="avatar">{message.role === "assistant" ? "LV" : "你"}</div>
          <div className="bubble">
            <div className="meta"><strong>{message.role === "assistant" ? "LV Agent" : "你"}</strong><span>{time(message.createdAt)}</span></div>
            <MessageContent content={message.content} />
            {message.streaming && <span className="caret">▍</span>}
            {message.role === "assistant" && message.content && !message.streaming && (
              <button className="copy" onClick={() => navigator.clipboard.writeText(message.content)}>复制回答</button>
            )}
          </div>
        </article>
      ))}
    </section>
  );
}
