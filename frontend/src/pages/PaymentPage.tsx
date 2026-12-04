import { useEffect, useState } from "react";
import {
  DEMO_B02_LEASE_ID,
  DEMO_B02_ROOM_ID,
  cancelPayment,
  createPayment,
  getPayment,
  listPayments,
  reportPaymentTransaction,
  type Payment,
} from "../api/payments";
import { ApiError, S2_USER_ID, listRequests } from "../api/requests";
import { encodeCborTextMemoHex, sendPaymentTransfer } from "../wallet/concordium";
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

function stableCreateKey(leaseId: string, roomId: string, requestId: string, nonce: number): string {
  const storageKey = `zrent:payment:create:${leaseId}:${roomId}:${requestId}:${nonce}`;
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

export function PaymentPage() {
  const initialParams = new URLSearchParams(window.location.search);
  const [roomId, setRoomId] = useState(initialParams.get("roomId") || DEMO_B02_ROOM_ID);
  const [leaseId, setLeaseId] = useState(initialParams.get("leaseId") || DEMO_B02_LEASE_ID);
  const [requestId, setRequestId] = useState(initialParams.get("requestId") || "");
  const [attemptNonce, setAttemptNonce] = useState(0);

  const [payment, setPayment] = useState<Payment | null>(null);
  const [history, setHistory] = useState<Payment[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [walletNotice, setWalletNotice] = useState<string | null>(null);

  const [manualTxHash, setManualTxHash] = useState("");
  const [manualPayer, setManualPayer] = useState("");

  useEffect(() => {
    document.title = "ZRent · Testnet Rent Payment";
  }, []);

  async function refreshHistory(targetLeaseId: string = leaseId) {
    try {
      const res = await listPayments(targetLeaseId, S2_USER_ID);
      setHistory(res.items);
      return res.items;
    } catch {
      return [];
    }
  }

  // Restore payment by ?paymentId=... or discover active lease payment + latest verified B02 income request.
  useEffect(() => {
    let cancelled = false;
    const params = new URLSearchParams(window.location.search);
    const urlPaymentId = params.get("paymentId");
    const urlRequestId = params.get("requestId");

    async function hydrate() {
      setBusy("load");
      try {
        if (urlPaymentId) {
          const loaded = await getPayment(urlPaymentId, S2_USER_ID);
          if (!cancelled) {
            setPayment(loaded);
            setRoomId(loaded.roomId);
            setLeaseId(loaded.leaseId);
            setRequestId(loaded.requestId);
          }
          void refreshHistory(loaded.leaseId);
          return;
        }

        const existing = await refreshHistory(leaseId);
        if (!cancelled && existing.length > 0) {
          const active = existing.find((p) => p.status === "confirmed" || p.status === "pending");
          if (active) {
            setPayment(active);
            setRoomId(active.roomId);
            setLeaseId(active.leaseId);
            setRequestId(active.requestId);
            syncUrlPaymentId(active.paymentId);
          }
        }

        if (!urlRequestId) {
          try {
            const reqs = await listRequests(["income_precheck"], 10, S2_USER_ID);
            const verified = reqs.items.find(
              (item) => item.proofStatus === "verified" && item.businessStatus === "completed",
            );
            if (!cancelled && verified) {
              setRequestId((cur) => cur || verified.requestId);
            }
          } catch {
            /* optional helper */
          }
        }
      } catch (err) {
        if (!cancelled) {
          setError(
            err instanceof ApiError ? `${err.message} (${err.code})` : "Unable to load payment status.",
          );
        }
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
    setError(err instanceof ApiError ? `${err.message} (${err.code})` : "Unable to reach backend.");
  }

  async function handleCreateIntent() {
    if (!requestId.trim()) {
      setError("Please enter the verified income pre-check Request ID (e.g. from B02 verification).");
      return;
    }
    setBusy("create");
    setError(null);
    setWalletNotice(null);
    try {
      const key = stableCreateKey(leaseId.trim(), roomId.trim(), requestId.trim(), attemptNonce);
      const created = await createPayment(
        { roomId: roomId.trim(), leaseId: leaseId.trim(), requestId: requestId.trim() },
        key,
        S2_USER_ID,
      );
      setPayment(created);
      syncUrlPaymentId(created.paymentId);
      void refreshHistory(created.leaseId);
    } catch (err) {
      if (err instanceof ApiError && err.code === "payment_already_exists") {
        const items = await refreshHistory(leaseId.trim());
        const existing = items.find((p) => p.status === "pending" || p.status === "confirmed");
        if (existing) {
          setPayment(existing);
          syncUrlPaymentId(existing.paymentId);
          setWalletNotice("Loaded your existing payment intent for this billing month.");
          return;
        }
      }
      showError(err);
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
      setError("Transaction hash must be a 64-character hexadecimal string.");
      return;
    }
    if (!ACCOUNT_PATTERN.test(payer)) {
      setError("Payer address must be a valid 50-character Concordium Base58 account address.");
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
    setAttemptNonce((n) => n + 1);
    setError(null);
    setWalletNotice(null);
    syncUrlPaymentId(null);
  }

  const memoCborHex = payment ? encodeCborTextMemoHex(payment.memo) : null;

  return (
    <div className={styles.page}>
      <section className={styles.card} aria-label="Testnet Rent Payment Setup">
        <header className={styles.header}>
          <span className={styles.tag}>First-Month Rent · Concordium Testnet</span>
          <span className={styles.status}>Renter: {S2_USER_ID}</span>
        </header>

        <h1 className={styles.title}>First-Month Rent Test Payment</h1>
        <p className={styles.subtitle}>
          After passing income pre-check for Unit B02, complete the Testnet CCD transfer with an encoded memo. Demo
          conversion rate: <strong>1 CCD = $1,000 USD</strong> (B02 monthly rent $6,900 → <strong>6.9 CCD</strong>).
          Payment amounts and accounts are public on Testnet; income and residency remain ZK-private.
        </p>

        {!payment && (
          <>
            <div className={styles.field}>
              <label htmlFor="pay-request-id">Verified Income Pre-Check Request ID</label>
              <input
                id="pay-request-id"
                className={`${styles.input} ${styles.mono}`}
                value={requestId}
                onChange={(e) => setRequestId(e.target.value)}
                placeholder="req_..."
                disabled={busy !== null}
              />
            </div>

            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
              <div className={styles.field}>
                <label htmlFor="pay-room-id">Room ID</label>
                <input
                  id="pay-room-id"
                  className={styles.input}
                  value={roomId}
                  onChange={(e) => setRoomId(e.target.value)}
                  disabled={busy !== null}
                />
              </div>
              <div className={styles.field}>
                <label htmlFor="pay-lease-id">Lease ID</label>
                <input
                  id="pay-lease-id"
                  className={styles.input}
                  value={leaseId}
                  onChange={(e) => setLeaseId(e.target.value)}
                  disabled={busy !== null}
                />
              </div>
            </div>

            <div className={styles.actions}>
              <button
                type="button"
                className={styles.primary}
                onClick={handleCreateIntent}
                disabled={busy !== null || !requestId.trim()}
              >
                {busy === "create" ? "Creating Payment Intent…" : "Create Testnet Payment Intent"}
              </button>
            </div>
          </>
        )}

        {error && (
          <div className={styles.bannerError} role="alert" style={{ marginTop: 12 }}>
            <strong>Payment Error</strong>
            <span>{error}</span>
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
                <button
                  type="button"
                  className={styles.danger}
                  onClick={handleCancelIntent}
                  disabled={busy !== null}
                >
                  {busy === "cancel" ? "Cancelling…" : "Cancel Payment"}
                </button>
              </div>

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
                <a className={styles.primary} href="/b02">
                  Continue to Residency Status (/b02) →
                </a>
              </div>
            </>
          )}

          {payment.status === "cancelled" && (
            <>
              <div className={styles.bannerWarn} role="status">
                <strong>Payment Cancelled</strong>
                <span>
                  This payment intent was cancelled ({payment.failureCode ?? "wallet_cancelled"}). Rent remains unpaid
                  and occupancy cannot be confirmed until a valid payment is completed.
                </span>
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.primary} onClick={handleStartFreshIntent}>
                  Create New Payment Intent
                </button>
              </div>
            </>
          )}

          {payment.status === "failed" && (
            <>
              <div className={styles.bannerError} role="status">
                <strong>Payment Verification Failed</strong>
                <span>
                  Reason: <code>{payment.failureCode ?? "verification_failed"}</code>. The reported transaction did not
                  match this payment intent or was rejected on-chain.
                </span>
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.primary} onClick={handleStartFreshIntent}>
                  Create New Payment Intent
                </button>
              </div>
            </>
          )}

          <p className={styles.meta}>
            Payment {payment.paymentId} · Network: {payment.network} (simulation) · Refresh safe via URL query
          </p>
        </section>
      )}

      {history.length > 0 && (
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
