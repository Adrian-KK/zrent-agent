import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  S2_USER_ID,
  createParkingRequest,
  getProofRequest,
  getRequest,
  listRequests,
  postConsent,
  postPresentation,
  postWalletOutcome,
  type ProofRequest,
  type RequestSummary,
  type WalletOutcome,
  type ZRentRequest,
  type ZoneId,
} from "../api/requests";
import { requestWalletProof } from "../wallet/concordium";
import styles from "../components/StageTwo.module.css";
import workspace from "../components/Workspace.module.css";
import { recordTime, statusLabel } from "../components/RequestRecord";

const ZONES: { id: ZoneId; buildings: string }[] = [
  { id: "A", buildings: "A01 – A04" },
  { id: "B", buildings: "B01 – B04" },
  { id: "C", buildings: "C01 – C04" },
  { id: "D", buildings: "D01 – D04" },
  { id: "E", buildings: "E01 – E02" },
];

function consentKey(requestId: string, version: number): string {
  const storageKey = `zrent:parking:consent:${requestId}:${version}`;
  try {
    const saved = sessionStorage.getItem(storageKey);
    if (saved) return saved;
    const fresh = `parking-consent-${crypto.randomUUID().replace(/-/g, "")}`;
    sessionStorage.setItem(storageKey, fresh);
    return fresh;
  } catch {
    return `parking-consent-${crypto.randomUUID().replace(/-/g, "")}`;
  }
}

function formatTime(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-US", { hour12: false });
}

function requestIdFromUrl(): string | null {
  return new URLSearchParams(window.location.search).get("requestId");
}

function syncUrlRequestId(requestId: string | null) {
  const url = new URL(window.location.href);
  if (requestId) url.searchParams.set("requestId", requestId);
  else url.searchParams.delete("requestId");
  window.history.replaceState(null, "", `${url.pathname}${url.search}`);
}

type View = "confirm" | "waiting" | "verified" | "not_obtained" | "expired" | "failed";

function viewOf(r: ZRentRequest): View {
  if (r.proofStatus === "expired" || r.businessStatus === "expired") return "expired";
  if (r.proofStatus === "proof_not_obtained") return "not_obtained";
  if (r.proofStatus === "verified") return "verified";
  if (r.proofStatus === "verification_failed") return "failed";
  if (r.nextAction === "open_wallet" || r.proofStatus === "service_error") return "waiting";
  return "confirm";
}

