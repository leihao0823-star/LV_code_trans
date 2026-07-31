"use client";

export function MessageContent({ content }: { content: string }) {
  const blocks = content.split(/(```[\s\S]*?```)/g).filter(Boolean);
  return (
    <div className="message-content">
      {blocks.map((block, index) => {
        if (block.startsWith("```")) {
          const raw = block.slice(3, -3);
          const firstBreak = raw.indexOf("\n");
          const language = firstBreak > 0 ? raw.slice(0, firstBreak).trim() : "code";
          const code = firstBreak > 0 ? raw.slice(firstBreak + 1) : raw;
          return (
            <div className="code-block" key={`${index}-${language}`}>
              <div className="code-head">
                <span>{language || "code"}</span>
                <button type="button" onClick={() => navigator.clipboard.writeText(code)}>复制</button>
              </div>
              <pre><code>{code.trim()}</code></pre>
            </div>
          );
        }
        return block.split("\n").map((line, lineIndex) => (
          <p key={`${index}-${lineIndex}`}>{line || "\u00a0"}</p>
        ));
      })}
    </div>
  );
}
