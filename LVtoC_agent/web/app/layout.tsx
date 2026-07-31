import type { Metadata } from "next";
import { headers } from "next/headers";
import "./globals.css";

export async function generateMetadata(): Promise<Metadata> {
  const requestHeaders = await headers();
  const host = requestHeaders.get("x-forwarded-host") ?? requestHeaders.get("host");
  const protocol = requestHeaders.get("x-forwarded-proto") ?? (host?.includes("localhost") ? "http" : "https");
  const origin = host ? `${protocol}://${host}` : "http://localhost:3000";
  const image = `${origin}/og.png`;
  return {
    title: "LV Agent｜VI 转换工作台",
    description: "面向 LabVIEW VI 到 Python / C 转换的专注型 Agent 对话工作台。",
    openGraph: {
      title: "LV Agent｜把复杂的 VI，变成清晰的代码",
      description: "理解数据流、类型与状态语义，协助完成 VI 到代码的迁移。",
      type: "website",
      images: [{ url: image, width: 1680, height: 945, alt: "LV Agent" }],
    },
    twitter: {
      card: "summary_large_image",
      title: "LV Agent｜把复杂的 VI，变成清晰的代码",
      description: "面向 LabVIEW VI 转换的专注型 Agent 工作台。",
      images: [image],
    },
  };
}

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
