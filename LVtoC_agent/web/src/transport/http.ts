/**
 * 统一 typed HTTP 传输（设计 §6.1/§7.1、§9.1 表）。
 *
 * bearer 只存在当前 JS 内存（session store 持有的 token 由这里读取），
 * 不进 localStorage/query/URL。同源请求显式带 Origin（后端对 unsafe 方法
 * 要求同源 Origin）。非 2xx 一律解析为统一错误体 ApiError；网络失败给
 * 可重试的 network_error（不在 §7.1 表内的客户端侧合成码，仅用于 UI）。
 */

import { API_BASE, type ErrorBody } from "../contracts/api";

export class ApiError extends Error {
  readonly status: number;
  readonly body: ErrorBody;

  constructor(status: number, body: ErrorBody) {
    super(body.message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }

  get code(): string {
    return this.body.code;
  }

  get retryable(): boolean {
    return this.body.retryable;
  }
}

const NETWORK_ERROR: ErrorBody = {
  code: "network_error",
  message: "无法连接本地服务",
  retryable: true,
  request_id: null,
};

export type TokenSource = () => string | null;

let tokenSource: TokenSource = () => null;

/** 由 session store 注册 token 读取器；token 本体仍只在内存。 */
export function setTokenSource(source: TokenSource): void {
  tokenSource = source;
}

/** 当前 bearer（SSE 等非 request() 通道复用同一来源）。 */
export function currentToken(): string | null {
  return tokenSource();
}

export function apiUrl(path: string): string {
  return "".concat(API_BASE, path);
}

function parseErrorBody(raw: unknown): ErrorBody {
  if (
    typeof raw === "object" &&
    raw !== null &&
    "error" in raw &&
    typeof (raw as { error: unknown }).error === "object" &&
    (raw as { error: Record<string, unknown> }).error !== null
  ) {
    const inner = (raw as { error: Record<string, unknown> }).error;
    return {
      code: typeof inner["code"] === "string" ? inner["code"] : "internal",
      message:
        typeof inner["message"] === "string"
          ? inner["message"]
          : "服务返回未知错误",
      retryable: inner["retryable"] === true,
      request_id:
        typeof inner["request_id"] === "string" ? inner["request_id"] : null,
    };
  }
  return {
    code: "internal",
    message: "服务返回了无法解析的错误响应",
    retryable: false,
    request_id: null,
  };
}

export interface RequestOptions {
  method?: string;
  body?: unknown;
  signal?: AbortSignal;
  /** exchange 在拿到 token 前调用。 */
  skipAuth?: boolean;
}

export async function request<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = { Origin: window.location.origin };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (!options.skipAuth) {
    const token = tokenSource();
    if (token !== null) {
      headers["Authorization"] = "Bearer ".concat(token);
    }
  }
  let response: Response;
  try {
    response = await fetch(apiUrl(path), {
      method,
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
      cache: "no-store",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw error;
    }
    throw new ApiError(0, NETWORK_ERROR);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  const text = await response.text();
  const raw: unknown = text === "" ? null : safeJson(text);
  if (!response.ok) {
    throw new ApiError(response.status, parseErrorBody(raw));
  }
  return raw as T;
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}
