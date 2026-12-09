import { flowLabel, roomDisplayName } from "../flowLabels";
import { CredentialClaimPanel } from "./CredentialClaimPanel";
import { getLocale, useLocale } from "../i18n";
import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  createDraft,
  getProofRequest,
  getRequest,
  postConsent,
  postPresentation,
  postWalletOutcome,
  type ProofRequest,
  type WalletOutcome,
  type ZRentRequest,
} from "../api/requests";
import { requestIncomeProof } from "../wallet/concordium";
import { Deadline, formatNotice, NoticeDetail, toNotice, type Notice } from "./Feedback";
import styles from "./C03Card.module.css";

// 状态文案先放在这里，后续接进聊天页面时再抽到 shared/。
const STATUS_LABEL: Record<string, string> = {
  awaiting_confirmation: "等待你确认",
  awaiting_proof: "等待钱包",
  completed: "已完成",
  expired: "已过期",
  failed: "未通过验证",
};

const EXPIRED_TEXT = "本次证明请求已过期，请重新发起申请";

function money(value: number, currency: string): string {
  return new Intl.NumberFormat(getLocale(), { style: "currency", currency, maximumFractionDigits: 0 }).format(value);
}

function newKey(): string {
  return `c03-consent-${crypto.randomUUID().replace(/-/g, "")}`;
}

// 同一次确认重试要复用同一个 Idempotency-Key：按「申请 + 版本」存在 sessionStorage，
// 刷新页面后再点也不会重复创建确认操作。
function consentKey(requestId: string, version: number): string {
  const storageKey = `zrent:c03:consent:${requestId}:${version}`;
  try {
    const saved = sessionStorage.getItem(storageKey);
    if (saved) return saved;
    const fresh = newKey();
    sessionStorage.setItem(storageKey, fresh);
    return fresh;
  } catch {
    return newKey();
  }
}

interface Props {
  userId: string;
  showDevControls: boolean;
  embedded: boolean;
  request: ZRentRequest;
  onUpdate: (next: ZRentRequest) => void;
  // 用户点「重新发起申请」后，页面换成新草稿。
  onRestart: (next: ZRentRequest) => void;
}

type View = "expired" | "not_obtained" | "verified" | "failed" | "confirm" | "waiting" | "other";

function viewOf(r: ZRentRequest): View {
  if (r.proofStatus === "expired" || r.businessStatus === "expired") return "expired";
  if (r.proofStatus === "proof_not_obtained") return "not_obtained";
  if (r.proofStatus === "verified") return "verified";
  if (r.proofStatus === "verification_failed") return "failed";
  if (r.nextAction === "open_confirm_card") return "confirm";
  // service_error 时挑战还没消费，申请仍可在有效期内重试，所以也算「等待钱包」。
  if (r.nextAction === "open_wallet" || r.proofStatus === "service_error") return "waiting";
  return "other";
}

