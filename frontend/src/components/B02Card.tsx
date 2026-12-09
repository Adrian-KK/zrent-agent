import { useEffect, useRef, useState } from "react";
import { API_BASE, ApiError } from "../api/requests";
import { LoadFailed, LoadingCard, NoticeDetail, toNotice, type Notice } from "./Feedback";
import { getResidency, issueResidency, type CredentialStatus, type Residency } from "../api/residency";
import stage from "./StageTwo.module.css";
import workspace from "./Workspace.module.css";

const POLL_MS = 3000;
const MILESTONES = ["确认签发", "签发居住凭证", "凭证可在钱包查看"];
const ACTIVE_MILESTONE: Record<CredentialStatus, number> = {
  not_started: 0,
  pending_issuance: 1,
  issued: 2,
};

const VIEW: Record<CredentialStatus, { status: string; title: string; body: string; tone: "waiting" | "success" }> = {
  not_started: {
    status: "待签发",
    title: "居住凭证待签发",
    body: "点击“签发”申请居住凭证，是否可以签发由系统核验，签发后这里会自动更新。",
    tone: "waiting",
  },
  pending_issuance: {
    status: "待签发",
    title: "入住已确认，居住凭证待签发",
    body: "物业已确认入住，居住凭证正在签发。签发完成后这里会自动更新，无需刷新页面。",
    tone: "waiting",
  },
  issued: {
    status: "已签发",
    title: "居住凭证已签发",
    body: "你的居住凭证已经签发，可以在钱包里查看。",
    tone: "success",
  },
};

// Keep the backend's own reason and code; the local text is only for transport failures.
function backendNotice(err: unknown, fallback: string): Notice {
  if (err instanceof ApiError) {
    const ownMessage = err.message && !/^Request failed \(HTTP \d+\)$/.test(err.message);
    return { message: ownMessage ? err.message : fallback, code: err.code };
  }
  return { message: fallback };
}

interface Props {
  /** 样例模式：不请求后端，状态由外面给。 */
  fixed?: Residency;
  children?: React.ReactNode;
}