export function ParkingPage() {
  const [selectedZone, setSelectedZone] = useState<ZoneId>("B");
  const [request, setRequest] = useState<ZRentRequest | null>(null);
  const [proof, setProof] = useState<ProofRequest | null>(null);
  const [recent, setRecent] = useState<RequestSummary[]>([]);
  const [historyStatus, setHistoryStatus] = useState<"loading" | "ready" | "error">("loading");
  const historySequence = useRef(0);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [walletNotice, setWalletNotice] = useState<string | null>(null);

  useEffect(() => {
    document.title = "ZRent · Resident Parking Eligibility";
  }, []);

  async function refreshHistory() {
    const sequence = ++historySequence.current;
    setHistoryStatus("loading");
    try {
      const res = await listRequests(["parking_general"], 5, S2_USER_ID);
      if (sequence !== historySequence.current) return;
      setRecent(res.items);
      setHistoryStatus("ready");
    } catch {
      if (sequence === historySequence.current) setHistoryStatus("error");
    }
  }

  // Restore request from URL ?requestId=... on load/refresh.
  useEffect(() => {
    const id = requestIdFromUrl();
    void refreshHistory();
    if (!id) return;
    let cancelled = false;
    setBusy("load");
    getRequest(id, S2_USER_ID)
      .then((req) => {
        if (cancelled) return;
        setRequest(req);
        if (req.data.zoneId) setSelectedZone(req.data.zoneId);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(err instanceof ApiError ? `${err.message} (${err.code})` : "Cannot connect to backend.");
      })
      .finally(() => !cancelled && setBusy(null));
    return () => {
      cancelled = true;
    };
  }, []);

  const view = request ? viewOf(request) : null;

  useEffect(() => {
    if (!request || view !== "waiting") {
      setProof(null);
      return;
    }
    let cancelled = false;
    getProofRequest(request.requestId, S2_USER_ID)
      .then((p) => !cancelled && setProof(p))
      .catch(() => !cancelled && setProof(null));
    return () => {
      cancelled = true;
    };
  }, [request?.requestId, view]);

  async function recover(requestId: string, err: unknown): Promise<boolean> {
    if (err instanceof ApiError && (err.status === 409 || err.status === 410)) {
      try {
        const latest = await getRequest(requestId, S2_USER_ID);
        setRequest(latest);
        return true;
      } catch {
        return false;
      }
    }
    return false;
  }

  function showError(err: unknown) {
    setError(err instanceof ApiError ? `${err.message} (${err.code})` : "Unable to reach backend.");
  }

  async function handleStartRequest() {
    setBusy("create");
    setError(null);
    setWalletNotice(null);
    try {
      const created = await createParkingRequest(selectedZone, undefined, S2_USER_ID);
      setRequest(created);
      syncUrlRequestId(created.requestId);
      void refreshHistory();
    } catch (err) {
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  async function openWallet(requestId: string) {
    setBusy("wallet");
    setError(null);
    setWalletNotice(null);
    try {
      let challenge: ProofRequest;
      try {
        challenge = await getProofRequest(requestId, S2_USER_ID);
      } catch (err) {
        if (!(await recover(requestId, err))) showError(err);
        return;
      }
      setProof(challenge);

      const result = await requestWalletProof(challenge);
      switch (result.kind) {
        case "unavailable":
          setWalletNotice("Concordium Browser Wallet not detected. Please install and unlock the extension.");
          return;
        case "error":
          setWalletNotice(`Wallet error: ${result.message}. You can retry while the challenge is valid.`);
          return;
        case "cancelled": {
          const updated = await postWalletOutcome(requestId, "user_cancelled", S2_USER_ID);
          setRequest(updated);
          void refreshHistory();
          return;
        }
        case "presentation": {
          const updated = await postPresentation(requestId, result.presentation, S2_USER_ID);
          setRequest(updated);
          void refreshHistory();
          return;
        }
      }
    } catch (err) {
      if (await recover(requestId, err)) return;
      if (err instanceof ApiError && err.status === 503) {
        try {
          setRequest(await getRequest(requestId, S2_USER_ID));
        } catch {
          /* keep notice */
        }
        setWalletNotice("Concordium verifier is temporarily unavailable. Your challenge is preserved — please retry.");
        return;
      }
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  async function handleConfirmAndProve() {
    if (!request) return;
    setBusy("confirm");
    setError(null);
    let next: ZRentRequest;
    try {
      next = await postConsent(
        request.requestId,
        request.version,
        consentKey(request.requestId, request.version),
        { userId: S2_USER_ID },
      );
      setRequest(next);
      void refreshHistory();
    } catch (err) {
      if (!(await recover(request.requestId, err))) showError(err);
      setBusy(null);
      return;
    }
    setBusy(null);
    if (next.nextAction === "open_wallet") {
      await openWallet(next.requestId);
    }
  }

  async function handleDevOutcome(outcome: WalletOutcome) {
    if (!request) return;
    setBusy(outcome);
    setError(null);
    try {
      const updated = await postWalletOutcome(request.requestId, outcome, S2_USER_ID);
      setRequest(updated);
      void refreshHistory();
    } catch (err) {
      if (!(await recover(request.requestId, err))) showError(err);
    } finally {
      setBusy(null);
    }
  }

  async function handleLoadExisting(requestId: string) {
    setBusy("load");
    setError(null);
    setWalletNotice(null);
    try {
      const loaded = await getRequest(requestId, S2_USER_ID);
      setRequest(loaded);
      if (loaded.data.zoneId) setSelectedZone(loaded.data.zoneId);
      syncUrlRequestId(loaded.requestId);
    } catch (err) {
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className={workspace.parkingLayout} data-request-open={!!request}>
      <section className={workspace.parkingForm} aria-labelledby="parking-title">
        <header className={workspace.serviceIntro}>
          <div>
            <h2 id="parking-title">居民停车</h2>
            <p>选择停车区域，使用居住凭证核验资格。物业需先确认入住并签发凭证。</p>
          </div>
        </header>

        <div className={styles.zoneGrid} role="group" aria-label="选择停车区域">
          {ZONES.map((z) => {
            const active = selectedZone === z.id;
            return (
              <button
                key={z.id}
                type="button"
                className={`${styles.zoneBtn} ${active ? styles.zoneBtnActive : ""}`}
                onClick={() => setSelectedZone(z.id)}
                disabled={busy !== null}
                aria-pressed={active}
              >
                <strong>{z.id} 区</strong>
                {active && <span className={workspace.zoneSelected}>已选</span>}
                <span>{z.buildings}</span>
              </button>
            );
          })}
        </div>

        <div className={styles.actions}>
          <button
            type="button"
            className={styles.primary}
            onClick={handleStartRequest}
            disabled={busy !== null}
          >
            {busy === "create"
              ? "正在创建申请…"
              : request
                ? `发起新的 ${selectedZone} 区申请`
                : `核验 ${selectedZone} 区停车资格`}
          </button>
        </div>

        {error && (
          <div className={styles.bannerError} role="alert" style={{ marginTop: 12 }}>
            <strong>Request Error</strong>
            <span>{error}</span>
            <span>
              Make sure occupancy is confirmed and your Residence credential is issued (
              <a className={styles.link} href="/status?view=residency">
                check Residency Status
              </a>
              ).
            </span>
          </div>
        )}
      </section>

      {request && view && (
        <section className={styles.card} aria-label="Active Parking Request">
          <header className={styles.header}>
            <span className={styles.tag}>Zone {request.data.zoneId ?? selectedZone} Request</span>
            <span className={styles.status}>
              {request.businessStatus} · {request.proofStatus}
            </span>
          </header>

          <h2 className={styles.title}>Parking Zone {request.data.zoneId ?? selectedZone}</h2>
          <p className={styles.subtitle}>
            Statement: <code>AttributeInSet(buildingId ∈ Zone {request.data.zoneId ?? selectedZone})</code>
          </p>

          <dl className={styles.rows}>
            <div>
              <dt>Request ID</dt>
              <dd className={styles.mono}>{request.requestId}</dd>
            </div>
            <div>
              <dt>Rule Version</dt>
              <dd>{request.data.ruleVersion}</dd>
            </div>
            {proof && (
              <div>
                <dt>Allowed Buildings</dt>
                <dd className={styles.mono}>
                  {proof.statement.type === "AttributeInSet" ? proof.statement.set.join(", ") : "-"}
                </dd>
              </div>
            )}
            {request.data.receiptId && (
              <div>
                <dt>Verification Receipt</dt>
                <dd className={styles.mono}>{request.data.receiptId}</dd>
              </div>
            )}
          </dl>

          {view === "confirm" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>Step 1 · Confirm Purpose</strong>
                <span>
                  Confirm that you want to prove Residence membership in Zone {request.data.zoneId ?? selectedZone}{" "}
                  parking. A fresh single-use ZK challenge will be generated.
                </span>
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={handleConfirmAndProve}
                  disabled={busy !== null}
                >
                  {busy === "confirm" ? "Confirming…" : "Confirm & Open Concordium Wallet"}
                </button>
              </div>
            </>
          )}

          {view === "waiting" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>Step 2 · Present Residence Proof in Wallet</strong>
                <span>
                  Approve the ZK set-membership proof in Concordium Browser Wallet
                  {proof ? ` (challenge valid until ${formatTime(proof.expiresAt)})` : ""}.
                </span>
                {request.proofStatus === "user_cancelled" && (
                  <span>You cancelled the wallet prompt. Click below to retry with the same challenge.</span>
                )}
                {request.proofStatus === "service_error" && (
                  <span>Verifier temporarily unavailable. Your challenge is still active — retry below.</span>
                )}
                {walletNotice && <span>{walletNotice}</span>}
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={() => openWallet(request.requestId)}
                  disabled={busy !== null}
                >
                  {busy === "wallet" ? "Waiting for Wallet…" : "Open Concordium Wallet"}
                </button>
              </div>

              {import.meta.env.DEV && new URLSearchParams(location.search).get("dev") === "1" && (
                <details className={styles.details}>
                  <summary>Dev Simulation Controls</summary>
                  <div className={styles.devButtons}>
                    <button
                      type="button"
                      disabled={busy !== null}
                      onClick={() => handleDevOutcome("proof_not_obtained")}
                    >
                      Record proof_not_obtained
                    </button>
                    <button
                      type="button"
                      disabled={busy !== null}
                      onClick={() => handleDevOutcome("user_cancelled")}
                    >
                      Record user_cancelled
                    </button>
                  </div>
                </details>
              )}
            </>
          )}

          {view === "verified" && (
            <div className={styles.bannerSuccess} role="status">
              <strong>Eligible for Zone {request.data.zoneId ?? selectedZone} General Parking</strong>
              <span>
                Your Residence ZK proof passed Concordium verification. Note: confirmed eligibility does not
                automatically assign a specific parking stall.
              </span>
            </div>
          )}

          {view === "not_obtained" && (
            <div className={styles.bannerWarn} role="status">
              <strong>Proof Not Obtained</strong>
              <span>
                Your wallet could not generate a qualifying Residence proof for Zone{" "}
                {request.data.zoneId ?? selectedZone} (for example, a B02 resident applying for Zone A). Select another
                zone above to start a new request.
              </span>
            </div>
          )}

          {(view === "expired" || view === "failed") && (
            <div className={styles.bannerError} role="status">
              <strong>
                {view === "expired"
                  ? "Challenge expired — please start a new parking request."
                  : "Verification failed — please start a new parking request."}
              </strong>
            </div>
          )}

          <p className={styles.meta}>
            Request {request.requestId} · Version {request.version} · Refresh safe via URL query
          </p>
        </section>
      )}

      <section className={workspace.parkingHistory} aria-labelledby="parking-history-title">
        <header className={workspace.asideHeader}>
          <h3 id="parking-history-title">停车申请记录</h3>
          <button type="button" className={workspace.textAction} disabled={historyStatus === "loading"} onClick={refreshHistory}>刷新</button>
        </header>
        {historyStatus === "error" && <p className={workspace.feedback} role="alert">暂时无法读取停车申请记录。</p>}
        {recent.length === 0 && historyStatus !== "error" && (
          <p className={workspace.feedback} role="status">
            {historyStatus === "loading" ? "正在加载停车申请…" : "暂无停车申请记录。"}
          </p>
        )}
        <ul>
          {recent.map((item) => (
            <li key={item.requestId}>
              <div className={workspace.parkingRecord}>
                <span className={workspace.parkingState} data-complete={item.proofStatus === "verified"}>
                  {statusLabel(item)}
                </span>
                <strong>{item.summary || "居民停车资格核验"}</strong>
                <time dateTime={item.updatedAt}>{recordTime(item.updatedAt)}</time>
              </div>
              <button type="button" className={workspace.textAction} onClick={() => handleLoadExisting(item.requestId)}
                disabled={busy !== null}>查看 <span aria-hidden="true">→</span></button>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
