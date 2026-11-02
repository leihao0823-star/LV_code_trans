/**
 * 统一 typed HTTP 传输（设计 §6.1/§7.1、§9.1 表）。
 *
 * bearer 只存在当前 JS 内存（session store 持有的 token 由这里读取），
 * 不进 localStorage/query/URL。同源请求显式带 Origin（后端对 unsafe 方法
 * 要求同源 Origin）。每个端点显式解码；非法响应为 protocol_error。
 * 合法非 2xx 保留统一 ApiError；网络失败给
 * 可重试的 network_error（不在 §7.1 表内的客户端侧合成码，仅用于 UI）。
 */

import { API_BASE, type ErrorBody } from "../contracts/api";
import { decodeError, type ResponseDecoder } from "../contracts/responses";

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

function protocolError(status: number): ApiError {
  return new ApiError(status, { code: "protocol_error", message: "本地服务响应格式不兼容，请重新打开工作台",
    retryable: false, request_id: null });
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
  decoder: ResponseDecoder<T>,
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
    if (!decoder.empty) throw protocolError(response.status);
    return decoder.decode(undefined);
  }
  let raw: unknown;
  try {
    const text = await response.text();
    const mediaType = response.headers.get("Content-Type")?.split(";", 1)[0]?.trim().toLowerCase();
    if (mediaType !== "application/json" && !mediaType?.endsWith("+json")) throw new Error("Expected JSON");
    raw = JSON.parse(text) as unknown;
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw protocolError(response.status);
  }
  if (!response.ok) {
    let body: ErrorBody;
    try { body = decodeError(raw); } catch { throw protocolError(response.status); }
    throw new ApiError(response.status, body);
  }
  try {
    if (decoder.empty) throw new Error("Expected empty response");
    return decoder.decode(raw);
  } catch {
    throw protocolError(response.status);
  }
}
