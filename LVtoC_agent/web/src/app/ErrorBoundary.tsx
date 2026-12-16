/**
 * 顶层错误边界（§9.1）：渲染崩溃降级为可操作提示，不白屏。
 * 故障信息只含错误消息摘要；组件 props/state（可能含草稿文本）不入
 * console/上报。
 */

import { TriangleAlert } from "lucide-react";
import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
}

interface State {
  message: string | null;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { message: null };

  static getDerivedStateFromError(error: Error): State {
    return { message: error.message };
  }

  componentDidCatch(_error: Error, info: ErrorInfo): void {
    // 只记录组件栈（不含数据）；错误对象本身不外发。
    void info.componentStack;
  }

  render(): ReactNode {
    if (this.state.message !== null) {
      return (
        <div className="wb-locked"><div className="wb-fatal" role="alert">
          <TriangleAlert size={26} aria-hidden />
          <h1>工作台出现异常</h1>
          <p>界面遇到未处理的错误。你可以刷新页面重试；会话数据保存在本地服务，不会丢失。</p>
          <button type="button" className="wb-button wb-button-primary" onClick={() => {
            window.location.reload();
          }}>
            刷新页面
          </button>
        </div></div>
      );
    }
    return this.props.children;
  }
}
