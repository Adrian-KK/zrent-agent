import { flowLabel, roomDisplayName } from "../flowLabels";
import { useLocale } from "../i18n";
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { API_BASE, ApiError } from "../api/requests";
import { getResidency, issueResidency, type Residency } from "../api/residency";
import { formatNotice, LoadFailed, LoadingCard, NoticeDetail, toNotice, type Notice } from "./Feedback";
import { ReportResidency } from "./JourneyProgress";
import { CredentialClaimPanel } from "./CredentialClaimPanel";
import { residencyView } from "./residencyView";
import stage from "./StageTwo.module.css";
import workspace from "./Workspace.module.css";

const POLL_MS = 3000;
const MILESTONES = ["确认入住", "申请签发", "链上登记"];

interface Props {
  fixed?: Residency;
  children?: React.ReactNode;
}

function issueNotice(err: unknown): Notice {
  if (err instanceof ApiError) {
    if (err.code === "not_found_or_not_owned" || err.code === "payment_required") {
      return { message: "当前租约尚无可办理的入住记录。请先查看首月付款是否已确认；如已到账，请联系物业核对租约。", code: err.code };
    }
    return { message: err.message, code: err.code };
  }
  return { message: "未能确认提交结果。请先刷新签发进度；若仍显示待申请，再重新提交。" };
}

