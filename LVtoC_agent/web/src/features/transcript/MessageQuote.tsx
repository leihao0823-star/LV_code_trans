import { Quote, X } from "lucide-react";
import type { JSX } from "react";
import type { MessageQuoteDto, MessageRecordDto } from "../../contracts/api";

const MAX_QUOTE_CHARS = 6000;
export function messageText(message: MessageRecordDto): string {
  const body = message.payload["content"];
  return typeof body === "string" ? body : typeof message.payload["text"] === "string" ? message.payload["text"] : "";
}
export function quoteFromMessage(message: MessageRecordDto): MessageQuoteDto | null {
  const text = messageText(message);
  if (message.kind !== "message" || (message.role !== "user" && message.role !== "assistant") || !text.trim()) return null;
  return { source_message_id: message.id, role: message.role, content: text.slice(0, MAX_QUOTE_CHARS), truncated: text.length > MAX_QUOTE_CHARS };
}
export function readMessageQuote(value: unknown): MessageQuoteDto | null {
  if (!value || typeof value !== "object") return null;
  const row = value as Record<string, unknown>;
  if (typeof row["source_message_id"] !== "string" || !row["source_message_id"] || row["source_message_id"].length > 128 ||
      (row["role"] !== "user" && row["role"] !== "assistant") || typeof row["content"] !== "string" || !row["content"].trim()) return null;
  return { source_message_id: row["source_message_id"], role: row["role"], content: row["content"].slice(0, MAX_QUOTE_CHARS),
    truncated: row["truncated"] === true || row["content"].length > MAX_QUOTE_CHARS };
}
export function MessageQuote({ quote, onRemove }: { quote: MessageQuoteDto; onRemove?: () => void }): JSX.Element {
  const preview = quote.content.slice(0, 320);
  return <section className="wb-message-quote" aria-label="引用内容">
    <header><Quote size={14} aria-hidden /><span>引用 · {quote.role === "user" ? "你" : "助手"}</span>
      {onRemove && <button type="button" aria-label="移除引用" title="移除引用" onClick={onRemove}><X size={15} aria-hidden /></button>}
    </header>
    <p>{preview}{quote.content.length > preview.length ? "…" : ""}</p>
    {quote.content.length > preview.length && <details><summary>展开引用</summary><p>{quote.content}</p></details>}
    {quote.truncated && <small>引用已截断；原消息保持完整。</small>}
  </section>;
}
