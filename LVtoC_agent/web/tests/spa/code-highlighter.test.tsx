import { act, render, waitFor } from "@testing-library/react";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createHighlighter } from "shiki";
import { CodeBlock } from "../../src/features/transcript/CodeBlock";
import { useUiStore } from "../../src/stores/ui";

const samples: [string | undefined, string][] = [
  ["python", "def value(x):\n    return f'值={x + 1}' # comment\n"],
  [" PY ", "print('alias')\n"],
  ["c", "#include <stdio.h>\nint main(void) { return 0; }\n"],
  ["json", '{"value": [true, null, 2], "label": "中文"}'],
  ["markdown", "# Heading\n**bold** [link](https://example.invalid)\n"],
  ["md", "```python\nprint(1)\n```\n```c\nint x = 1;\n```\n```json\n{\"x\":1}\n```"],
  ["markdown", "---\ntitle: sample\n---\n<div>HTML</div>\n```javascript\nlet x = 1;\n```\n```yaml\nx: 1\n```"],
  [undefined, "<tag>& plain\n"],
  ["  ", "blank language\n"],
  ["text", "plain\n"],
  ["txt", "plain alias\n"],
  ["plain", "plain alias\n"],
  ["plaintext", "plain alias\n"],
  ["ansi", "\u001b[31mred\u001b[0m\n"],
];

describe("实际高亮引擎兼容", () => {
  let reference: Awaited<ReturnType<typeof createHighlighter>>;
  beforeAll(async () => {
    reference = await createHighlighter({
      themes: ["github-light", "github-dark"],
      langs: ["python", "c", "json", "markdown", "text"],
    });
  });
  afterAll(() => { reference.dispose(); });

  for (const theme of ["light", "dark"] as const) {
    it.each(samples)(`${theme}: %s 与原宽入口输出一致`, async (language, code) => {
      useUiStore.setState({ theme });
      const { container } = render(<CodeBlock code={code} language={language} />);
      const expected = document.createElement("div");
      expected.innerHTML = reference.codeToHtml(code, {
        lang: (language ?? "").trim().toLowerCase() || "text",
        theme: `github-${theme}`,
      });
      await waitFor(() => {
        expect(container.querySelector(".wb-code-plain")).toBeNull();
        expect(container.querySelector(".wb-code-block")?.innerHTML).toBe(expected.innerHTML);
      });
    });
  }

  it("未知或未装载语言仍回退，更新为已支持语言后恢复", async () => {
    useUiStore.setState({ theme: "light" });
    const { container, rerender } = render(<CodeBlock code="<unsafe>& text" language="unknown-a16" />);
    expect(() => reference.codeToHtml("x", { lang: "unknown-a16", theme: "github-light" })).toThrow();
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector(".wb-code-plain")?.textContent).toBe("<unsafe>& text");
    expect(container.querySelector("unsafe")).toBeNull();
    rerender(<CodeBlock code="print(2)" language="python" />);
    await waitFor(() => expect(container.querySelector(".wb-code-plain")).toBeNull());
    rerender(<CodeBlock code="let x = 1" language="javascript" />);
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector(".wb-code-plain")?.textContent).toBe("let x = 1");
  });
});
