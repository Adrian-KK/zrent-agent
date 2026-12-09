import { flowLabel } from "../flowLabels";
import { useLocale } from "../i18n";
import { useEffect, useState } from "react";
import { API_BASE, apiCall, ApiError, DEV_USER_ID, getRequest, listRequests, S2_USER_ID, type RequestSummary, type ZRentRequest } from "../api/requests";
import { RequestRecord } from "../components/RequestRecord";
import { facilityActions, isFacilityAction } from "../api/facilities";
import { MyBookings } from "../components/MyBookings";
import { FacilityTimetable } from "../components/FacilityTimetable";
import { FacilityCard } from "../components/FacilityCard";
import { C03Card } from "../components/C03Card";
import { CredentialClaimPanel } from "../components/CredentialClaimPanel";
import { LoadFailed, LoadingCard, type Notice } from "../components/Feedback";
import styles from "../components/Workspace.module.css";

type LoadState =
  | { kind: "loading" }
  | { kind: "error"; notice: Notice; detail?: string }
  | { kind: "ready"; request: ZRentRequest };

function idFromUrl(): string | null {
  const { pathname, search } = window.location;
  const verificationPath = /^\/verify\/([A-Za-z0-9_-]+)\/?$/.exec(pathname);
  return verificationPath?.[1] ?? new URLSearchParams(search).get("requestId");
}

function RequestIndex({ facility }: { facility: boolean }) {
  const { t } = useLocale();
  const [archiveBusy, setArchiveBusy] = useState(false);
  const [archiveError, setArchiveError] = useState(false);
  const [historyRevision, setHistoryRevision] = useState(0);
  const [items, setItems] = useState<RequestSummary[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    void listRequests(facility ? facilityActions : ["income_precheck"], 10, S2_USER_ID, controller.signal)
      .then((result) => setItems(result.items))
      .catch(() => {
        if (!controller.signal.aborted) setError("暂时无法读取收入预检申请。");
      });
    return () => controller.abort();
  }, [facility, historyRevision]);
  async function clearFinished(id?: string) {
    if (archiveBusy || !window.confirm(id ? t("Remove this finished request?", "移除这条已结束的申请？")
        : t("Remove all finished facility requests from your history? Active bookings and pending requests stay visible.", "移除全部已结束的设施申请？有效预约和待办申请会继续显示。"))) return;
    setArchiveBusy(true); setArchiveError(false);
    try {
      await apiCall("/api/booking-request-history" + (id ? "/" + encodeURIComponent(id) : ""), {method:"DELETE"}, S2_USER_ID);
      setHistoryRevision(n=>n+1);
    } catch {setArchiveError(true);} finally {setArchiveBusy(false);}
  }
  return (
    <section className={styles.precheckIndex} aria-label={facility ? t("Facilities", "设施") : undefined} aria-labelledby={facility ? undefined : "precheck-title"}>
      <header className={styles.serviceIntro}>
        <div>
          {!facility && <h2 id="precheck-title">{flowLabel("收入预检")}</h2>}
          <p>{facility ? t("Choose a time, then review the booking and approve it with your Residence credential.", "选择时段后，在确认卡核对预约，并使用居住凭证授权。") : flowLabel("查看现有申请，或在对话中发起新的收入预检。")}</p>
        </div>
        <a className={styles.servicePrimary} href="/">{flowLabel("在对话中发起")} <span aria-hidden="true">→</span></a>
      </header>
      {facility ? <><MyBookings key={historyRevision} onArchived={() => setHistoryRevision(n => n+1)} /><FacilityTimetable /><h3>{t("My booking requests", "我的预约申请")}</h3></> : <CredentialClaimPanel kind="income" />}
      {error && <p role="alert">{facility ? t("Unable to load your facility requests. Refresh to try again.", "暂时无法读取设施预约，请刷新后重试。") : flowLabel(error)}</p>}
      {!error && !items && <p role="status">{flowLabel("正在加载申请…")}</p>}
      {items?.length === 0 && <p>{facility ? t("No booking requests yet.", "暂无预约申请。") : flowLabel("暂无收入预检申请。")}</p>}
      {facility && !!items?.length && <button className={styles.secondary} disabled={archiveBusy} onClick={()=>void clearFinished()}>{t("Clear finished requests","清空已结束的申请")}</button>}
      {archiveError && <p role="alert">{t("Unable to remove this entry. Refresh to check its status.", "未能移除记录，请刷新核对申请状态。")}</p>}
      {items?.map(item => <div key={item.requestId}><RequestRecord item={item} />
        {facility && ["completed","cancelled","failed","expired","stale_version","slot_conflict"].includes(item.businessStatus) &&
          <button className={styles.textAction} disabled={archiveBusy} onClick={()=>void clearFinished(item.requestId)}>{t("Remove request","移除申请记录")}</button>}
      </div>)}
    </section>
  );
}

export function C03Page({ embedded = false, facility = false, onRequestChange }: { embedded?: boolean; facility?: boolean; onRequestChange?: () => void }) {
  useLocale();
  const requestId = idFromUrl();
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const verifyPath = window.location.pathname.startsWith("/verify/");
  const workspaceIdentity = facility || window.location.pathname === "/status" ||
    new URLSearchParams(window.location.search).get("flow") === "agent";
  const userId = workspaceIdentity ? S2_USER_ID : DEV_USER_ID;

  useEffect(() => {
    if (!requestId) return;
    let cancelled = false;
    setState({ kind: "loading" });
    getRequest(requestId, userId)
      .then((request) => {
        const supported = verifyPath ? (isFacilityAction(request.action) || request.action === "income_precheck")
          : facility ? isFacilityAction(request.action) : request.action === "income_precheck";
        if (!supported) throw new ApiError(422, "wrong_action", "这条申请不是当前页面能办理的类型。");
        if (!cancelled) setState({ kind: "ready", request });
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        // API errors keep their own (plain-language) reason; a network failure gets a calm message and the
        // service address moves into 技术详情.
        if (error instanceof ApiError) setState({ kind: "error", notice: { message: error.message, code: error.code } });
        else setState({ kind: "error", notice: { message: "暂时连不上服务，请稍后刷新。" }, detail: "无法连接 " + API_BASE });
      });
    return () => { cancelled = true; };
  }, [requestId, userId, facility, verifyPath]);

  if (!requestId) return <RequestIndex key={String(facility)} facility={facility} />;
  if (state.kind === "ready" && state.request.requestId !== requestId) return <LoadingCard label={flowLabel("正在加载申请…")} />;

  function update(next: ZRentRequest) {
    setState((current) => current.kind === "ready" && next.requestId === current.request.requestId &&
      next.version >= current.request.version ? { kind: "ready", request: next } : current);
    onRequestChange?.();
  }

  switch (state.kind) {
    case "loading":
      return <LoadingCard label={flowLabel("正在加载申请…")} />;
    case "error":
      return <LoadFailed notice={state.notice} detail={state.detail} />;
    case "ready":
      if (isFacilityAction(state.request.action)) return <FacilityCard key={requestId} request={state.request} userId={userId} embedded={embedded} onUpdate={update} />;
      return (
        <C03Card
          userId={userId}
          embedded={embedded}
          showDevControls={!workspaceIdentity}
          request={state.request}
          onUpdate={update}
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