export function B02Card({ fixed, children }: Props) {
  const [residency, setResidency] = useState<Residency | null>(fixed ?? null);
  const [notice, setNotice] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<Notice | null>(null);
  const [issuing, setIssuing] = useState(false);
  const [issueError, setIssueError] = useState<Notice | null>(null);
  const issueDialog = useRef<HTMLDialogElement>(null);
  const autoOpened = useRef(false);
  // Bumped when an issue succeeds, so a GET that started earlier cannot overwrite the fresh result.
  const pollGeneration = useRef(0);

  useEffect(() => {
    if (fixed) setResidency(fixed);
  }, [fixed]);

  const status = residency?.credentialStatus;

  // 付款后进到这里、首次读到 not_started 时自动弹出签发对话框；离开 not_started 就关掉。
  useEffect(() => {
    const dialog = issueDialog.current;
    if (fixed || !dialog) return;
    if (status === "not_started") {
      if (!autoOpened.current && !dialog.open) {
        autoOpened.current = true;
        dialog.showModal();
      }
    } else if (dialog.open) {
      dialog.close();
    }
  }, [fixed, status]);

  function openIssueDialog() {
    setIssueError(null);
    if (!issueDialog.current?.open) issueDialog.current?.showModal();
  }

  async function issue() {
    if (issuing) return;
    setIssuing(true);
    setIssueError(null);
    try {
      const next = await issueResidency();
      pollGeneration.current += 1;
      setResidency(next);
      setNotice(null);
      issueDialog.current?.close();
    } catch (err) {
      // 失败时保留对话框，显示后端给的原因，可以重试。
      setIssueError(backendNotice(err, "暂时连不上服务，请稍后重试。"));
    } finally {
      setIssuing(false);
    }
  }

  // 未签发时每 3 秒查一次，读到 issued 就停；查询失败不清掉已有的卡。
  useEffect(() => {
    if (fixed || status === "issued") return;
    let stopped = false;
    let inFlight = false; // 每次效果自己带，避免 StrictMode 第一遍的请求挡住第二遍

    async function tick() {
      if (inFlight) return;
      inFlight = true;
      const generation = pollGeneration.current;
      try {
        const next = await getResidency();
        if (stopped || generation !== pollGeneration.current) return;
        setResidency(next);
        setNotice(null);
        setLoadError(null);
      } catch (err) {
        if (stopped || generation !== pollGeneration.current) return;
        const message = toNotice(err, "暂时连不上服务，请稍后刷新。");
        // 没读到过状态就整张卡报错；已经有卡就只提示，继续轮询。
        setResidency((r) => {
          if (r) setNotice("暂时没查到最新状态，会自动重试。");
          else setLoadError(message);
          return r;
        });
      } finally {
        inFlight = false;
      }
    }

    void tick();
    const timer = window.setInterval(tick, POLL_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [fixed, status]);

  if (!residency) {
    return loadError ? (
      <LoadFailed notice={loadError} detail={loadError.code ? undefined : `无法连接 ${API_BASE}`} variant="residency" />
    ) : (
      <LoadingCard label="正在加载入住状态…" variant="residency" />
    );
  }

  const view = VIEW[residency.credentialStatus] ?? VIEW.not_started;
  const activeMilestone = ACTIVE_MILESTONE[residency.credentialStatus] ?? ACTIVE_MILESTONE.not_started;
  // 入住确认后后端才返回房源；未确认时显示中性文案，不写死任何房源。
  const room = residency.occupancyStatus === "confirmed" && residency.roomId ? residency : null;

  return (
    <section className={workspace.residencyCard} aria-labelledby="residency-title" aria-label="入住凭证卡">
      <header className={workspace.residencyHero}>
        <div>
          <p className={workspace.residencyLabel}>{room ? `入住凭证 · 房源 ${room.roomId}` : "入住凭证"}</p>
          <h2 id="residency-title">{room ? room.roomName ?? room.roomId : view.title}</h2>
        </div>
        <span className={workspace.credentialBadge} data-issued={view.tone === "success"}>{view.status}</span>
      </header>

      <ol className={workspace.residencySteps} aria-label="凭证办理步骤">
        {MILESTONES.map((milestone, index) => (
          <li key={milestone} aria-current={index === activeMilestone ? "step" : undefined}
            data-complete={index < activeMilestone}>
            <span aria-hidden="true">{index < activeMilestone ? "✓" : index + 1}</span>
            {milestone}
          </li>
        ))}
      </ol>

      <div className={workspace.residencyStatus} role="status">
        <strong>{view.title}</strong>
        <p>{view.body}</p>
        {notice && <p>{notice}</p>}
      </div>

      {!fixed && residency.credentialStatus === "not_started" && (
        <>
          <div className={stage.actions}>
            <button type="button" className={stage.primary} onClick={openIssueDialog} disabled={issuing}>
              {issuing ? "正在签发…" : "签发凭证"}
            </button>
          </div>
          {/* Same native modal pattern as the homepage intro; Esc / backdrop click = 取消. */}
          <dialog ref={issueDialog} className={workspace.intro} aria-labelledby="residency-issue-title"
            onCancel={(event) => { if (issuing) event.preventDefault(); }}
            onClick={(event) => { if (event.target === event.currentTarget && !issuing) event.currentTarget.close(); }}>
            <div className={workspace.introBody}>
              <h2 id="residency-issue-title">是否签发凭证？</h2>
              {issueError && (
                <div className={workspace.feedback} role="alert">
                  {issueError.message}
                  <NoticeDetail code={issueError.code} />
                </div>
              )}
              <div className={stage.actions}>
                <button type="button" className={stage.primary} onClick={() => void issue()} disabled={issuing}>
                  {issuing ? "正在签发…" : "签发"}
                </button>
                <button type="button" className={stage.secondary} onClick={() => issueDialog.current?.close()}
                  disabled={issuing}>
                  取消
                </button>
              </div>
            </div>
          </dialog>
        </>
      )}

      {!fixed && (
        <nav className={workspace.serviceLinks} aria-label="居民服务">
          {/* In-site navigation, so → (not ↗). Before issuance both stay locked, matching the journey bar. */}
          {residency.credentialStatus === "issued" ? (
            <>
              <a href="/status?view=parking">申请居民停车 <span aria-hidden="true">→</span></a>
              <a href="/status?view=reviews">发布匿名评价 <span aria-hidden="true">→</span></a>
            </>
          ) : (
            <>
              <span className={workspace.lockedLink} aria-disabled="true">
                申请居民停车<small>未解锁 · 需先取得居住凭证</small>
              </span>
              <span className={workspace.lockedLink} aria-disabled="true">
                发布匿名评价<small>未解锁 · 需先取得居住凭证</small>
              </span>
            </>
          )}
        </nav>
      )}
      {children}
    </section>
  );
}
