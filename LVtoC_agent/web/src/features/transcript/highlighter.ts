import { createHighlighterCore } from "shiki/core";
import { createOnigurumaEngine } from "shiki/engine/oniguruma";
import * as wasm from "shiki/wasm";
import python from "shiki/langs/python.mjs";
import c from "shiki/langs/c.mjs";
import json from "shiki/langs/json.mjs";
import markdown from "shiki/langs/markdown.mjs";
import light from "shiki/themes/github-light.mjs";
import dark from "shiki/themes/github-dark.mjs";

// CodeBlock 的单一懒入口；text 等特殊语言由 core 处理。
export function createCodeHighlighter(): ReturnType<typeof createHighlighterCore> {
  return createHighlighterCore({
    themes: [light, dark],
    langs: [python, c, json, markdown],
    engine: createOnigurumaEngine(wasm),
  });
}
