/**
 * Markdown 消息渲染（§9.3）：react-markdown + remark-gfm + rehype-sanitize，
 * 不渲染原始 HTML；链接协议白名单（javascript:/file:/data: 拒绝）；
 * 外链 target=_blank + no-referrer；代码块走 CodeBlock（Shiki/回退）。
 */

import { memo } from "react";
import ReactMarkdown from "react-markdown";
import rehypeSanitize from "rehype-sanitize";
import remarkGfm from "remark-gfm";
import { CodeBlock } from "./CodeBlock";
import { EXTERNAL_LINK_REL, safeUrl } from "./markdown";
import type { JSX } from "react";

interface MarkdownMessageProps {
  text: string;
}

export const MarkdownMessage = memo(function MarkdownMessage({
  text,
}: MarkdownMessageProps): JSX.Element {
  return (
    <div className="wb-markdown">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[rehypeSanitize]}
        urlTransform={safeUrl}
        components={{
          a({ href, children }) {
            return (
              <a href={safeUrl(href ?? "")} target="_blank" rel={EXTERNAL_LINK_REL}>
                {children}
              </a>
            );
          },
          code({ className, children, ...rest }) {
            const isBlock = typeof className === "string" && className.startsWith("language-");
            if (!isBlock) {
              return (
                <code className="wb-inline-code" {...rest}>
                  {children}
                </code>
              );
            }
            const language = className.slice("language-".length);
            const raw = childrenToText(children);
            return <CodeBlock code={raw} language={language} />;
          },
          pre({ children }) {
            return <>{children}</>; // pre 由 CodeBlock 自带
          },
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
});

function childrenToText(children: unknown): string {
  if (typeof children === "string") {
    return children;
  }
  if (Array.isArray(children)) {
    return children.map((child) => childrenToText(child)).join("");
  }
  if (
    typeof children === "object" &&
    children !== null &&
    "props" in children
  ) {
    return childrenToText((children as { props: { children?: unknown } }).props.children);
  }
  return "";
}
