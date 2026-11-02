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
  readCodeCopyText?: (code: string) => Promise<string>;
}

export const MarkdownMessage = memo(function MarkdownMessage({
  text, readCodeCopyText,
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
          code({ children }) {
            return <code className="wb-inline-code">{children}</code>;
          },
          pre({ node, children }) {
            // A block is identified by its pre parent, not by language-* (which a plain fence lacks).
            const code = node?.children.find((child) => child.type === "element" && child.tagName === "code");
            if (code?.type !== "element") return <CodeBlock code={childrenToText(children)} language="text" {...(readCodeCopyText ? { readCopyText: () => readCodeCopyText(childrenToText(children)) } : {})} />;
            const classes = code.properties.className;
            const languageClass = Array.isArray(classes) ? classes.find((value) => typeof value === "string" && value.startsWith("language-")) : undefined;
            const language = typeof languageClass === "string" ? languageClass.slice("language-".length) : "text";
            const raw = code.children.map((child) => "value" in child ? child.value : "").join("");
            return <CodeBlock code={raw} language={language} {...(readCodeCopyText ? { readCopyText: () => readCodeCopyText(raw) } : {})} />;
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