export function C03Card({ userId, showDevControls, embedded, request, onUpdate, onRestart }: Props) {
  const { t } = useLocale();
  const { data } = request;
  const Heading = embedded ? "h3" : "h1";
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<Notice | null>(null);
  const [walletNotice, setWalletNotice] = useState<string | null>(null);
  const [proof, setProof] = useState<ProofRequest | null>(null);

  const onboarding = useRef<HTMLDetailsElement>(null);
  const proofButton = useRef<HTMLButtonElement>(null);
  const view = viewOf(request);
  const oldIssuer = typeof data.registryIndex === "number" && typeof data.claimRegistryIndex === "number"
    && data.registryIndex !== data.claimRegistryIndex;
  const status = STATUS_LABEL[request.businessStatus] ?? request.businessStatus;

  // 始终拿到最新的 request / onUpdate，给定时器回调用。
  const latest = useRef({ request, onUpdate });
  latest.current = { request, onUpdate };

  // 进入「等待钱包」时（包括刷新后恢复）读取本次挑战，用于展示到期时间。
  useEffect(() => {
    if (view !== "waiting") return;
    let cancelled = false;
    getProofRequest(request.requestId, userId)
      .then((p) => !cancelled && setProof(p))
      .catch(() => !cancelled && setProof(null));
    return () => {
      cancelled = true;
    };
  }, [view, request.requestId, userId]);

  // 到期提示：到点后用原 requestId 回读。后端是读取时才标记过期，
  // 所以略晚一点读，没变化就隔几秒再读，最多 5 次。
  const deadline =
    view === "waiting" ? proof?.expiresAt : view === "confirm" ? data.expiresAt : undefined;
  useEffect(() => {
    if (!deadline) return;
    let cancelled = false;
    let timer: number | undefined;
    const check = async (attempt: number) => {
      try {
        const next = await getRequest(latest.current.request.requestId, userId);
        if (cancelled) return;
        if (viewOf(next) === "expired" || next.version > latest.current.request.version) {
          latest.current.onUpdate(next);
          return;
        }
      } catch {
        /* 下一轮再试 */
      }
      if (!cancelled && attempt < 5) timer = window.setTimeout(() => check(attempt + 1), 2000);
    };
    const wait = Math.max(new Date(deadline).getTime() - Date.now(), 0) + 500;
    timer = window.setTimeout(() => check(1), wait);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [deadline, userId]);

  // 409 / 410 说明原申请的状态变了：查回原申请，用最新状态更新原卡。
  async function recover(err: unknown): Promise<boolean> {
    if (err instanceof ApiError && (err.status === 409 || err.status === 410)) {
      try {
        onUpdate(await getRequest(request.requestId, userId));
        return true;
      } catch {
        return false;
      }
    }
    return false;
  }

  function show(err: unknown) {
    setError(toNotice(err, "连不上后端，请稍后重试"));
  }

  // 打开钱包出证，并按结果更新原卡。挑战每次都从后端现读，不依赖页面里的缓存。
  async function openWallet(requestId: string) {
    setBusy("wallet");
    setError(null);
    setWalletNotice(null);
    try {
      let challenge: ProofRequest;
      try {
        challenge = await getProofRequest(requestId, userId);
      } catch (err) {
        if (!(await recover(err))) show(err);
        return;
      }
      setProof(challenge);

      const result = await requestIncomeProof(challenge);
      switch (result.kind) {
        case "unavailable":
          setWalletNotice("没有检测到 Concordium 浏览器钱包，请先安装并启用后再试。");
          return;
        case "error":
          // 通用报错只在本地提示，不上报，也绝不说成「收入不足」。
          setWalletNotice("钱包未能生成证明，请检查钱包后重试。");
          return;
        case "cancelled":
          onUpdate(await postWalletOutcome(requestId, "user_cancelled", userId));
          return;
        case "presentation":
          onUpdate(await postPresentation(requestId, result.presentation, userId));
          return;
      }
    } catch (err) {
      if (await recover(err)) return;
      // 验证服务不可用：后端已把原申请改成 service_error，回读后原卡会显示重试。
      if (err instanceof ApiError && err.status === 503) {
        try {
          onUpdate(await getRequest(requestId, userId));
        } catch {
          /* 保留下面的提示 */
        }
        setWalletNotice("Concordium 验证服务暂不可用，原申请已保留，请稍后重试。");
        return;
      }
      show(err);
    } finally {
      setBusy(null);
    }
  }

  async function confirm() {
    setBusy("confirm");
    setError(null);
    let next: ZRentRequest;
    try {
      next = await postConsent(
        request.requestId,
        request.version,
        consentKey(request.requestId, request.version),
        { userId },
      );
      onUpdate(next);
    } catch (err) {
      if (!(await recover(err))) show(err);
      setBusy(null);
      return;
    }
    setBusy(null);
    // 确认成功后直接打开钱包。
    if (next.nextAction === "open_wallet") await openWallet(next.requestId);
  }

  // 钱包给出的非出证结果。真钱包接入后也走这里。
  async function reportOutcome(outcome: WalletOutcome) {
    setBusy(outcome);
    setError(null);
    setWalletNotice(null);
    try {
      onUpdate(await postWalletOutcome(request.requestId, outcome, userId));
    } catch (err) {
      if (!(await recover(err))) show(err);
    } finally {
      setBusy(null);
    }
  }

  async function restart(requireCurrentIssuer = false) {
    setBusy("restart");
    setError(null);
    try {
      if (requireCurrentIssuer && oldIssuer && !(await getRequest(request.requestId, userId)).data.canRestartWithClaimIssuer) {
        setError({message: t("Finish saving the test income credential in this browser, then try again.", "请先在此浏览器完成测试收入凭证的领取和保存，再重试。")});
        return;
      }
      onRestart(await createDraft(data.roomId ?? "", userId));
    } catch (err) {
      show(err);
    } finally {
      setBusy(null);
    }
  }

  function continueAfterClaim() {
    if (oldIssuer || view === "expired" || view === "failed" || view === "not_obtained") {
      void restart(true);
      return;
    }
    if (onboarding.current) onboarding.current.open = false;
    proofButton.current?.focus();
  }

  const needsProof = ["confirm", "waiting", "expired", "failed", "not_obtained"].includes(view);
  return (<div className={embedded ? styles.inPanel : styles.incomePage}>
    {needsProof && <aside className={styles.walletGuide} aria-label={t("Income credential setup", "收入凭证设置")}>
      <p>{t("Use the Testnet wallet that holds your active ZRent income credential. First visit? Claim the sample credential before opening the proof request.", "请使用持有有效 ZRent 收入凭证的测试网钱包。首次使用时，先领取演示凭证，再打开出证请求。")}</p>
      {oldIssuer && <p>{t(`This request uses registry ${data.registryIndex}. The demo issues from ${data.claimRegistryIndex}. After saving a new credential, start a new request for this room.`, `这张申请使用登记表 ${data.registryIndex}，当前演示凭证由 ${data.claimRegistryIndex} 签发。保存新凭证后，请为这套房源新建申请。`)}</p>}
      <details ref={onboarding}>
        <summary>{t("Get a test income credential", "领取测试收入凭证")}</summary>
        <CredentialClaimPanel kind="income" userId={userId} incomeNext={{
          label: oldIssuer || !["confirm", "waiting"].includes(view)
            ? t("Start a new pre-check for this room", "为这套房源发起新预检")
            : t("Continue this pre-check", "继续这张预检申请"),
          onClick: continueAfterClaim, disabled: busy !== null,
        }} />
      </details>
      {oldIssuer && data.canRestartWithClaimIssuer === true && (view === "waiting" || view === "confirm") && <button type="button" disabled={busy !== null}
        onClick={() => void restart(true)}>{t("I saved the new credential · Start a new pre-check", "已保存新凭证，发起新预检")}</button>}
    </aside>}
    <section className={(embedded ? styles.embedded : styles.card) + " " + styles.confirmation} aria-label={flowLabel("收入预检卡")}>
      <header className={styles.header}>
        <span className={styles.tag}>{flowLabel("收入预检")}</span>
        <span className={styles.status}>{flowLabel(status)}</span>
      </header>

      <Heading className={styles.room}>{data.roomName ? roomDisplayName(data.roomName) : data.roomId ?? flowLabel("房源")}</Heading>
      <p className={styles.roomId}>{flowLabel("房源")} {data.roomId ?? "-"}</p>

      <dl className={styles.rows}>
        <div>
          <dt>{flowLabel("月租")}</dt>
          <dd>{money(data.monthlyRent ?? 0, data.currency ?? "USD")}</dd>
        </div>
        <div>
          <dt>{flowLabel("月收入门槛")}</dt>
          <dd className={styles.threshold}>
            {money(data.minimumMonthlyIncome ?? 0, data.currency ?? "USD")} {flowLabel("/ 月")}
          </dd>
        </div>
      </dl>

      <p className={styles.note}>{flowLabel("只证明你的月收入达到门槛，不会交出收入金额或证件原件。")}</p>

      {view === "confirm" && (
        <button className={styles.confirm} type="button" ref={proofButton} onClick={confirm} disabled={busy !== null}>
          {busy === "confirm" ? flowLabel("正在确认…") : flowLabel("确认并打开钱包")}
        </button>
      )}

      {view === "waiting" && (
        <>
          <div className={styles.waiting} role="status">
            <strong>{flowLabel("等待钱包")}</strong>
            <span>
              {flowLabel("请在 Concordium 钱包中完成出证")}{proof ? flowLabel("，本次请求有效至") + " " : t(".", "。")}
              {proof && <Deadline iso={proof.expiresAt} />}
            </span>
            {request.proofStatus === "user_cancelled" && <span>{flowLabel("你刚刚取消了钱包出证，可以重新打开钱包。")}</span>}
            {request.proofStatus === "service_error" && (
              <span>{flowLabel("Concordium 验证服务暂不可用，原申请已保留，可以稍后重试。")}</span>
            )}
            {walletNotice && <span>{flowLabel(walletNotice)}</span>}
          </div>
          <button
            className={styles.confirm}
            type="button"
            ref={proofButton}
            onClick={() => openWallet(request.requestId)}
            disabled={busy !== null}
          >
            {busy === "wallet" ? flowLabel("请在钱包中确认…") : flowLabel("打开钱包")}
          </button>

          {import.meta.env.DEV && showDevControls && (
            <details className={styles.dev}>
              <summary>{flowLabel("联调操作（仅开发环境）")}</summary>
              <div className={styles.devButtons}>
                <button type="button" disabled={busy !== null} onClick={() => reportOutcome("proof_not_obtained")}>
                  {flowLabel("记录未取得合格证明")}
                </button>
                <button type="button" disabled={busy !== null} onClick={() => reportOutcome("user_cancelled")}>
                  {flowLabel("记录用户取消")}
                </button>
                <button
                  type="button"
                  disabled={busy !== null}
                  onClick={() => setWalletNotice("钱包出了点问题，请稍后重试。")}
                >
                  {flowLabel("模拟钱包报错")}
                </button>
              </div>
            </details>
          )}
        </>
      )}

      {view === "not_obtained" && (
        <>
          <div className={styles.result} role="status">
            <strong>{flowLabel("未取得合格证明")}</strong>
            <span>{t("No qualifying proof was received for this request. Check the wallet account and credential issuer before trying again.", "本次申请未收到合格证明。请核对钱包账号和凭证发行方后重试。")}</span>
          </div>
          {request.nextAction === "choose_another_room" && (
            <a className={styles.link} href="/">{flowLabel("返回对话查找其他房源")}</a>
          )}
        </>
      )}

      {view === "verified" && (
        <>
          <div className={styles.success} role="status">
            <strong>{flowLabel("已通过验证")}</strong>
            <span>{flowLabel("你的月收入达到了这套房源的门槛。下一步可完成首月测试租金付款，再由物业确认入住。")}</span>
          </div>
          {data.roomId && (
            <a
              className={styles.confirm}
              href={`/status?view=payment&requestId=${encodeURIComponent(request.requestId)}&roomId=${encodeURIComponent(data.roomId)}`}
            >
              {flowLabel("继续测试网付款")}
            </a>
          )}
        </>
      )}

      {(view === "expired" || view === "failed") && (
        <>
          <div className={styles.expired} role="status">
            <strong>{view === "expired" ? flowLabel(EXPIRED_TEXT) : flowLabel("证明未通过验证，请重新发起申请")}</strong>
          </div>
          {/* 钱包弹窗挂起时 busy 仍是 wallet，不能因此锁住重新发起。 */}
          <button className={styles.confirm} type="button" onClick={() => void restart()} disabled={busy === "restart"}>
            {busy === "restart" ? flowLabel("正在创建…") : flowLabel("重新发起申请")}
          </button>
        </>
      )}

      {view === "other" && (
        <button className={styles.confirm} type="button" disabled>
          {flowLabel("暂不可操作")}
        </button>
      )}

      {error && (
        <div className={styles.error} role="alert">
          {formatNotice(error)}
          <NoticeDetail code={error.code} />
        </div>
      )}

      <footer className={styles.meta}>
        {flowLabel("申请编号")} {request.requestId}
        <details className={styles.dev}>
          <summary>{flowLabel("详情")}</summary>
          {flowLabel("版本")} {request.version}
        </details>
      </footer>
    </section>
  </div>);
}
