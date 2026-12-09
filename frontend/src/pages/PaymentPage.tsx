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

  useEffect(() => {
    document.title = "ZRent · Testnet Rent Payment";
  }, []);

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
          setWalletNotice("Loaded your existing payment intent for this billing month.");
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
          setWalletNotice("Concordium Browser Wallet not detected. Please install and unlock the extension.");
          return;
        case "error":
          setWalletNotice(
            `Wallet error: ${res.message}. If you already signed a transfer, check wallet activity before retrying.`,
          );
          return;
        case "cancelled": {
          // Record explicit wallet rejection only if no tx hash has been submitted yet.
          if (!payment.transactionHash) {
            const cancelled = await cancelPayment(payment.paymentId, S2_USER_ID);
            setPayment(cancelled);
            void refreshHistory(cancelled.leaseId);
            setWalletNotice(
              "You declined the transfer in your wallet. This payment intent is now marked cancelled and rent remains unpaid.",
            );
          } else {
            setWalletNotice("Transfer prompt was dismissed.");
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
      <section className={styles.card} aria-label="Testnet Rent Payment Setup">
        <header className={styles.header}>
          <span className={styles.tag}>首月租金 · Concordium 测试网</span>
          <span className={styles.status}>租客：{S2_USER_ID}</span>
        </header>

        <h1 className={styles.title}>首月租金测试付款</h1>
        <p className={styles.subtitle}>
          房源和金额根据你已通过的收入预检自动带出。演示换算：<strong>1 CCD = $1,000</strong>，最终金额以服务端报价为准。
          付款金额和账户在测试网上公开；收入与居住信息仍通过零知识证明保密。
        </p>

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
        <section className={styles.card} aria-label="Active Payment Intent">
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
              Payment · {payment.status.toUpperCase()}
            </span>
            <span className={styles.status}>
              Unit {payment.roomId} · {payment.billingMonth}
            </span>
          </header>

          <h2 className={styles.title}>{payment.amountCcd} Testnet CCD</h2>
          <p className={styles.subtitle}>
            Server-quoted amount ({payment.amountMicroCcd.toLocaleString("en-US")} micro-CCD). You always confirm and
            sign directly in your Concordium Browser Wallet.
          </p>

          <dl className={styles.rows}>
            <div>
              <dt>Payment ID</dt>
              <dd className={styles.mono}>{payment.paymentId}</dd>
            </div>
            <div>
              <dt>Lease / Income Request</dt>
              <dd className={styles.mono}>
                {payment.leaseId} · {payment.requestId}
              </dd>
            </div>
            <div>
              <dt>Property Recipient</dt>
              <dd className={styles.mono}>{payment.recipient}</dd>
            </div>
            <div>
              <dt>Memo (ASCII)</dt>
              <dd className={styles.mono}>{payment.memo}</dd>
            </div>
            {memoCborHex && (
              <div>
                <dt>Memo (CBOR Hex)</dt>
                <dd className={styles.mono}>{memoCborHex}</dd>
              </div>
            )}
            {payment.transactionHash && (
              <div>
                <dt>Transaction Hash</dt>
                <dd className={styles.mono}>{payment.transactionHash}</dd>
              </div>
            )}
            {payment.confirmedAt && (
              <div>
                <dt>Confirmed At</dt>
                <dd>{formatDateTime(payment.confirmedAt)}</dd>
              </div>
            )}
          </dl>

          {payment.status === "pending" && !payment.transactionHash && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>Ready for Wallet Signature</strong>
                <span>
                  Review the recipient address, <strong>{payment.amountCcd} CCD</strong> amount, and encoded memo, then
                  sign <code>TransferWithMemo</code> in your Concordium wallet.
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
                  {busy === "wallet" ? "Confirm in Concordium Wallet…" : `Pay ${payment.amountCcd} CCD with Wallet`}
                </button>
                {!confirmCancel && (
                  <button
                    type="button"
                    className={styles.danger}
                    onClick={() => setConfirmCancel(true)}
                    disabled={busy !== null}
                  >
                    {busy === "cancel" ? "正在取消…" : "取消付款"}
                  </button>
                )}
              </div>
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
                <summary>Already transferred in wallet? Submit transaction hash manually</summary>
                <form onSubmit={handleManualSubmit}>
                  <div className={styles.field}>
                    <label htmlFor="manual-tx">Transaction Hash (64-hex)</label>
                    <input
                      id="manual-tx"
                      className={`${styles.input} ${styles.mono}`}
                      value={manualTxHash}
                      onChange={(e) => setManualTxHash(e.target.value)}
                      placeholder="64-character hex hash"
                    />
                  </div>
                  <div className={styles.field}>
                    <label htmlFor="manual-payer">Payer Account Address (50-char Base58)</label>
                    <input
                      id="manual-payer"
                      className={`${styles.input} ${styles.mono}`}
                      value={manualPayer}
                      onChange={(e) => setManualPayer(e.target.value)}
                      placeholder="3..."
                    />
                  </div>
                  <button type="submit" className={styles.secondary} disabled={busy !== null}>
                    {busy === "report" ? "Submitting…" : "Report Transaction Hash"}
                  </button>
                </form>
              </details>
            </>
          )}

          {payment.status === "pending" && payment.transactionHash && (
            <div className={styles.bannerWaiting} role="status">
              <strong>Verifying on Concordium Testnet…</strong>
              <span>
                Transaction submitted. The backend is verifying finality, recipient, micro-CCD amount, and CBOR memo
                (auto-refreshing every 3s). Do not send a second transfer.
              </span>
              {payment.explorerUrl && (
                <span>
                  <a className={styles.link} href={payment.explorerUrl} target="_blank" rel="noreferrer">
                    View pending transaction on CCDExplorer ↗
                  </a>
                </span>
              )}
            </div>
          )}

          {payment.status === "confirmed" && (
            <>
              <div className={styles.bannerSuccess} role="status">
                <strong>Rent Payment Confirmed on Testnet</strong>
                <span>
                  Backend verified {payment.amountCcd} CCD transfer finality and memo match. Property can now confirm
                  occupancy and issue your Residence credential.
                </span>
                {payment.explorerUrl && (
                  <span>
                    <a className={styles.link} href={payment.explorerUrl} target="_blank" rel="noreferrer">
                      View receipt on CCDExplorer ↗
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
                <strong>Payment Cancelled</strong>
                <span>
                  This payment intent was cancelled. Rent remains unpaid
                  and occupancy cannot be confirmed until a valid payment is completed.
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
                <strong>Payment Verification Failed</strong>
                <span>
                  The reported transaction did not match this payment intent or was rejected on-chain.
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

          <p className={styles.meta}>
            Payment {payment.paymentId} · Network: {payment.network} (simulation) · Refresh safe via URL query
          </p>
        </section>
      )}

      {history.length > 0 && leaseId && (
        <section className={styles.card} aria-label="Lease Payment History">
          <header className={styles.header}>
            <span className={styles.tag}>Lease Payments ({leaseId})</span>
            <button type="button" className={styles.secondary} onClick={() => refreshHistory(leaseId)}>
              Refresh
            </button>
          </header>
          <div className={styles.historyList}>
            {history.map((item) => (
              <div key={item.paymentId} className={styles.historyRow}>
                <div>
                  <strong>
                    {item.amountCcd} CCD · {item.status}
                  </strong>
                  <div className={styles.meta} style={{ marginTop: 2 }}>
                    {item.paymentId} · {item.billingMonth}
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
                  Open
                </button>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
