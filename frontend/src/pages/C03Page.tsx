import { useEffect, useState } from "react";
import { ApiError, getRequest, type ZRentRequest } from "../api/requests";
import { C03Card } from "../components/C03Card";

type LoadState =
  | { kind: "no-id" }
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ready"; request: ZRentRequest };

function idFromUrl(): string | null {
  const { pathname, search } = window.location;
  const verificationPath = /^\/verify\/([^/]+)$/.exec(pathname);
  return verificationPath?.[1] ?? new URLSearchParams(search).get("requestId");
}

export function C03Page() {
  const [requestId, setRequestId] = useState<string | null>(idFromUrl);
  const [state, setState] = useState<LoadState>(
    requestId ? { kind: "loading" } : { kind: "no-id" },
  );

  useEffect(() => {
    if (!requestId) return;
    let cancelled = false;
    getRequest(requestId)
      .then((request) => !cancelled && setState({ kind: "ready", request }))
      .catch((err: unknown) => {
        if (cancelled) return;
        const message =
          err instanceof ApiError
            ? `${err.message}（${err.code}）`
            : "连不上后端，请确认 http://127.0.0.1:8000 已启动";
        setState({ kind: "error", message });
      });
    return () => {
      cancelled = true;
    };
  }, [requestId]);

  switch (state.kind) {
    case "no-id":
      return <p>缺少申请编号。请用 /c03?requestId=你的申请编号 打开。</p>;
    case "loading":
      return <p>正在加载申请…</p>;
    case "error":
      return <p role="alert">加载失败：{state.message}</p>;
    case "ready":
      return (
        <C03Card
          request={state.request}
          onUpdate={(next) =>
            // 只接受更新或相同版本，避免迟到的旧响应把卡片改回去。
            setState((s) =>
              s.kind === "ready" && next.version < s.request.version
                ? s
                : { kind: "ready", request: next },
            )
          }
          onRestart={(next) => {
            // 换成新草稿，并把新编号写进地址栏，刷新后还是这一笔。
            window.history.pushState(null, "", `/c03?requestId=${encodeURIComponent(next.requestId)}`);
            setRequestId(next.requestId);
            setState({ kind: "ready", request: next });
          }}
        />
      );
  }
}
