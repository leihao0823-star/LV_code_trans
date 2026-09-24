/** 统一错误文案提取：ApiError 优先，兜底 Error.message。 */

import { ApiError } from "./http";

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    return error.message;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "未知错误";
}
