import { flowLabel } from "../flowLabels";
import { useLocale } from "../i18n";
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
import { getResidency } from "../api/residency";
import { requestWalletProof } from "../wallet/concordium";
import { Deadline, formatNotice, NoticeDetail, toNotice, type Notice } from "../components/Feedback";
import styles from "../components/StageTwo.module.css";
import workspace from "../components/Workspace.module.css";
import { recordTime, requestSummary, statusLabel } from "../components/RequestRecord";

type District = "apartments" | "villas";
const ZONES: { id: ZoneId; district: District; en: string; zh: string; buildings: string }[] = [
  { id: "A", district: "apartments", en: "Tree-lined parking", zh: "林荫停车区", buildings: "A01–A04" },
  { id: "B", district: "apartments", en: "Riverside parking", zh: "河畔停车区", buildings: "B01–B04" },
  { id: "C", district: "apartments", en: "Garden parking", zh: "花园停车区", buildings: "C01–C04" },
  { id: "D", district: "apartments", en: "Scenic parking", zh: "观景停车区", buildings: "D01–D04" },
  { id: "E", district: "villas", en: "Villa parking", zh: "别墅停车区", buildings: "E01–E02" },
];
const DISTRICTS = ["apartments", "villas"] as const;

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
  const { t } = useLocale();
  const [selectedZone, setSelectedZone] = useState<ZoneId>("B");
  const [request, setRequest] = useState<ZRentRequest | null>(null);
  const [proof, setProof] = useState<ProofRequest | null>(null);
  const [recent, setRecent] = useState<RequestSummary[]>([]);
  const [historyStatus, setHistoryStatus] = useState<"loading" | "ready" | "error">("loading");
  const historySequence = useRef(0);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<Notice | null>(null);
  const [walletNotice, setWalletNotice] = useState<string | null>(null);
  const [rezoneOpen, setRezoneOpen] = useState(false);
  // Set once the zone comes from a request or the user's own pick, so the residency default never overrides it.
  const zoneChosen = useRef(false);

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
    let cancelled = false;
    // Default the zone from a confirmed residency; otherwise keep "B".
    getResidency()
      .then((residency) => {
        if (cancelled || zoneChosen.current || residency.occupancyStatus !== "confirmed") return;
        const residencyZone = ZONES.find((z) => z.id === residency.zoneId)?.id;
        if (residencyZone) setSelectedZone(residencyZone);
      })
      .catch(() => undefined);
    if (!id) {
      return () => {
        cancelled = true;
      };
    }
    setBusy("load");
    getRequest(id, S2_USER_ID)
      .then((req) => {
        if (cancelled) return;
        setRequest(req);
        const requestedZone = ZONES.find((option) => option.id === req.data.zoneId);
        if (requestedZone) {
          zoneChosen.current = true;
          setSelectedZone(requestedZone.id);
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(toNotice(err));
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
    setError(toNotice(err));
  }

  async function handleStartRequest() {
    zoneChosen.current = true;
    setBusy("create");
    setError(null);
    setWalletNotice(null);
    try {
      const created = await createParkingRequest(selectedZone, undefined, S2_USER_ID);
      setRequest(created);
      setRezoneOpen(false);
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
          setWalletNotice("没有检测到 Concordium 浏览器钱包。请先安装并解锁钱包扩展，再点“打开钱包”。");
          return;
        case "error":
          setWalletNotice("钱包未能生成证明，请检查钱包后重试。");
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
        setWalletNotice("核验服务暂时不可用，本次请求已保留，请稍后重试。");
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
      const requestedZone = ZONES.find((option) => option.id === loaded.data.zoneId);
      if (requestedZone) {
        zoneChosen.current = true;
        setSelectedZone(requestedZone.id);
      }
      syncUrlRequestId(loaded.requestId);
    } catch (err) {
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  const zone = request?.data.zoneId ?? selectedZone;
  const selectedDistrict = ZONES.find((option) => option.id === selectedZone)!.district;
  function chooseZone(id: ZoneId) {
    zoneChosen.current = true;
    setSelectedZone(id);
  }
  // An in-progress request (still to confirm / waiting for the wallet) goes to the top and the zone
  // form folds into "换个区域重新申请"; finished requests keep the form open below the card.
  const inProgress = view === "confirm" || view === "waiting";
  const formFolded = inProgress && !rezoneOpen;

  const errorBanner = error && (
    <div className={styles.bannerError} role="alert" style={{ marginTop: 12 }}>
      <strong>{flowLabel("办理出错")}</strong>
      <span>{formatNotice(error)}</span>
      <NoticeDetail code={error.code} />
      <span>
        {flowLabel("办理停车前，需要物业已确认入住并为你签发居住凭证。")}{" "}
        <a className={styles.link} href="/status?view=residency">
          {flowLabel("查看入住凭证 →")}
        </a>
      </span>
    </div>
  );

  const zoneForm = (
      <section className={workspace.parkingForm} aria-labelledby="parking-title">
        <header className={workspace.serviceIntro}>
          <div>
            <h2 id="parking-title">{request ? flowLabel("重新选择停车区域") : flowLabel("居民停车")}</h2>
            <p>{flowLabel("选择停车区域，使用居住凭证核验资格。物业需先确认入住并签发凭证。")}</p>
          </div>
          {inProgress && (
            <button
              type="button"
              className={workspace.secondary}
              aria-expanded={rezoneOpen}
              aria-controls="parking-zone-form"
              onClick={() => setRezoneOpen((open) => !open)}
            >
              {rezoneOpen ? flowLabel("收起") : flowLabel("换个区域重新申请")}
            </button>
          )}
        </header>

        <div id="parking-zone-form" hidden={formFolded}>
          <div className={workspace.parkingPicker}>
            <section className={workspace.parkingDistricts} aria-labelledby="parking-district-title">
              <span className={workspace.parkingStep}>{t("Step 1 of 2", "第 1 步，共 2 步")}</span>
              <h3 id="parking-district-title">{t("Choose a building group", "选择居住大区")}</h3>
              {DISTRICTS.map((district) => {
                const apartments = district === "apartments";
                const active = selectedDistrict === district;
                const firstZone = apartments ? "A" : "E";
                return <button type="button" key={district} aria-pressed={active}
                  disabled={busy !== null} onClick={() => chooseZone(active ? selectedZone : firstZone)}>
                  <strong>{apartments ? t("Apartment district", "公寓区") : t("Villa district", "别墅区")}</strong>
                  <small>{apartments ? t("16 buildings · 4 parking zones", "16 栋楼 · 4 个停车区") : t("2 buildings · 1 parking zone", "2 栋楼 · 1 个停车区")}</small>
                </button>;
              })}
            </section>
            <section className={workspace.parkingZonePanel} aria-labelledby="parking-zone-title">
              <span className={workspace.parkingStep}>{t("Step 2 of 2", "第 2 步，共 2 步")}</span>
              <h3 id="parking-zone-title">{t("Choose a parking zone", "选择具体停车区")}</h3>
              <div className={workspace.parkingZoneDeck}>
                {DISTRICTS.map((district) => <div className={workspace.parkingZoneChoices} key={district}
                  aria-hidden={district !== selectedDistrict}>
                  {ZONES.filter((option) => option.district === district).map((option) =>
                    <button key={option.id} type="button" aria-pressed={selectedZone === option.id}
                      disabled={busy !== null || selectedDistrict !== district} onClick={() => chooseZone(option.id)}>
                      <strong>{t(option.en, option.zh)}</strong>
                      <small>{t(`Zone ${option.id}`, `${option.id} 区`)} · {option.buildings}</small>
                    </button>
                  )}
                </div>)}
              </div>
              <button type="button" className={workspace.parkingCheck} onClick={handleStartRequest} disabled={busy !== null}>
                {busy === "create" ? flowLabel("正在创建申请…")
                  : request ? t(`Start a new Zone ${selectedZone} request`, `发起新的 ${selectedZone} 区申请`)
                  : t(`Check eligibility for Zone ${selectedZone}`, `核验 ${selectedZone} 区停车资格`)}
              </button>
            </section>
          </div>
        </div>

        {!request && errorBanner}
      </section>
  );

  return (
    <div className={workspace.parkingLayout} data-request-open={!!request}>
      {!request && zoneForm}

      {request && view && (
        <section className={styles.card} aria-label={flowLabel("当前停车申请")}>
          <header className={styles.header}>
            <span className={styles.tag}>{t(`Zone ${zone} parking request`, `${zone} 区停车申请`)}</span>
            <span className={styles.status}>{statusLabel(request)}</span>
          </header>

          <h2 className={styles.title}>{t(`General parking in Zone ${zone}`, `${zone} 区普通停车资格`)}</h2>
          <p className={styles.subtitle}>
            {t(`Use your Residence credential to prove you live in Zone ${zone}. Your building and unit number stay private.`, `用钱包里的居住凭证证明“我住在 ${zone} 区的楼栋里”。只证明这一点，不会透露你的具体楼栋、房号或其他信息。`)}
          </p>

          {view === "confirm" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>{flowLabel("第 1 步 · 确认用途")}</strong>
                <span>
                  {t(`Confirm that you want to verify residency for parking in Zone ${zone}. This creates a single-use proof request and opens Concordium Wallet.`, `确认你要为 ${zone} 区停车核验居住资格。确认后会生成一次性的核验请求，并打开 Concordium 钱包。`)}
                </span>
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={handleConfirmAndProve}
                  disabled={busy !== null}
                >
                  {busy === "confirm" ? flowLabel("正在确认…") : flowLabel("确认并打开 Concordium 钱包")}
                </button>
              </div>
            </>
          )}

          {view === "waiting" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>{flowLabel("第 2 步 · 在钱包里出示居住证明")}</strong>
                <span>
                  {flowLabel("请在 Concordium 浏览器钱包里同意出示证明。")}
                  {proof && <> {flowLabel("本次请求有效至")} <Deadline iso={proof.expiresAt} /></>}
                </span>
                {request.proofStatus === "user_cancelled" && (
                  <span>{flowLabel("你关闭了钱包窗口。本次请求仍有效，点下方按钮重试即可。")}</span>
                )}
                {request.proofStatus === "service_error" && (
                  <span>{flowLabel("核验服务暂时不可用，本次请求仍有效，请点下方按钮重试。")}</span>
                )}
                {walletNotice && <span>{flowLabel(walletNotice)}</span>}
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={() => openWallet(request.requestId)}
                  disabled={busy !== null}
                >
                  {busy === "wallet" ? flowLabel("等待钱包确认…") : flowLabel("打开 Concordium 钱包")}
                </button>
              </div>

              {import.meta.env.DEV && new URLSearchParams(location.search).get("dev") === "1" && (
                <details className={styles.details}>
                  <summary>{flowLabel("开发模拟（仅开发环境）")}</summary>
                  <div className={styles.devButtons}>
                    <button
                      type="button"
                      disabled={busy !== null}
                      onClick={() => handleDevOutcome("proof_not_obtained")}
                    >
                      {flowLabel("记录未取得合格证明")}
                    </button>
                    <button
                      type="button"
                      disabled={busy !== null}
                      onClick={() => handleDevOutcome("user_cancelled")}
                    >
                      {flowLabel("记录用户取消")}
                    </button>
                  </div>
                </details>
              )}
            </>
          )}

          {view === "verified" && (
            <div className={styles.bannerSuccess} role="status">
              <strong>{t(`Eligible for general parking in Zone ${zone}`, `核验通过：你可以在 ${zone} 区普通车位停车`)}</strong>
              <span>
                {flowLabel("居住证明已通过校验。注意：这只代表你有资格，不会自动分配固定车位。")}
              </span>
            </div>
          )}

          {view === "not_obtained" && (
            <div className={styles.bannerWarn} role="status">
              <strong>{t(`Qualifying proof unavailable for Zone ${zone}`, `未能出示 ${zone} 区的合格居住证明`)}</strong>
              <span>
                {t(`Your wallet could not generate a qualifying proof for Zone ${zone}. Choose another zone below to start a new request.`, `钱包无法为 ${zone} 区生成符合条件的证明（例如 B02 住户申请 A 区）。请在下方换一个区域，重新发起申请。`)}
              </span>
            </div>
          )}

          {(view === "expired" || view === "failed") && (
            <div className={styles.bannerError} role="status">
              <strong>
                {view === "expired"
                  ? flowLabel("核验请求已过期，请重新发起停车申请。")
                  : flowLabel("核验未通过，请重新发起停车申请。")}
              </strong>
            </div>
          )}

          {errorBanner}

          <details className={styles.details}>
            <summary>{flowLabel("技术详情")}</summary>
            <dl className={styles.rows}>
              <div>
                <dt>{flowLabel("申请编号")}</dt>
                <dd className={styles.mono}>{request.requestId}</dd>
              </div>
              <div>
                <dt>{flowLabel("状态码")}</dt>
                <dd className={styles.mono}>{request.businessStatus} · {request.proofStatus}</dd>
              </div>
              <div>
                <dt>{flowLabel("证明语句")}</dt>
                <dd className={styles.mono}>AttributeInSet(buildingId ∈ Zone {zone})</dd>
              </div>
              {proof && (
                <div>
                  <dt>{flowLabel("允许的楼栋")}</dt>
                  <dd className={styles.mono}>
                    {proof.statement.type === "AttributeInSet" ? proof.statement.set.join(", ") : "-"}
                  </dd>
                </div>
              )}
              <div>
                <dt>{t("Rule version", "规则版本")}</dt>
                <dd className={styles.mono}>{request.data.ruleVersion}</dd>
              </div>
              {request.data.receiptId && (
                <div>
                  <dt>{flowLabel("核验回执")}</dt>
                  <dd className={styles.mono}>{request.data.receiptId}</dd>
                </div>
              )}
              <div>
                <dt>{flowLabel("记录版本（Version）")}</dt>
                <dd className={styles.mono}>{request.version}</dd>
              </div>
            </dl>
          </details>
        </section>
      )}

      {request && zoneForm}

      <section className={workspace.parkingHistory} aria-labelledby="parking-history-title">
        <header className={workspace.asideHeader}>
          <h3 id="parking-history-title">{flowLabel("停车申请记录")}</h3>
          <button type="button" className={workspace.textAction} disabled={historyStatus === "loading"} onClick={refreshHistory}>{flowLabel("刷新")}</button>
        </header>
        {historyStatus === "error" && <p className={workspace.feedback} role="alert">{flowLabel("暂时无法读取停车申请记录。")}</p>}
        {recent.length === 0 && historyStatus !== "error" && (
          <p className={workspace.feedback} role="status">
            {historyStatus === "loading" ? flowLabel("正在加载停车申请…") : flowLabel("暂无停车申请记录。")}
          </p>
        )}
        <ul>
          {recent.map((item) => (
            <li key={item.requestId}>
              <div className={workspace.parkingRecord}>
                <span className={workspace.parkingState} data-complete={item.proofStatus === "verified"}>
                  {statusLabel(item)}
                </span>
                <strong>{requestSummary(item) || flowLabel("居民停车资格核验")}</strong>
                <time dateTime={item.updatedAt}>{recordTime(item.updatedAt)}</time>
              </div>
              <button type="button" className={workspace.textAction} onClick={() => handleLoadExisting(item.requestId)}
                disabled={busy !== null}>{flowLabel("查看")} <span aria-hidden="true">→</span></button>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
