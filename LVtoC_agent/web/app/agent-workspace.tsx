"use client";

import { useEffect, useRef, useState } from "react";
import { useAgentChat } from "./chat-state";
import { ChatBody } from "./chat-body";
import { Composer } from "./composer";
import { SettingsPanel } from "./settings-panel";

function ConversationItem({ conversation, active, streaming, onOpen, onDelete, onRename }: {
  conversation: ReturnType<typeof useAgentChat>["conversations"][number];
  active: boolean;
  streaming: boolean;
  onOpen: () => void;
  onDelete: () => void;
  onRename: (title: string) => void;
}) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(conversation.title);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (editing) inputRef.current?.select();
  }, [editing]);

  function commit() {
    onRename(value);
    setEditing(false);
  }

  if (editing) {
    return (
      <form
        className="conversation editing"
        onSubmit={(event) => { event.preventDefault(); commit(); }}
        onBlur={commit}
      >
        <input
          ref={inputRef}
          value={value}
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") { event.preventDefault(); commit(); }
            else if (event.key === "Escape") { setValue(conversation.title); setEditing(false); }
          }}
          aria-label="重命名对话"
        />
      </form>
    );
  }

  return (
    <div className={`conversation ${active ? "active" : ""}`}>
      <button
        onClick={() => { onOpen(); }}
        title={`打开“${conversation.title}”`}
        onDoubleClick={() => setEditing(true)}
      >
        <i>↳</i>
        <span>
          <strong>{conversation.title}</strong>
          <small>{streaming ? <em className="stream-dot" title="正在生成" /> : null}{conversation.messages.length ? `${conversation.messages.length} 条消息` : "等待你的问题"}</small>
        </span>
      </button>
      <button className="rename" title="重命名" aria-label={`重命名${conversation.title}`} onClick={() => { setValue(conversation.title); setEditing(true); }}>✎</button>
      <button className="delete" aria-label={`删除${conversation.title}`} onClick={onDelete}>×</button>
    </div>
  );
}

function TopTitle({ title, onRename }: { title: string; onRename: (title: string) => void }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(title);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setValue(title);
  }, [title]);
  useEffect(() => {
    if (editing) inputRef.current?.select();
  }, [editing]);

  function commit() {
    onRename(value);
    setEditing(false);
  }

  return (
    <span className="top-title-text">
      {editing ? (
        <input
          ref={inputRef}
          className="title-edit"
          value={value}
          onChange={(event) => setValue(event.target.value)}
          onBlur={commit}
          onKeyDown={(event) => {
            if (event.key === "Enter") { event.preventDefault(); commit(); }
            else if (event.key === "Escape") { setValue(title); setEditing(false); }
          }}
          aria-label="重命名对话"
        />
      ) : (
        <strong className="title-name" title="点击重命名" onClick={() => { setValue(title); setEditing(true); }}>{title}</strong>
      )}
      <small>上下文自动保存在当前设备</small>
    </span>
  );
}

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
            <ConversationItem
              key={conversation.id}
              conversation={conversation}
              active={conversation.id === chat.activeId}
              streaming={Boolean(chat.sendingIds[conversation.id])}
              onOpen={() => { chat.setActiveId(conversation.id); setSidebarOpen(false); }}
              onDelete={() => chat.removeConversation(conversation.id)}
              onRename={(title) => chat.renameConversation(conversation.id, title)}
            />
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
            <TopTitle
              title={chat.activeConversation.title}
              onRename={(title) => chat.renameConversation(chat.activeConversation!.id, title)}
            />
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
