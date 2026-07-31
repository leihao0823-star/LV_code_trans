"use client";

import { useState } from "react";
import { EMPTY_CONFIG } from "./chat-state";
import type { useAgentChat } from "./chat-state";

type Chat = ReturnType<typeof useAgentChat>;

export function SettingsPanel({ chat }: { chat: Chat }) {
  const [showKey, setShowKey] = useState(false);
  const incomplete = Boolean(chat.config.baseUrl || chat.config.model) && !(chat.config.baseUrl && chat.config.model);
  return (
    <>
      <button className={`scrim ${chat.settingsOpen ? "visible" : ""}`} aria-label="关闭模型设置" onClick={() => chat.setSettingsOpen(false)} />
      <aside className={`settings ${chat.settingsOpen ? "open" : ""}`} aria-hidden={!chat.settingsOpen}>
        <div className="settings-head">
          <span><small>MODEL CONNECTION</small><h2>接入你的大模型</h2></span>
          <button onClick={() => chat.setSettingsOpen(false)} aria-label="关闭模型设置">×</button>
        </div>
        <div className="server-card">
          <i className={`dot ${chat.status.configured ? "online" : ""}`} />
          <span>
            <strong>{chat.status.configured ? "服务端模型已配置" : "服务端尚未配置"}</strong>
            <small>{chat.status.configured ? `${chat.status.model} · ${chat.status.endpoint}` : "可通过环境变量安全注入模型凭据"}</small>
          </span>
        </div>
        <p className="divider">当前标签页临时配置</p>
        <label>
          <span>兼容接口地址</span>
          <input type="url" value={chat.config.baseUrl} placeholder="https://example.com/v1" onChange={(event) => chat.setConfig({ ...chat.config, baseUrl: event.target.value })} />
          <small>支持 OpenAI 风格的 /chat/completions 接口</small>
        </label>
        <label>
          <span>模型名称</span>
          <input value={chat.config.model} placeholder="your-model-name" onChange={(event) => chat.setConfig({ ...chat.config, model: event.target.value })} />
        </label>
        <label>
          <span>API 密钥</span>
          <div className="secret">
            <input type={showKey ? "text" : "password"} value={chat.config.apiKey} placeholder="仅保存在当前标签页" onChange={(event) => chat.setConfig({ ...chat.config, apiKey: event.target.value })} />
            <button onClick={() => setShowKey(!showKey)}>{showKey ? "隐藏" : "显示"}</button>
          </div>
        </label>
        <div className="settings-note">
          <strong>生产环境建议</strong>
          <p>将接口地址、模型名和密钥配置为服务端环境变量。临时配置只存于当前浏览器标签页，关闭后自动清除。</p>
        </div>
        <div className="settings-actions">
          <button onClick={() => chat.setConfig(EMPTY_CONFIG)}>使用服务端配置</button>
          <button className="primary" onClick={() => chat.setSettingsOpen(false)} disabled={incomplete}>保存并使用</button>
        </div>
      </aside>
    </>
  );
}
