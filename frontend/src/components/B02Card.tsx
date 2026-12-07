import { useEffect, useState } from "react";
import { API_BASE, ApiError } from "../api/requests";
import { getResidency, type CredentialStatus, type Residency } from "../api/residency";
import styles from "./C03Card.module.css";
import workspace from "./Workspace.module.css";

const POLL_MS = 3000;

const VIEW: Record<CredentialStatus, { status: string; title: string; body: string; tone: "waiting" | "success" }> = {
  not_started: {
    status: "等待物业确认",
    title: "等待物业确认入住",
    body: "物业确认你已入住后，这里会自动更新，无需刷新页面。",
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

interface Props {
  /** 样例模式：不请求后端，状态由外面给。 */
  fixed?: Residency;
  children?: React.ReactNode;
}

export function B02Card({ fixed, children }: Props) {
  const [residency, setResidency] = useState<Residency | null>(fixed ?? null);
  const [notice, setNotice] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    if (fixed) setResidency(fixed);
  }, [fixed]);

  const status = residency?.credentialStatus;

  // 未签发时每 3 秒查一次，读到 issued 就停；查询失败不清掉已有的卡。
  useEffect(() => {
    if (fixed || status === "issued") return;
    let stopped = false;
    let inFlight = false; // 每次效果自己带，避免 StrictMode 第一遍的请求挡住第二遍

    async function tick() {
      if (inFlight) return;
      inFlight = true;
      try {
        const next = await getResidency();
        if (stopped) return;
        setResidency(next);
        setNotice(null);
        setLoadError(null);
      } catch (err) {
        if (stopped) return;
        const message =
          err instanceof ApiError
            ? `${err.message}（${err.code}）`
            : `连不上后端，请确认 ${API_BASE} 已启动`;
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
      <p role="alert">加载失败：{loadError}</p>
    ) : (
      <p>正在加载入住状态…</p>
    );
  }

  const view = VIEW[residency.credentialStatus];

  return (
    <section className={styles.card} aria-label="入住凭证卡">
      <header className={styles.header}>
        <span className={styles.tag}>入住凭证</span>
        <span className={styles.status}>{view.status}</span>
      </header>

      <h1 className={styles.room}>河畔公寓 · 两居室</h1>
      <p className={styles.roomId}>房源 B02</p>

      <div className={view.tone === "success" ? styles.success : styles.waiting} role="status">
        <strong>{view.title}</strong>
        <span>{view.body}</span>
        {notice && <span>{notice}</span>}
      </div>

      {!fixed && residency.credentialStatus === "issued" && (
        <nav className={workspace.serviceLinks} aria-label="居民服务">
          <a href="/status?view=parking">申请居民停车 ↗</a>
          <a href="/status?view=reviews">发布匿名评价 ↗</a>
        </nav>
      )}
      {children}
    </section>
  );
}
