const DEFAULT_SYSTEM_PROMPT = `你是 LV Agent，一个面向 LabVIEW 工程师的转换助手。
你的目标是帮助用户理解 VI 数据流，并把它可靠地迁移为 Python 或 C。
回答时优先保持 LabVIEW 的类型、执行顺序、循环、移位寄存器、状态机和错误线语义。
信息不足时明确指出缺失信息；不要假装已经运行、读取或转换了用户没有提供的 VI。
使用清晰、紧凑的中文；代码应放在带语言标记的 Markdown 代码块中。`;

type IncomingMessage = { role: "user" | "assistant"; content: string };

function normalizeEndpoint(baseUrl: string) {
  const parsed = new URL(baseUrl);
  const localHosts = new Set(["localhost", "127.0.0.1", "::1"]);
  if (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && localHosts.has(parsed.hostname))) {
    throw new Error("模型接口必须使用 HTTPS；本机 localhost 可使用 HTTP。");
  }
  const normalized = parsed.toString().replace(/\/+$/, "");
  return normalized.endsWith("/chat/completions") ? normalized : `${normalized}/chat/completions`;
}

function serverConfig() {
  return {
    baseUrl: process.env.LV_TRANS_AI_BASE_URL?.trim() ?? "",
    model: process.env.LV_TRANS_AI_MODEL?.trim() ?? "",
    apiKey: process.env.LV_TRANS_AI_API_KEY?.trim() ?? "",
  };
}

function visibleEndpoint(baseUrl: string) {
  try { return baseUrl ? new URL(baseUrl).host : ""; } catch { return ""; }
}

export async function GET() {
  const config = serverConfig();
  return Response.json({
    configured: Boolean(config.baseUrl && config.model),
    model: config.model,
    endpoint: visibleEndpoint(config.baseUrl),
  });
}

export async function POST(request: Request) {
  let body: { messages?: IncomingMessage[] };
  try {
    body = await request.json();
  } catch {
    return Response.json({ error: "请求内容不是有效 JSON。" }, { status: 400 });
  }

  const messages = (body.messages ?? [])
    .filter((message): message is IncomingMessage =>
      (message.role === "user" || message.role === "assistant") && typeof message.content === "string",
    )
    .slice(-40)
    .map((message) => ({ role: message.role, content: message.content.slice(0, 300_000) }));

  if (!messages.length || messages.at(-1)?.role !== "user") {
    return Response.json({ error: "请先输入一条消息。" }, { status: 400 });
  }

  const server = serverConfig();
  const baseUrl = request.headers.get("x-lv-base-url")?.trim() || server.baseUrl;
  const model = request.headers.get("x-lv-model")?.trim() || server.model;
  const apiKey = request.headers.get("x-lv-api-key")?.trim() || server.apiKey;

  if (!baseUrl || !model) {
    return Response.json({
      error: "模型尚未配置。请在“模型设置”中填写兼容接口地址和模型名称。",
      code: "MODEL_NOT_CONFIGURED",
    }, { status: 503 });
  }

  let endpoint: string;
  try {
    endpoint = normalizeEndpoint(baseUrl);
  } catch (error) {
    return Response.json({ error: error instanceof Error ? error.message : "模型接口地址无效。" }, { status: 400 });
  }

  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream, application/json",
  };
  if (apiKey) headers.Authorization = `Bearer ${apiKey}`;

  let upstream: Response;
  try {
    upstream = await fetch(endpoint, {
      method: "POST",
      headers,
      body: JSON.stringify({
        model,
        messages: [
          { role: "system", content: process.env.LV_AGENT_SYSTEM_PROMPT?.trim() || DEFAULT_SYSTEM_PROMPT },
          ...messages,
        ],
        temperature: 0.2,
        stream: true,
      }),
      signal: request.signal,
    });
  } catch (error) {
    return Response.json({
      error: error instanceof Error ? `无法连接模型：${error.message}` : "无法连接模型。",
    }, { status: 502 });
  }

  if (!upstream.ok) {
    const detail = (await upstream.text()).slice(0, 600);
    return Response.json({ error: `模型服务返回 ${upstream.status}${detail ? `：${detail}` : ""}` }, { status: upstream.status });
  }

  return new Response(upstream.body, {
    status: 200,
    headers: {
      "Content-Type": upstream.headers.get("Content-Type") || "text/event-stream",
      "Cache-Control": "no-cache, no-transform",
      "X-Accel-Buffering": "no",
    },
  });
}
