import { ChevronDown, ChevronUp } from "lucide-react";
import { useId, useState, type JSX } from "react";
import { MarkdownMessage } from "./MarkdownMessage";

export function ReplyBody({ text, streaming = false }: { text: string; streaming?: boolean }): JSX.Element {
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  if (text.length <= 3200 && text.split("\n", 81).length <= 80) return <MarkdownMessage text={text} />;
  // Never parse clipped Markdown as a complete link, table or fenced block.
  const head = text.slice(0, Math.min(800, Math.floor(text.length / 2))).split("\n", 12).join("\n").replace(/[\uD800-\uDBFF]$/, "");
  const tail = text.slice(-Math.min(360, Math.floor(text.length / 3))).split("\n").slice(-6).join("\n").replace(/^[\uDC00-\uDFFF]/, "");
  return <div className="wb-long-reply">
    <button type="button" className="wb-reply-toggle" aria-expanded={expanded} aria-controls={id}
      onClick={() => setExpanded(!expanded)}>
      {expanded ? <ChevronUp size={16} aria-hidden /> : <ChevronDown size={16} aria-hidden />}
      {expanded ? "收起长回复" : "展开完整回复"}
      <span>{streaming ? "正在生成" : text.length.toLocaleString("zh-CN") + " 字符"}</span>
    </button>
    <div id={id}>
      {expanded ? <MarkdownMessage text={text} /> : <div className="wb-reply-preview">
        <div>{head}</div><div className="wb-preview-gap">中间内容已折叠</div><div>{tail}</div>
      </div>}
    </div>
  </div>;
}
