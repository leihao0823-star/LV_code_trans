# LV Agent Web

面向 LabVIEW VI → Python/C 转换的 Agent 对话工作台。

## 本地运行

```powershell
Copy-Item .env.example .env
npm install
npm run dev
```

默认访问 `http://localhost:3000`。

## 模型接入

服务端通过以下环境变量接入任意 OpenAI 兼容模型：

- `LV_TRANS_AI_BASE_URL`
- `LV_TRANS_AI_MODEL`
- `LV_TRANS_AI_API_KEY`
- `LV_AGENT_SYSTEM_PROMPT`（可选）

也可以在页面的“模型设置”中临时填写接口地址、模型和密钥。临时配置只保存在当前标签页的 `sessionStorage`，不会写入项目文件。

## 功能

- 流式回答、停止生成、复制回答
- 本地多会话与对话历史
- 文本、代码和 JSON 附件上下文
- 桌面端与移动端响应式布局
