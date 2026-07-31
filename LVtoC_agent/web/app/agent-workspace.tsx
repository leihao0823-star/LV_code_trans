"use client";

import { useEffect, useRef, useState } from "react";
import { useAgentChat } from "./chat-state";
import { ChatBody } from "./chat-body";
import { Composer } from "./composer";
import { SettingsPanel } from "./settings-panel";

export function AgentWorkspace() {
  const chat = useAgentChat();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: "smooth" });
  }, [chat.activeConversation?.messages]);

  useEffect(() => {
    const element = textareaRef.current;
    if (!element) return;
    element.style.height = "0px";
    element.style.height = `${Math.min(element.scrollHeight, 180)}px`;
  }, [chat.draft]);

  useEffect(() => {
    const shortcut = (event: globalThis.KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        chat.createConversation();
        textareaRef.current?.focus();
      }
    };
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  });

  if (!chat.ready || !chat.activeConversation) {
    return <main className="boot" role="status"><b>LV</b><span>正在打开工作台</span></main>;
  }

  return (
    <main className="shell">
      <button className={`scrim side-scrim ${sidebarOpen ? "visible" : ""}`} aria-label="关闭会话列表" onClick={() => setSidebarOpen(false)} />
      <aside className={`sidebar ${sidebarOpen ? "open" : ""}`}>
        <div className="brand"><b>LV</b><span><strong>LV Agent</strong><small>VI 转换工作台</small></span></div>
        <button className="new-chat" onClick={() => { chat.createConversation(); setSidebarOpen(false); }}>
          <span>＋</span>新建对话<kbd>⌘ K</kbd>
        </button>
        <p className="side-label">最近对话</p>
        <nav className="conversation-list" aria-label="最近对话">
          {chat.conversations.map((conversation) => (
            <div className={`conversation ${conversation.id === chat.activeId ? "active" : ""}`} key={conversation.id}>
              <button onClick={() => { chat.setActiveId(conversation.id); setSidebarOpen(false); }}>
                <i>↳</i>
                <span><strong>{conversation.title}</strong><small>{conversation.messages.length ? `${conversation.messages.length} 条消息` : "等待你的问题"}</small></span>
              </button>
              <button className="delete" aria-label={`删除${conversation.title}`} onClick={() => chat.removeConversation(conversation.id)}>×</button>
            </div>
          ))}
        </nav>
        <div className="side-foot">
          <span className={`dot ${chat.isConfigured ? "online" : ""}`} />
          <div><strong>{chat.isConfigured ? "Agent 已就绪" : "等待接入模型"}</strong><small>{chat.effectiveModel}</small></div>
          <button onClick={() => chat.setSettingsOpen(true)} aria-label="模型设置">⚙</button>
        </div>
      </aside>

      <section className="workspace">
        <header className="topbar">
          <div className="top-title">
            <button className="menu" onClick={() => setSidebarOpen(true)} aria-label="打开会话列表">☰</button>
            <span><strong>{chat.activeConversation.title}</strong><small>上下文自动保存在当前设备</small></span>
          </div>
          <div className="top-actions">
            <span className="model-chip"><i className={`dot ${chat.isConfigured ? "online" : ""}`} />{chat.effectiveModel}</span>
            <button onClick={() => chat.setSettingsOpen(true)}>模型设置</button>
          </div>
        </header>
        <div className="chat-scroll" ref={scrollRef}>
          <ChatBody chat={chat} textareaRef={textareaRef} />
        </div>
        <Composer chat={chat} textareaRef={textareaRef} fileRef={fileRef} />
      </section>
      <SettingsPanel chat={chat} />
    </main>
  );
}
