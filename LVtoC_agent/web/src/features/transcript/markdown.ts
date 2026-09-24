/**
 * Markdown 渲染的安全辅助（§9.3）：协议过滤 + 外链不带 referrer。
 * Shiki 高亮失败时回退纯文本代码块（不阻塞渲染）。
 */

const SAFE_PROTOCOLS = ["http:", "https:", "mailto:"];

export function safeUrl(url: string): string {
  const trimmed = url.trim();
  if (trimmed === "") {
    return "";
  }
  if (trimmed.startsWith("#") || trimmed.startsWith("/")) {
    return trimmed; // 站内锚点/相对路径
  }
  try {
    const parsed = new URL(trimmed);
    if (SAFE_PROTOCOLS.includes(parsed.protocol)) {
      return parsed.toString();
    }
  } catch {
    return ""; // 无协议裸串（如 "javascript:..." 变体解析失败也拒绝）
  }
  return ""; // javascript:/file:/data: 等一律拒绝
}

export const EXTERNAL_LINK_REL = "noopener noreferrer nofollow";