export function B02Card({ fixed, children }: Props) {
  const { t } = useLocale();
  const [residency, setResidency] = useState<Residency | null>(fixed ?? null);
  const [readError, setReadError] = useState<Notice | null>(null);
  const [issueError, setIssueError] = useState<Notice | null>(null);
  const [checking, setChecking] = useState(false);
  const [issuing, setIssuing] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const latest = useRef<Residency | null>(fixed ?? null);
  const submitLock = useRef(false);
  const generation = useRef(0);
  const manualRefresh = useRef<(() => void) | null>(null);
  const reportResidency = useContext(ReportResidency);

  const apply = useCallback((data: Residency) => {
    latest.current = data;
    setResidency(data);
    setReadError(null);
    if (data.credentialStatus !== "not_started") setIssueError(null);
    reportResidency(data);
  }, [reportResidency]);

  useEffect(() => {
    if (fixed) { apply(fixed); return; }
    const controller = new AbortController();
    let timer: number | undefined;
    let reading = false;
    const completed = () => latest.current?.credentialStatus === "issued" || latest.current?.credentialStatus === "revoked";

    async function read(manual = false) {
      window.clearTimeout(timer);
      if (controller.signal.aborted || reading || (!manual && (document.hidden || completed()))) return;
      if (!submitLock.current) {
        reading = true;
        const atStart = generation.current;
        if (manual) setChecking(true);
        try {
          const data = await getResidency(controller.signal);
          if (!controller.signal.aborted && atStart === generation.current) apply(data);
        } catch (err) {
          if (!controller.signal.aborted && atStart === generation.current) {
            setReadError(toNotice(err, "暂时无法读取最新进度，请稍后重试。"));
          }
        } finally {
          reading = false;
          if (!controller.signal.aborted) setChecking(false);
        }
      }
      if (!controller.signal.aborted && !completed() && !document.hidden) {
        const delay = latest.current?.issuerTrackingEnabled === false ? 30000 : POLL_MS;
        timer = window.setTimeout(() => void read(), delay);
      }
    }

    const visible = () => { if (!document.hidden && !completed()) void read(); };
    manualRefresh.current = () => void read(true);
    document.addEventListener("visibilitychange", visible);
    void read();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", visible);
      manualRefresh.current = null;
    };
  }, [fixed, apply]);

  async function issue() {
    if (submitLock.current || latest.current?.credentialStatus !== "not_started") return;
    submitLock.current = true;
    generation.current++;
    setIssuing(true);
    setIssueError(null);
    try {
      const data = await issueResidency();
      if (manualRefresh.current) {
        apply(data);
        if (data.credentialStatus === "not_started") {
          setIssueError({ message: "服务尚未记录签发申请。请联系物业核对当前入住记录后重试。" });
        }
      }
    } catch (err) {
      if (manualRefresh.current) setIssueError(issueNotice(err));
    } finally {
      submitLock.current = false;
      if (manualRefresh.current) {
        setIssuing(false);
        dialog.current?.close();
        // Reconcile a lost POST response with a read. Retrying progress never submits another issue.
        manualRefresh.current();
      }
    }
  }

  const refreshButton = (
    <button type="button" className={stage.secondary} onClick={() => manualRefresh.current?.()} disabled={checking || issuing}>
      {checking ? flowLabel("正在读取…") : flowLabel("刷新进度")}
    </button>
  );
  if (!residency) {
    return readError ? <>
      <LoadFailed notice={readError} detail={readError.code ? undefined : `无法连接 ${API_BASE}`} variant="residency" />
      {refreshButton}
    </> : <LoadingCard label={flowLabel("正在加载入住状态…")} variant="residency" />;
  }

  const view = residencyView(residency);
  const { credentialStatus, occupancyStatus } = residency;
  const room = occupancyStatus === "confirmed" && residency.roomId ? residency : null;
  const canRequest = credentialStatus === "not_started";
  const issued = credentialStatus === "issued";
  const requestLabel = flowLabel(occupancyStatus === "confirmed" ? "申请居住凭证" : "确认入住并申请凭证");
  const paymentNeeded = issueError?.code === "payment_required" || issueError?.code === "not_found_or_not_owned";

  return (
    <section className={workspace.residencyCard} aria-labelledby="residency-title">
      <header className={workspace.residencyHero}>
        <div>
          <p className={workspace.residencyLabel}>{room ? t(`Residence credential · Unit ${room.roomId}`, `入住凭证 · 房源 ${room.roomId}`) : flowLabel("入住凭证")}</p>
          <h2 id="residency-title">{room?.roomName ? roomDisplayName(room.roomName) : room?.roomId ?? flowLabel("居住凭证办理")}</h2>
        </div>
        <span className={workspace.credentialBadge} data-issued={issued}>{flowLabel(view.badge)}</span>
      </header>
      <ol className={workspace.residencySteps} aria-label={flowLabel("凭证办理步骤")}>
        {MILESTONES.map((milestone, index) => (
          <li key={milestone} aria-current={index === view.step ? "step" : undefined} data-complete={index < view.step}>
            <span aria-hidden="true">{index < view.step ? "✓" : index + 1}</span>{flowLabel(milestone)}
          </li>
        ))}
      </ol>
      <div className={workspace.residencyStatus}>
        <div role="status" aria-live="polite">
          <strong>{flowLabel(view.title)}</strong>
          <p>{flowLabel(view.body)}</p>
          {issued && residency.registrationExplorerUrl && <a className={stage.link} href={residency.registrationExplorerUrl} target="_blank" rel="noreferrer">
            {t("View Residence registration on CCDExplorer ↗", "在 CCDExplorer 查看居住凭证登记交易 ↗")}
          </a>}
        </div>
        {readError && <div role="alert"><p>{flowLabel("暂时无法读取最新进度，已保留上次状态。")}</p><NoticeDetail code={readError.code} /></div>}
        {issueError && canRequest && <div role="alert">
          <p>{formatNotice(issueError)}</p>
          {paymentNeeded && <a className={stage.link} href="/status?view=payment">{flowLabel("查看首月付款 →")}</a>}
          <NoticeDetail code={issueError.code} />
        </div>}
        {!fixed && <div className={stage.actions}>
          {canRequest && <button type="button" className={stage.primary} disabled={issuing}
            onClick={() => dialog.current?.showModal()}>{requestLabel}</button>}
          {refreshButton}
        </div>}
      </div>

      {!fixed && occupancyStatus === "confirmed" && credentialStatus !== "revoked" && (
        <CredentialClaimPanel kind="residence" onRefresh={() => manualRefresh.current?.()} />
      )}
      {!fixed && canRequest && (
        <dialog ref={dialog} className={workspace.intro} aria-labelledby="residency-issue-title" aria-describedby="residency-issue-description"
          onCancel={(event) => { if (submitLock.current) event.preventDefault(); }}
          onClick={(event) => { if (event.target === event.currentTarget && !submitLock.current) event.currentTarget.close(); }}>
          <div className={workspace.introBody}>
            <h2 id="residency-issue-title">{requestLabel}</h2>
            <p id="residency-issue-description">{occupancyStatus === "confirmed"
              ? flowLabel("将为当前已确认的入住记录提交签发申请，之后可在此查看签发登记的进度。")
              : flowLabel("请确认你已实际搬入当前租约的房源。提交后将记录入住并建立签发申请，之后可在此查看登记进度。")}</p>
            <div className={stage.actions}>
              <button type="button" className={stage.primary} onClick={() => void issue()} disabled={issuing}>
                {issuing ? flowLabel("正在提交…") : flowLabel("确认提交申请")}
              </button>
              <button type="button" className={stage.secondary} onClick={() => dialog.current?.close()} disabled={issuing}>{flowLabel("取消")}</button>
            </div>
          </div>
        </dialog>
      )}
      {!fixed && <nav className={workspace.serviceLinks} aria-label={flowLabel("居民服务")}>
        {issued ? <>
          <a href="/status?view=parking">{flowLabel("申请居民停车")} <span aria-hidden="true">→</span></a>
          <a href="/reviews">{t("Community reviews", "社区评价")} <span aria-hidden="true">→</span></a>
          <a href="/status?view=facilities">{t("Book a facility", "预约设施")} <span aria-hidden="true">→</span></a>
        </> : <>
          <span className={workspace.lockedLink} aria-disabled="true">{flowLabel("申请居民停车")}<small>{flowLabel("需持有效居住凭证")}</small></span>
          <a href="/reviews">{t("Community reviews", "社区评价")} <span aria-hidden="true">→</span></a>
          <span className={workspace.lockedLink} aria-disabled="true">{t("Book a facility", "预约设施")}<small>{flowLabel("需持有效居住凭证")}</small></span>
        </>}
      </nav>}
      {children}
    </section>
  );
}
