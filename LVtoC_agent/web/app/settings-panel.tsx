"use client";

import { useState } from "react";
import { EMPTY_CONFIG } from "./chat-state";
import type { useAgentChat } from "./chat-state";

type Chat = ReturnType<typeof useAgentChat>;

export function SettingsPanel({ chat }: { chat: Chat }) {
  const [showKey, setShowKey] = useState(false);
  const [warning, setWarning] = useState("");
  /** 仅填了部分字段：允许保存（按字段覆盖服务端配置），但提示未填部分将回退服务端值。 */
  const partial = Boolean(chat.config.baseUrl || chat.config.model) && !(chat.config.baseUrl && chat.config.model);

  function save() {
    const model = chat.config.model.trim();
    const baseUrl = chat.config.baseUrl.trim();
    if (!model && !chat.status.model) {
      setWarning("请填写模型名称（服务端也未配置模型）。");
      return;
    }
    if (baseUrl && !/^https?:\/\//i.test(baseUrl)) {
      setWarning("兼容接口地址必须以 http:// 或 https:// 开头。");
      return;
    }
    // 保存配置：非密钥字段持久化到本浏览器，重开标签页仍生效。
    chat.setConfig({ ...chat.config, model, baseUrl });
    setWarning("");
    chat.setSettingsOpen(false);
  }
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
          <p>将接口地址、模型名和密钥配置为服务端环境变量。保存的配置中接口地址与模型名会保留在本浏览器；API 密钥仅保存在当前标签页，关闭后自动清除。</p>
          {partial ? <p>当前仅填写了部分字段：未填写的字段将使用服务端配置的值。</p> : null}
          {warning ? <p className="settings-warning">{warning}</p> : null}
        </div>
        <div className="settings-actions">
          <button onClick={() => chat.setConfig(EMPTY_CONFIG)}>使用服务端配置</button>
          <button className="primary" onClick={save}>保存并使用</button>
        </div>
      </aside>
    </>
  );
}
