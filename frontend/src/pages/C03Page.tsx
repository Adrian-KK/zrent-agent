import { useEffect, useState } from "react";
import { API_BASE, ApiError, DEV_USER_ID, getRequest, listRequests, S2_USER_ID, type RequestSummary, type ZRentRequest } from "../api/requests";
import { RequestRecord } from "../components/RequestRecord";
import { C03Card } from "../components/C03Card";
import styles from "../components/Workspace.module.css";

type LoadState = { kind: "loading" } | { kind: "error"; message: string } | { kind: "ready"; request: ZRentRequest };

function idFromUrl(): string | null {
  const { pathname, search } = window.location;
  const verificationPath = /^\/verify\/([A-Za-z0-9_-]+)\/?$/.exec(pathname);
  return verificationPath?.[1] ?? new URLSearchParams(search).get("requestId");
}

function PrecheckIndex() {
  const [items, setItems] = useState<RequestSummary[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    void listRequests(["income_precheck"], 10, S2_USER_ID, controller.signal)
      .then((result) => setItems(result.items))
      .catch(() => {
        if (!controller.signal.aborted) setError("暂时无法读取收入预检申请。");
      });
    return () => controller.abort();
  }, []);
  return (
    <section className={styles.precheckIndex} aria-labelledby="precheck-title">
      <header className={styles.serviceIntro}>
        <div>
          <h2 id="precheck-title">收入预检</h2>
          <p>查看现有申请，或在对话中发起新的收入预检。</p>
        </div>
        <a className={styles.servicePrimary} href="/">在对话中发起 <span aria-hidden="true">→</span></a>
      </header>
      {error && <p role="alert">{error}</p>}
      {!error && !items && <p role="status">正在加载申请…</p>}
      {items?.length === 0 && <p>暂无收入预检申请。</p>}
      {items?.map((item) => <RequestRecord key={item.requestId} item={item} />)}
    </section>
  );
}

export function C03Page({ embedded = false, onRequestChange }: { embedded?: boolean; onRequestChange?: () => void }) {
  const requestId = idFromUrl();
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const workspaceIdentity = window.location.pathname === "/status" ||
    new URLSearchParams(window.location.search).get("flow") === "agent";
  const userId = workspaceIdentity ? S2_USER_ID : DEV_USER_ID;

  useEffect(() => {
    if (!requestId) return;
    let cancelled = false;
    getRequest(requestId, userId)
      .then((request) => {
        if (request.action !== "income_precheck") throw new ApiError(422, "wrong_action", "该申请不是收入预检。");
        if (!cancelled) setState({ kind: "ready", request });
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        const message = error instanceof ApiError ? error.message : "连不上后端，请确认 " + API_BASE + " 已启动。";
        setState({ kind: "error", message });
      });
    return () => { cancelled = true; };
  }, [requestId, userId]);

  if (!requestId) return <PrecheckIndex />;

  switch (state.kind) {
    case "loading":
      return <p role="status">正在加载申请…</p>;
    case "error":
      return <p role="alert">加载失败：{state.message}</p>;
    case "ready":
      return (
        <C03Card
          userId={userId}
          embedded={embedded}
          showDevControls={!workspaceIdentity}
          request={state.request}
          onUpdate={(next) => {
            setState((current) => current.kind === "ready" &&
              next.requestId === current.request.requestId && next.version >= current.request.version
                ? { kind: "ready", request: next } : current);
            onRequestChange?.();
          }}
          onRestart={(next) => {
            const url = new URL(window.location.href);
            if (url.pathname.startsWith("/verify/")) url.pathname = "/verify/" + encodeURIComponent(next.requestId);
            else url.searchParams.set("requestId", next.requestId);
            window.history.pushState(null, "", url);
            onRequestChange?.();
            window.dispatchEvent(new PopStateEvent("popstate"));
          }}
        />
      );
  }
}
