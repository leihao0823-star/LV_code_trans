/**
 * 代码块：Shiki 高亮（懒加载、单例），失败回退纯文本。
 * 回退是常规路径而非异常——依赖未装/离线时界面必须照常可读。
 */

import { useEffect, useState } from "react";
import type { JSX } from "react";

interface CodeBlockProps {
  code: string;
  language: string | undefined;
}

type Highlighter = {
  codeToHtml: (code: string, options: { lang: string; theme: string }) => string;
};

let highlighterPromise: Promise<Highlighter | null> | null = null;

function loadHighlighter(): Promise<Highlighter | null> {
  if (highlighterPromise === null) {
    highlighterPromise = import("shiki")
      .then((shiki) =>
        shiki.createHighlighter({
          themes: ["github-light", "github-dark"],
          langs: ["python", "c", "json", "markdown", "text"],
        }),
      )
      .catch(() => null);
  }
  return highlighterPromise;
}

export function CodeBlock({ code, language }: CodeBlockProps): JSX.Element {
  const [html, setHtml] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const lang = normalizeLanguage(language);
    void loadHighlighter().then((highlighter) => {
      if (!alive || highlighter === null) {
        return; // 保持回退
      }
      try {
        const theme = window.matchMedia("(prefers-color-scheme: dark)").matches
          ? "github-dark"
          : "github-light";
        setHtml(highlighter.codeToHtml(code, { lang, theme }));
      } catch {
        // 未知语言等：回退纯文本
      }
    });
    return () => {
      alive = false;
    };
  }, [code, language]);

  if (html !== null) {
    return (
      <pre
        className="wb-code-block"
        dangerouslySetInnerHTML={{ __html: html }}
      />
    );
  }
  return (
    <pre className="wb-code-block wb-code-plain">
      <code>{code}</code>
    </pre>
  );
}

function normalizeLanguage(language: string | undefined): string {
  const lang = (language ?? "").trim().toLowerCase();
  return lang === "" ? "text" : lang;
}
