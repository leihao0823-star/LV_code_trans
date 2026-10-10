import { useState, type JSX } from "react";
import { Check, Copy, Quote } from "lucide-react";

/** Historical and streaming messages share actions; copy captures the clicked snapshot. */
export function MessageActions({ text, onQuote }: { text: string; onQuote?: () => void }): JSX.Element {
  const [feedback, setFeedback] = useState({ text: "", status: "" });
  const status = feedback.text === text ? feedback.status : "";
  const copy = async () => {
    if (!navigator.clipboard?.writeText) {
      setFeedback({ text, status: "复制不可用，请手动选择" });
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      setFeedback({ text, status: "已复制" });
    } catch {
      setFeedback({ text, status: "复制失败，请手动选择" });
    }
  };
  return <div className="wb-message-actions" aria-label="消息操作">
    <button type="button" aria-label="复制消息" title="复制整条消息" disabled={!text} onClick={() => { void copy(); }}>
      {status === "已复制" ? <Check size={15} aria-hidden /> : <Copy size={15} aria-hidden />}
    </button>
    {onQuote && <button type="button" aria-label="引用消息" title="引用这条消息" onClick={onQuote}><Quote size={15} aria-hidden /></button>}
    <span className="wb-message-feedback" role="status">{status}</span>
  </div>;
}
