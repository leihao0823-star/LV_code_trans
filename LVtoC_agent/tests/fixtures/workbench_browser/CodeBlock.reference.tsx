/**
 * 代码块：Shiki 高亮（懒加载、单例），失败回退纯文本。
 * 回退是常规路径而非异常——依赖未装/离线时界面必须照常可读。
 */

import { useEffect, useState, useSyncExternalStore } from "react";
import { useUiStore } from "../../stores/ui";
import { Button } from "../../components/Button";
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

function subscribeSystemTheme(callback: () => void): () => void {
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  media.addEventListener("change", callback);
  return () => media.removeEventListener("change", callback);
}
const systemDark = () => window.matchMedia("(prefers-color-scheme: dark)").matches;

export function CodeBlock({ code, language }: CodeBlockProps): JSX.Element {
  const preference = useUiStore((state) => state.theme);
  const dark = useSyncExternalStore(subscribeSystemTheme, systemDark, () => false);
  const theme = (preference === "system" ? dark : preference === "dark") ? "github-dark" : "github-light";
  const [highlight, setHighlight] = useState<{ code: string; language: string | undefined; theme: string; html: string } | null>(null);
  const [feedback, setFeedback] = useState({ code: "", status: "" });
  const copyStatus = feedback.code === code ? feedback.status : "";
  const copy = async () => {
    if (!navigator.clipboard?.writeText) {
      setFeedback({ code, status: "复制不可用，请手动选择" });
      return;
    }
    try {
      await navigator.clipboard.writeText(code);
      setFeedback({ code, status: "已复制" });
    } catch {
      setFeedback({ code, status: "复制失败，请手动选择" });
    }
  };
  const html = highlight?.code === code && highlight.language === language && highlight.theme === theme ? highlight.html : null;

  useEffect(() => {
    let alive = true;
    const lang = normalizeLanguage(language);
    void loadHighlighter().then((highlighter) => {
      if (!alive || highlighter === null) {
        return; // 保持回退
      }
      try {
        setHighlight({ code, language, theme, html: highlighter.codeToHtml(code, { lang, theme }) });
      } catch {
        // 未知语言等：回退纯文本
      }
    });
    return () => {
      alive = false;
    };
  }, [code, language, theme]);

  return <div className="wb-code-container">
    <header className="wb-code-header"><span>{language ?? "text"}</span>
      <Button variant="ghost" aria-label="复制代码" onClick={() => { void copy(); }}>复制</Button><span role="status">{copyStatus}</span>
    </header>
    {html !== null ? <div className="wb-code-block" tabIndex={0} dangerouslySetInnerHTML={{ __html: html }} /> :
      <pre className="wb-code-block wb-code-plain" tabIndex={0}><code>{code}</code></pre>}
  </div>;
}

function normalizeLanguage(language: string | undefined): string {
  const lang = (language ?? "").trim().toLowerCase();
  return lang === "" ? "text" : lang;
}
