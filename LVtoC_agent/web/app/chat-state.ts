"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { ChangeEvent } from "react";

export type Attachment = { name: string; content: string; size: number };
export type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  createdAt: number;
  streaming?: boolean;
  error?: boolean;
};
export type Conversation = {
  id: string;
  title: string;
  updatedAt: number;
  messages: ChatMessage[];
  /** 用户手动重命名过标题后置位，避免首次发送时被自动标题覆盖 */
  renamed?: boolean;
};
export type ModelConfig = { baseUrl: string; model: string; apiKey: string };
type ServerStatus = { configured: boolean; model: string; endpoint: string };

const STORAGE_KEY = "lv-agent-conversations-v1";
const CONFIG_KEY = "lv-agent-session-config-v1";
/** 保存配置（非密钥部分）持久化到本浏览器；API 密钥仍只存当前标签页。 */
const SAVED_CONFIG_KEY = "lv-agent-saved-config-v1";
export const EMPTY_CONFIG: ModelConfig = { baseUrl: "", model: "", apiKey: "" };

function readSavedConfig(): Partial<ModelConfig> {
  try {
    const raw = localStorage.getItem(SAVED_CONFIG_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as Partial<ModelConfig>;
    return {
      baseUrl: typeof parsed.baseUrl === "string" ? parsed.baseUrl : "",
      model: typeof parsed.model === "string" ? parsed.model : "",
    };
  } catch {
    return {};
  }
}

function newConversation(): Conversation {
  return { id: crypto.randomUUID(), title: "新对话", updatedAt: Date.now(), messages: [] };
}

function streamText(payload: string) {
  if (!payload || payload === "[DONE]") return "";
  try {
    const data = JSON.parse(payload);
    return data.choices?.[0]?.delta?.content ?? data.choices?.[0]?.message?.content ?? data.content ?? data.delta ?? "";
  } catch {
    return "";
  }
}

export function useAgentChat() {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [activeId, setActiveId] = useState("");
  const [draft, setDraft] = useState("");
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [ready, setReady] = useState(false);
  const [config, setConfig] = useState<ModelConfig>(EMPTY_CONFIG);
  const [status, setStatus] = useState<ServerStatus>({ configured: false, model: "", endpoint: "" });
  /** 每个对话独立的“正在生成”标记；sendingIds 供 UI 展示，sendingRef 用于同步防抖 */
  const [sendingIds, setSendingIds] = useState<Record<string, boolean>>({});
  const sendingRef = useRef<Record<string, boolean>>({});
  const abortControllers = useRef(new Map<string, AbortController>());

  const activeConversation = useMemo(
    () => conversations.find((conversation) => conversation.id === activeId),
    [activeId, conversations],
  );
  /** 当前激活对话是否正在生成（供输入框展示停止按钮） */
  const isSending = Boolean(activeConversation && sendingIds[activeConversation.id]);
  const effectiveModel = config.model || status.model || "等待配置模型";
  const isConfigured = Boolean(config.baseUrl && config.model) || status.configured;

  useEffect(() => {
    let initial: Conversation[] = [];
    try {
      const stored = localStorage.getItem(STORAGE_KEY);
      initial = stored ? JSON.parse(stored) : [];
    } catch {
      initial = [];
    }
    if (!initial.length) initial = [newConversation()];
    setConversations(initial);
    setActiveId(initial[0].id);
    try {
      const storedConfig = sessionStorage.getItem(CONFIG_KEY);
      if (storedConfig) {
        setConfig({ ...readSavedConfig(), ...JSON.parse(storedConfig) });
      } else {
        const saved = readSavedConfig();
        if (saved.baseUrl || saved.model) setConfig({ ...EMPTY_CONFIG, ...saved });
      }
    } catch {
      setConfig(EMPTY_CONFIG);
    }
    fetch("/api/chat")
      .then((response) => response.json())
      .then(setStatus)
      .catch(() => undefined)
      .finally(() => setReady(true));
  }, []);

  useEffect(() => {
    if (ready && conversations.length) localStorage.setItem(STORAGE_KEY, JSON.stringify(conversations));
  }, [conversations, ready]);

  useEffect(() => {
    if (!ready) return;
    sessionStorage.setItem(CONFIG_KEY, JSON.stringify(config));
    // 保存配置：非密钥字段落到 localStorage，重开浏览器后仍生效；
    // 密钥只留在当前标签页，绝不写入持久存储。
    try {
      const { baseUrl, model } = config;
      localStorage.setItem(SAVED_CONFIG_KEY, JSON.stringify({ baseUrl: baseUrl.trim(), model: model.trim() }));
    } catch {
      // localStorage 不可用（隐私模式等）时退化为仅会话内有效。
    }
  }, [config, ready]);

  function update(conversationId: string, updater: (conversation: Conversation) => Conversation) {
    setConversations((current) => current.map((conversation) =>
      conversation.id === conversationId ? updater(conversation) : conversation,
    ));
  }

  function createConversation() {
    const conversation = newConversation();
    setConversations((current) => [conversation, ...current]);
    setActiveId(conversation.id);
    setDraft("");
    setAttachments([]);
  }

  function removeConversation(conversationId: string) {
    abortControllers.current.get(conversationId)?.abort();
    abortControllers.current.delete(conversationId);
    delete sendingRef.current[conversationId];
    setSendingIds((current) => {
      if (!(conversationId in current)) return current;
      const next = { ...current };
      delete next[conversationId];
      return next;
    });
    setConversations((current) => {
      const remaining = current.filter((item) => item.id !== conversationId);
      if (!remaining.length) {
        const replacement = newConversation();
        setActiveId(replacement.id);
        return [replacement];
      }
      if (activeId === conversationId) setActiveId(remaining[0].id);
      return remaining;
    });
  }

  function renameConversation(conversationId: string, title: string) {
    const clean = title.trim();
    update(conversationId, (conversation) => ({
      ...conversation,
      title: clean || conversation.title,
      renamed: Boolean(clean),
      updatedAt: Date.now(),
    }));
  }

  async function addFiles(event: ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.target.files ?? []).slice(0, 4);
    const accepted: Attachment[] = [];
    for (const file of files) {
      if (file.size > 256 * 1024) continue;
      accepted.push({ name: file.name, content: await file.text(), size: file.size });
    }
    setAttachments((current) => [...current, ...accepted].slice(0, 4));
    event.target.value = "";
  }

  function stop(conversationId?: string) {
    const id = conversationId ?? activeConversation?.id;
    if (!id) return;
    abortControllers.current.get(id)?.abort();
    abortControllers.current.delete(id);
    delete sendingRef.current[id];
    setSendingIds((current) => {
      if (!(id in current)) return current;
      const next = { ...current };
      delete next[id];
      return next;
    });
  }

  async function send(forcedPrompt?: string) {
    const text = (forcedPrompt ?? draft).trim();
    if ((!text && !attachments.length) || !activeConversation) return;
    const conversationId = activeConversation.id;
    if (sendingRef.current[conversationId]) return;
    if (!isConfigured) {
      setSettingsOpen(true);
      return;
    }
    const files = forcedPrompt ? [] : attachments;
    const fileContext = files.map((file) => `\n\n文件：${file.name}\n\`\`\`\n${file.content}\n\`\`\``).join("");
    const userMessage: ChatMessage = {
      id: crypto.randomUUID(), role: "user", content: `${text}${fileContext}`, createdAt: Date.now(),
    };
    const assistantId = crypto.randomUUID();
    const assistantMessage: ChatMessage = {
      id: assistantId, role: "assistant", content: "", createdAt: Date.now(), streaming: true,
    };
    const requestMessages = [...activeConversation.messages, userMessage]
      .map(({ role, content }) => ({ role, content }));
    update(conversationId, (conversation) => ({
      ...conversation,
      title: conversation.messages.length === 0 && !conversation.renamed
        ? text.slice(0, 22) || files[0]?.name || "文件分析"
        : conversation.title,
      updatedAt: Date.now(),
      messages: [...conversation.messages, userMessage, assistantMessage],
    }));
    setDraft("");
    setAttachments([]);
    sendingRef.current[conversationId] = true;
    setSendingIds((current) => ({ ...current, [conversationId]: true }));
    const controller = new AbortController();
    abortControllers.current.set(conversationId, controller);
    let fullText = "";

    try {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (config.baseUrl) headers["x-lv-base-url"] = config.baseUrl;
      if (config.model) headers["x-lv-model"] = config.model;
      if (config.apiKey) headers["x-lv-api-key"] = config.apiKey;
      const response = await fetch("/api/chat", {
        method: "POST", headers, body: JSON.stringify({ messages: requestMessages }), signal: controller.signal,
      });
      if (!response.ok) {
        const error = await response.json().catch(() => null);
        throw new Error(error?.error || `请求失败（${response.status}）`);
      }
      if ((response.headers.get("content-type") || "").includes("text/event-stream") && response.body) {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() ?? "";
          for (const line of lines) {
            if (!line.startsWith("data:")) continue;
            fullText += streamText(line.slice(5).trim());
            update(conversationId, (conversation) => ({
              ...conversation,
              messages: conversation.messages.map((message) =>
                message.id === assistantId ? { ...message, content: fullText } : message,
              ),
            }));
          }
        }
      } else {
        const data = await response.json();
        fullText = data.choices?.[0]?.message?.content ?? data.content ?? "";
      }
      update(conversationId, (conversation) => ({
        ...conversation,
        updatedAt: Date.now(),
        messages: conversation.messages.map((message) =>
          message.id === assistantId
            ? { ...message, content: fullText || "模型没有返回内容。", streaming: false }
            : message,
        ),
      }));
    } catch (error) {
      const aborted = controller.signal.aborted;
      const errorText = aborted
        ? fullText || "已停止生成。"
        : error instanceof Error ? error.message : "暂时无法连接模型。";
      update(conversationId, (conversation) => ({
        ...conversation,
        messages: conversation.messages.map((message) =>
          message.id === assistantId
            ? { ...message, content: errorText, streaming: false, error: !aborted }
            : message,
        ),
      }));
    } finally {
      abortControllers.current.delete(conversationId);
      delete sendingRef.current[conversationId];
      setSendingIds((current) => {
        if (!(conversationId in current)) return current;
        const next = { ...current };
        delete next[conversationId];
        return next;
      });
    }
  }

  return {
    conversations, activeId, setActiveId, activeConversation,
    createConversation, removeConversation, renameConversation, draft, setDraft,
    attachments, addFiles,
    removeFile: (name: string) => setAttachments((current) => current.filter((file) => file.name !== name)),
    isSending, sendingIds, send, stop, ready, settingsOpen, setSettingsOpen,
    config, setConfig, status, isConfigured, effectiveModel,
  };
}
