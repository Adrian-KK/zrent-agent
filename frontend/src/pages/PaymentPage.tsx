import { useEffect, useState } from "react";
import {
  DEMO_B02_LEASE_ID,
  DEMO_B02_ROOM_ID,
  cancelPayment,
  createPayment,
  PAYMENTS_DISABLED_DETAIL,
  PAYMENTS_DISABLED_TITLE,
  getPayment,
  getPaymentsAvailability,
  listPayments,
  reportPaymentTransaction,
  type Payment,
  type PaymentsAvailability,
} from "../api/payments";
import { ApiError, S2_USER_ID, getRequest, listRequests, type ZRentRequest } from "../api/requests";
import { encodeCborTextMemoHex, sendPaymentTransfer } from "../wallet/concordium";
import { NoticeDetail, toNotice, type Notice } from "../components/Feedback";
import styles from "../components/StageTwo.module.css";

const POLL_MS = 3000;
const TX_HASH_PATTERN = /^[0-9a-fA-F]{64}$/;
const ACCOUNT_PATTERN = /^[1-9A-HJ-NP-Za-km-z]{50}$/;

function syncUrlPaymentId(paymentId: string | null) {
  const url = new URL(window.location.href);
  if (paymentId) url.searchParams.set("paymentId", paymentId);
  else url.searchParams.delete("paymentId");
  window.history.replaceState(null, "", `${url.pathname}${url.search}`);
}

function stableCreateKey(leaseId: string | null, roomId: string, requestId: string, nonce: number): string {
  const storageKey = `zrent:payment:create:${leaseId ?? "auto"}:${roomId}:${requestId}:${nonce}`;
  try {
    const saved = sessionStorage.getItem(storageKey);
    if (saved) return saved;
    const fresh = `pay-${crypto.randomUUID().replace(/-/g, "")}`;
    sessionStorage.setItem(storageKey, fresh);
    return fresh;
  } catch {
    return `pay-${crypto.randomUUID().replace(/-/g, "")}`;
  }
}

function formatDateTime(iso: string): string {
  return new Date(iso).toLocaleString("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

// What the payment is for: a verified income pre-check and the room it covers.
interface PaymentTarget {
  requestId: string;
  roomId: string;
  roomName?: string;
  monthlyRent?: number;
  verified: boolean;
}

function isVerified(item: { proofStatus: string; businessStatus: string }): boolean {
  return item.proofStatus === "verified" && item.businessStatus === "completed";
}

function toTarget(request: ZRentRequest): PaymentTarget | null {
  const roomId = request.data.roomId;
  if (!roomId) return null;
  return {
    requestId: request.requestId,
    roomId,
    roomName: request.data.roomName,
    monthlyRent: typeof request.data.monthlyRent === "number" ? request.data.monthlyRent : undefined,
    verified: isVerified(request),
  };
}

// Demo conversion: 1 CCD = $1,000 (mirrors the backend quote, which is authoritative).
function rentToCcd(monthlyRent: number): string {
  return (monthlyRent / 1000).toLocaleString("en-US", { maximumFractionDigits: 6 });
}

// B02 keeps its seeded demo lease. For any other room the lease is left out of the create request:
// the backend resolves the renter's lease for that room (or a Testnet demo lease) and returns its id.
function knownLeaseFor(roomId: string): string | null {
  return roomId === DEMO_B02_ROOM_ID ? DEMO_B02_LEASE_ID : null;
}

// Prefer a ?requestId= from the URL; otherwise the newest verified pre-check, favouring a room
// other than the B02 demo when one exists.
async function findPaymentTarget(urlRequestId: string | null): Promise<PaymentTarget | null> {
  if (urlRequestId) return toTarget(await getRequest(urlRequestId, S2_USER_ID));
  const list = await listRequests(["income_precheck"], 10, S2_USER_ID);
  const details = await Promise.all(
    list.items.filter(isVerified).map((item) => getRequest(item.requestId, S2_USER_ID).catch(() => null)),
  );
  const targets = details.flatMap((detail) => {
    const target = detail && toTarget(detail);
    return target && target.verified ? [target] : [];
  });
  return targets.find((target) => target.roomId !== DEMO_B02_ROOM_ID) ?? targets[0] ?? null;
}

type Availability = PaymentsAvailability["state"] | "loading";

export function PaymentPage() {
  const [availability, setAvailability] = useState<Availability>("loading");
  const [target, setTarget] = useState<PaymentTarget | null>(null);
  const [targetState, setTargetState] = useState<"loading" | "ready" | "error">("loading");
  const [leaseId, setLeaseId] = useState<string | null>(null);
  const [attemptNonce, setAttemptNonce] = useState(0);

  const [payment, setPayment] = useState<Payment | null>(null);
  const [history, setHistory] = useState<Payment[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<Notice | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [walletNotice, setWalletNotice] = useState<string | null>(null);

  const [manualTxHash, setManualTxHash] = useState("");
  const [manualPayer, setManualPayer] = useState("");

  async function refreshHistory(targetLeaseId: string | null = leaseId) {
    if (!targetLeaseId) return [];
    try {
      const res = await listPayments(targetLeaseId, S2_USER_ID);
      setHistory(res.items);
      return res.items;
    } catch {
      return [];
    }
  }

  // Restore payment by ?paymentId=..., otherwise derive room and amount from the verified pre-check.
  useEffect(() => {
    let cancelled = false;
    const params = new URLSearchParams(window.location.search);
    const urlPaymentId = params.get("paymentId");
    const urlRequestId = params.get("requestId");

    async function hydrate() {
      setBusy("load");
      try {
        const avail = await getPaymentsAvailability();
        if (cancelled) return;
        setAvailability(avail.state);

        if (urlPaymentId && avail.state === "enabled") {
          const loaded = await getPayment(urlPaymentId, S2_USER_ID);
          if (cancelled) return;
          setPayment(loaded);
          setLeaseId(loaded.leaseId);
          setTarget({ requestId: loaded.requestId, roomId: loaded.roomId, verified: true });
          setTargetState("ready");
          void refreshHistory(loaded.leaseId);
          void getRequest(loaded.requestId, S2_USER_ID).then((request) => {
            const detail = toTarget(request);
            if (!cancelled && detail) setTarget(detail);
          }).catch(() => { /* payment summary already shown */ });
          return;
        }

        let found: PaymentTarget | null = null;
        try {
          found = await findPaymentTarget(urlRequestId);
        } catch {
          if (!cancelled) setTargetState("error");
          return;
        }
        if (cancelled) return;
        setTarget(found);
        setTargetState("ready");
        const lease = found ? knownLeaseFor(found.roomId) : null;
        setLeaseId(lease);

        // B02 demo path: load the existing lease history and resume an active payment.
        if (avail.state === "enabled" && lease === DEMO_B02_LEASE_ID) {
          const items = await refreshHistory(lease);
          if (cancelled) return;
          const active = items.find((p) => p.status === "confirmed" || p.status === "pending");
          if (active) {
            setPayment(active);
            syncUrlPaymentId(active.paymentId);
          }
        }
      } catch (err) {
        if (!cancelled) setError(toNotice(err));
      } finally {
        if (!cancelled) setBusy(null);
      }
    }

    void hydrate();
    return () => {
      cancelled = true;
    };
  }, []);

  // Poll backend while a reported transaction is awaiting Concordium Testnet finality.
  useEffect(() => {
    if (!payment || payment.status !== "pending" || !payment.transactionHash) return;
    let stopped = false;
    let inFlight = false;

    async function tick() {
      if (inFlight || !payment) return;
      inFlight = true;
      try {
        const next = await getPayment(payment.paymentId, S2_USER_ID);
        if (stopped) return;
        setPayment(next);
        if (next.status !== "pending") {
          void refreshHistory(next.leaseId);
        }
      } catch {
        /* keep polling */
      } finally {
        inFlight = false;
      }
    }

    const timer = window.setInterval(() => void tick(), POLL_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [payment?.paymentId, payment?.status, payment?.transactionHash]);

  function showError(err: unknown) {
    setError(toNotice(err));
  }

  const canCreate = availability === "enabled" && !!target?.verified && !payment;

  async function handleCreateIntent() {
    if (!canCreate || !target) return;
    setBusy("create");
    setError(null);
    setWalletNotice(null);
    try {
      const key = stableCreateKey(leaseId, target.roomId, target.requestId, attemptNonce);
      // Only B02 sends its known lease; other rooms omit leaseId and use the one the backend returns.
      const created = await createPayment(
        leaseId
          ? { roomId: target.roomId, leaseId, requestId: target.requestId }
          : { roomId: target.roomId, requestId: target.requestId },
        key,
        S2_USER_ID,
      );
      setLeaseId(created.leaseId);
      const loaded = await getPayment(created.paymentId, S2_USER_ID).catch(() => created);
      setPayment(loaded);
      syncUrlPaymentId(loaded.paymentId);
      void refreshHistory(loaded.leaseId);
    } catch (err) {
      if (leaseId && err instanceof ApiError && err.code === "payment_already_exists") {
        const items = await refreshHistory(leaseId);
        const existing = items.find((p) => p.status === "pending" || p.status === "confirmed");
        if (existing) {
          setPayment(existing);
          syncUrlPaymentId(existing.paymentId);
          setWalletNotice("本月已有一笔付款单，已为你打开，不用重复创建。");
          return;
        }
      }
      setError(toNotice(err));
    } finally {
      setBusy(null);
    }
  }

  async function handlePayWithWallet() {
    if (!payment) return;
    setBusy("wallet");
    setError(null);
    setWalletNotice(null);
    try {
      const res = await sendPaymentTransfer({
        amountMicroCcd: payment.amountMicroCcd,
        recipient: payment.recipient,
        memo: payment.memo,
      });

      switch (res.kind) {
        case "unavailable":
          setWalletNotice("没有检测到 Concordium 浏览器钱包。请先安装并解锁钱包扩展，再点付款。");
          return;
        case "error":
          setWalletNotice(
            `钱包返回错误：${res.message}。如果你已经在钱包里签过名，请先查看钱包里的交易记录，确认没有转出再重试。`,
          );
          return;
        case "cancelled": {
          // Record explicit wallet rejection only if no tx hash has been submitted yet.
          if (!payment.transactionHash) {
            const cancelled = await cancelPayment(payment.paymentId, S2_USER_ID);
            setPayment(cancelled);
            void refreshHistory(cancelled.leaseId);
            setWalletNotice(
              "你在钱包里拒绝了这笔转账，付款单已取消，租金仍未支付。需要时可以重新创建。",
            );
          } else {
            setWalletNotice("钱包确认窗口已关闭。交易已提交过，正在等待链上校验。");
          }
          return;
        }
        case "submitted": {
          const reported = await reportPaymentTransaction(
            payment.paymentId,
            res.transactionHash,
            res.payerAddress,
            S2_USER_ID,
          );
          setPayment(reported);
          void refreshHistory(reported.leaseId);
          return;
        }
      }
    } catch (err) {
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  async function handleCancelIntent() {
    if (!payment || payment.transactionHash) return;
    setConfirmCancel(false);
    setBusy("cancel");
    setError(null);
    setWalletNotice(null);
    try {
      const cancelled = await cancelPayment(payment.paymentId, S2_USER_ID);
      setPayment(cancelled);
      void refreshHistory(cancelled.leaseId);
    } catch (err) {
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  async function handleManualSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!payment) return;
    const tx = manualTxHash.trim();
    const payer = manualPayer.trim();
    if (!TX_HASH_PATTERN.test(tx)) {
      setError({ message: "交易哈希应为 64 位十六进制字符串。" });
      return;
    }
    if (!ACCOUNT_PATTERN.test(payer)) {
      setError({ message: "付款账户地址应为 50 位 Concordium Base58 地址。" });
      return;
    }
    setBusy("report");
    setError(null);
    setWalletNotice(null);
    try {
      const updated = await reportPaymentTransaction(payment.paymentId, tx, payer, S2_USER_ID);
      setPayment(updated);
      void refreshHistory(updated.leaseId);
    } catch (err) {
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  function handleStartFreshIntent() {
    setPayment(null);
    setConfirmCancel(false);
    setAttemptNonce((n) => n + 1);
    setError(null);
    setWalletNotice(null);
    syncUrlPaymentId(null);
  }

  const memoCborHex = payment ? encodeCborTextMemoHex(payment.memo) : null;
  const loading = availability === "loading" || targetState === "loading";
  const quotedCcd = target?.monthlyRent !== undefined ? rentToCcd(target.monthlyRent) : null;

  let blocked: { title: string; detail: string; href: string; link: string } | null = null;
  if (loading || payment) blocked = null;
  else if (availability === "disabled")
    blocked = { title: PAYMENTS_DISABLED_TITLE, detail: PAYMENTS_DISABLED_DETAIL, href: "/status", link: "查看办理进度 →" };
  else if (availability === "unknown")
    blocked = { title: "暂时无法连接付款服务", detail: "请稍后刷新页面再试。", href: "/status", link: "查看办理进度 →" };
  else if (targetState === "error")
    blocked = { title: "暂时无法读取收入预检", detail: "请稍后刷新页面再试。", href: "/status", link: "查看办理进度 →" };
  else if (!target)
    blocked = {
      title: "还没有已通过的收入预检",
      detail: "完成收入预检后，这里会自动带出房源和付款金额。",
      href: "/",
      link: "前往对话办理预检 →",
    };
  else if (!target.verified)
    blocked = { title: "这份收入预检尚未通过", detail: "预检通过后才能付款。", href: "/status", link: "查看办理进度 →" };

  return (
    <div className={styles.page}>
      <section className={styles.card} aria-label="首月租金付款">
        <header className={styles.header}>
          <span className={styles.tag}>首月租金 · Concordium 测试网</span>
          <span className={styles.status}>租客：{S2_USER_ID}</span>
        </header>

        {payment ? (
          // Once a payment exists the payment card below owns room and amount; keep only a one-line summary here.
          <details className={styles.details}>
            <summary>
              房源 {target?.roomId ?? payment.roomId} · {payment.amountCcd} CCD · {target?.verified === false ? "预检未通过" : "预检已通过"}
            </summary>
            <p className={styles.subtitle}>
              房源和金额根据你已通过的收入预检自动带出。演示换算：<strong>1 CCD = $1,000</strong>，最终金额以服务端报价为准。
              付款金额和账户在测试网上公开；收入与居住信息仍通过零知识证明保密。
            </p>
          </details>
        ) : (
          <>
            <h2 className={styles.title}>首月租金测试付款</h2>
            <p className={styles.subtitle}>
              房源和金额根据你已通过的收入预检自动带出。演示换算：<strong>1 CCD = $1,000</strong>，最终金额以服务端报价为准。
              付款金额和账户在测试网上公开；收入与居住信息仍通过零知识证明保密。
            </p>
          </>
        )}

        {!payment && loading && <p className={styles.subtitle} role="status">正在读取收入预检和付款状态…</p>}

        {!payment && !loading && target && (
          <dl className={styles.rows} aria-label="付款对象">
            <div>
              <dt>房源</dt>
              <dd>{target.roomName ? `${target.roomId} · ${target.roomName}` : target.roomId}</dd>
            </div>
            {target.monthlyRent !== undefined && (
              <div>
                <dt>月租</dt>
                <dd>${target.monthlyRent.toLocaleString("en-US")}</dd>
              </div>
            )}
            <div>
              <dt>应付金额</dt>
              <dd className={styles.highlight}>{quotedCcd ? `${quotedCcd} CCD` : "待服务端报价"}</dd>
            </div>
            <div>
              <dt>收入预检</dt>
              <dd className={styles.mono}>{target.requestId}</dd>
            </div>
          </dl>
        )}

        {blocked && (
          <div className={styles.bannerWarn} role="status">
            <strong>{blocked.title}</strong>
            <span>{blocked.detail}</span>
            <span>
              <a className={styles.link} href={blocked.href}>{blocked.link}</a>
            </span>
          </div>
        )}

        {!payment && !loading && (
          <div className={styles.actions}>
            <button
              type="button"
              className={styles.primary}
              onClick={handleCreateIntent}
              disabled={busy !== null || !canCreate}
            >
              {busy === "create" ? "正在创建测试网付款…" : quotedCcd ? `创建测试网付款（${quotedCcd} CCD）` : "创建测试网付款"}
            </button>
          </div>
        )}
        {!payment && !loading && (
          <p className={styles.meta}>
            这一步只在服务端生成一笔待支付的测试网付款单（金额、收款地址、备注），不会扣款。之后需要你在 Concordium
            钱包里亲自确认并签名，才会真正转账。
          </p>
        )}

        {error && (
          <div className={styles.bannerError} role="alert" style={{ marginTop: 12 }}>
            <strong>付款出错</strong>
            <span>{error.message}</span>
            <NoticeDetail code={error.code} />
          </div>
        )}
      </section>

      {payment && (
        <section className={styles.card} aria-label="当前付款单">
          <header className={styles.header}>
            <span
              className={
                payment.status === "confirmed"
                  ? styles.tagGreen
                  : payment.status === "pending"
                    ? styles.tag
                    : styles.tagAmber
              }
            >
              付款单 · {paymentStatusLabel(payment)}
            </span>
            <span className={styles.status}>
              房源 {payment.roomId} · {payment.billingMonth} 月租金
            </span>
          </header>

          <h2 className={styles.title}>{payment.amountCcd} 测试网 CCD</h2>
          {payment.status === "pending" && !payment.transactionHash && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>待付款：请在钱包里确认</strong>
                <span>
                  点下方按钮后，钱包会弹出转账确认。请核对收款地址、金额 <strong>{payment.amountCcd} CCD</strong> 和付款备注，
                  确认无误再签名。签名后这里会自动开始校验。
                </span>
                {walletNotice && <span>{walletNotice}</span>}
              </div>

              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={handlePayWithWallet}
                  disabled={busy !== null}
                >
                  {busy === "wallet" ? "请在 Concordium 钱包里确认…" : `用钱包支付 ${payment.amountCcd} CCD`}
                </button>
              </div>
              {/* Cancel is a quiet text link kept ≥16px below the primary button so it is not tapped by mistake. */}
              {!confirmCancel && (
                <div className={styles.cancelRow}>
                  <button
                    type="button"
                    className={styles.textLinkDanger}
                    onClick={() => setConfirmCancel(true)}
                    disabled={busy !== null}
                  >
                    {busy === "cancel" ? "正在取消…" : "取消付款"}
                  </button>
                </div>
              )}
              {confirmCancel && (
                <div className={styles.bannerWarn} role="alertdialog" aria-label="确认取消付款">
                  <strong>确定取消这笔付款吗？</strong>
                  <span>取消后这笔付款单作废，租金仍未支付；以服务端返回的状态为准。需要时可以重新创建。</span>
                  <div className={styles.actions}>
                    <button type="button" className={styles.danger} onClick={handleCancelIntent} disabled={busy !== null}>
                      确认取消
                    </button>
                    <button type="button" className={styles.secondary} onClick={() => setConfirmCancel(false)} disabled={busy !== null}>
                      不取消
                    </button>
                  </div>
                </div>
              )}

              <details className={styles.details}>
                <summary>已经在钱包里转过账？手动提交交易编号</summary>
                <form onSubmit={handleManualSubmit}>
                  <div className={styles.field}>
                    <label htmlFor="manual-tx">交易哈希（64 位十六进制）</label>
                    <input
                      id="manual-tx"
                      className={`${styles.input} ${styles.mono}`}
                      value={manualTxHash}
                      onChange={(e) => setManualTxHash(e.target.value)}
                      placeholder="在钱包交易记录里复制"
                    />
                  </div>
                  <div className={styles.field}>
                    <label htmlFor="manual-payer">付款账户地址（50 位，以 3 开头）</label>
                    <input
                      id="manual-payer"
                      className={`${styles.input} ${styles.mono}`}
                      value={manualPayer}
                      onChange={(e) => setManualPayer(e.target.value)}
                      placeholder="3..."
                    />
                  </div>
                  <button type="submit" className={styles.secondary} disabled={busy !== null}>
                    {busy === "report" ? "正在提交…" : "提交交易编号"}
                  </button>
                </form>
              </details>
            </>
          )}

          {payment.status === "pending" && payment.transactionHash && (
            <div className={styles.bannerWaiting} role="status">
              <strong>校验中：正在测试网上核对这笔转账</strong>
              <VerifyingElapsed key={payment.transactionHash} transactionHash={payment.transactionHash} />
              <span>
                交易已提交。系统正在确认转账已上链、收款方和金额都对得上，页面每 3 秒自动刷新。
                请不要再转第二笔。
              </span>
              {payment.explorerUrl && (
                <span>
                  <a className={styles.link} href={payment.explorerUrl} target="_blank" rel="noreferrer">
                    在区块浏览器查看这笔交易 ↗
                  </a>
                </span>
              )}
            </div>
          )}

          {payment.status === "confirmed" && (
            <>
              <div className={styles.bannerSuccess} role="status">
                <strong>已确认：首月租金已付清</strong>
                <span>
                  {payment.amountCcd} CCD 已到账并通过校验。下一步：等待物业确认搬入，之后会为你签发居住凭证。
                </span>
                {payment.explorerUrl && (
                  <span>
                    <a className={styles.link} href={payment.explorerUrl} target="_blank" rel="noreferrer">
                      在区块浏览器查看付款回执 ↗
                    </a>
                  </span>
                )}
              </div>
              <div className={styles.actions}>
                <a className={styles.primary} href="/status?view=residency">
                  查看入住情况
                </a>
              </div>
            </>
          )}

          {payment.status === "cancelled" && (
            <>
              <div className={styles.bannerWarn} role="status">
                <strong>已取消：这笔付款单已作废</strong>
                <span>
                  租金仍未支付，物业暂时无法确认搬入。需要时可以重新创建一笔付款单。
                </span>
                <NoticeDetail code={payment.failureCode ?? "wallet_cancelled"} />
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.primary} onClick={handleStartFreshIntent}>
                  重新创建测试网付款
                </button>
              </div>
            </>
          )}

          {payment.status === "failed" && (
            <>
              <div className={styles.bannerError} role="status">
                <strong>校验未通过：这笔转账没有被认可</strong>
                <span>
                  提交的交易和这张付款单对不上（收款方、金额或备注不一致），或在链上被拒绝。租金仍未支付，请重新创建付款单后再付。
                </span>
                <NoticeDetail code={payment.failureCode ?? "verification_failed"} />
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.primary} onClick={handleStartFreshIntent}>
                  重新创建测试网付款
                </button>
              </div>
            </>
          )}

          <p className={styles.subtitle} style={{ marginTop: 16 }}>
            金额由服务端报价。付款时会打开你的 Concordium 浏览器钱包，由你本人核对并签名，ZRent 不会代你转账。
          </p>

          <dl className={styles.rows}>
            <div>
              <dt>收款方</dt>
              <dd>物业收款账户</dd>
            </div>
            <div>
              <dt>付款备注</dt>
              <dd className={styles.mono}>{payment.memo}</dd>
            </div>
            {payment.confirmedAt && (
              <div>
                <dt>确认时间</dt>
                <dd>{formatDateTime(payment.confirmedAt)}</dd>
              </div>
            )}
          </dl>

          <details className={styles.details}>
            <summary>技术详情</summary>
            <dl className={styles.rows}>
              <div>
                <dt>状态码</dt>
                <dd className={styles.mono}>{payment.status}</dd>
              </div>
              <div>
                <dt>付款单编号</dt>
                <dd className={styles.mono}>{payment.paymentId}</dd>
              </div>
              <div>
                <dt>租约 / 收入预检</dt>
                <dd className={styles.mono}>
                  {payment.leaseId} · {payment.requestId}
                </dd>
              </div>
              <div>
                <dt>收款地址</dt>
                <dd className={styles.mono}>{payment.recipient}</dd>
              </div>
              <div>
                <dt>金额（micro-CCD）</dt>
                <dd className={styles.mono}>{payment.amountMicroCcd.toLocaleString("en-US")}</dd>
              </div>
              {memoCborHex && (
                <div>
                  <dt>CBOR memo（十六进制）</dt>
                  <dd className={styles.mono}>{memoCborHex}</dd>
                </div>
              )}
              <div>
                <dt>交易类型</dt>
                <dd className={styles.mono}>TransferWithMemo</dd>
              </div>
              {payment.transactionHash && (
                <div>
                  <dt>交易哈希</dt>
                  <dd className={styles.mono}>{payment.transactionHash}</dd>
                </div>
              )}
              <div>
                <dt>网络</dt>
                <dd className={styles.mono}>{payment.network}</dd>
              </div>
            </dl>
          </details>
        </section>
      )}

      {history.length > 0 && leaseId && (
        <section className={styles.card} aria-label="本租约付款记录">
          <header className={styles.header}>
            <span className={styles.tag}>本租约付款记录</span>
            <button type="button" className={styles.secondary} onClick={() => refreshHistory(leaseId)}>
              刷新
            </button>
          </header>
          <div className={styles.historyList}>
            {history.map((item) => (
              <div key={item.paymentId} className={styles.historyRow}>
                <div>
                  <strong>
                    {item.amountCcd} CCD · {paymentStatusLabel(item)}
                  </strong>
                  <div className={styles.meta} style={{ marginTop: 2 }}>
                    {item.billingMonth} · {item.paymentId}
                  </div>
                </div>
                <button
                  type="button"
                  className={styles.secondary}
                  onClick={() => {
                    setPayment(item);
                    syncUrlPaymentId(item.paymentId);
                  }}
                >
                  查看
                </button>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

// Display-only waiting indicator: counts seconds since verification started (kept per transaction in
// sessionStorage so a reload does not reset it). It does not touch polling or the success/failure decision.
function VerifyingElapsed({ transactionHash }: { transactionHash: string }) {
  const [startedAt] = useState(() => {
    const key = `zrent:payment:verify-start:${transactionHash}`;
    try {
      const saved = Number(sessionStorage.getItem(key));
      if (saved > 0) return saved;
      const now = Date.now();
      sessionStorage.setItem(key, String(now));
      return now;
    } catch {
      return Date.now();
    }
  });
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const seconds = Math.max(0, Math.floor((now - startedAt) / 1000));
  return (
    <>
      <span className={styles.verifyProgress}>
        <span className={styles.verifyBar} aria-hidden="true"><i /></span>
        <span aria-live="off">已等待 {seconds} 秒</span>
      </span>
      {seconds > 60 && <span><strong>仍在等待区块确认，属于正常情况，请勿再转。</strong></span>}
    </>
  );
}

function paymentStatusLabel(p: Payment): string {
  switch (p.status) {
    case "pending":
      return p.transactionHash ? "校验中" : "待付款";
    case "confirmed":
      return "已确认";
    case "cancelled":
      return "已取消";
    case "failed":
      return "校验未通过";
    default:
      return "状态未知";
  }
}
