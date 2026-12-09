// Reviews are voluntary and live under resident services, outside numbered progress.
import { createContext, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { getPaymentProgress } from "../api/payments";
import { listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { getResidency, type Residency } from "../api/residency";
import { text as t } from "../i18n";
import styles from "./Workspace.module.css";

export type StepState = "done" | "current" | "locked" | "unknown";
export interface Step { label: string; href: string; state: StepState; hint: string }

const verified = (item: RequestSummary) => item.proofStatus === "verified";
const finished = (item: RequestSummary) =>
  ["completed", "confirmed", "published"].includes(item.businessStatus) || verified(item);

interface Facts {
  requests: RequestSummary[] | null;
  residency: Residency | null;
  payments: "enabled" | "disabled" | "unknown";
  // null while the current lease's verified payment status is unavailable.
  paymentConfirmed: boolean | null;
}

function buildSteps(f: Facts): Step[] {
  const req = f.requests;
  const has = (action: string, test: (item: RequestSummary) => boolean) =>
    req ? req.some((item) => item.action === action && test(item)) : null;

  const precheckDone = has("income_precheck", (item) => verified(item) && item.businessStatus === "completed");
  const occupancy = f.residency ? f.residency.occupancyStatus === "confirmed" : null;
  const credential = f.residency?.credentialStatus ?? null;
  const paymentDone = f.paymentConfirmed;
  const issued = credential === "issued";

  const state = (done: boolean | null, unlocked: boolean | null): StepState => {
    if (done) return "done";
    if (done === null || unlocked === null) return "unknown";
    return unlocked ? "current" : "locked";
  };

  const paymentUnlocked = f.payments === "unknown" ? null : f.payments === "enabled" && !!precheckDone;
  return [
    { label: t("Income pre-check", "收入预检"), href: "/status?view=precheck", state: state(precheckDone, true), hint: t("Start in chat and prove eligibility in your wallet", "在对话里发起，钱包出证") },
    {
      label: t("First rent payment", "首月付款"), href: "/status?view=payment",
      state: paymentDone ? "done" : precheckDone === null || paymentDone === null ? "unknown" : state(false, paymentUnlocked),
      hint: f.payments === "disabled" ? t("Testnet payments are unavailable", "服务端暂未开放测试网付款") : paymentDone === null ? t("Payment status unknown", "付款状态未知") : precheckDone ? t("Pay in testnet CCD", "测试网 CCD 付款") : t("Complete the income pre-check first", "需先通过收入预检"),
    },
    { label: t("Confirm move-in", "确认搬入"), href: "/status?view=residency", state: state(occupancy, paymentDone), hint: paymentDone ? t("Confirm once you have moved in", "实际搬入后确认入住") : paymentDone === null ? t("Payment status unknown", "付款状态未知") : t("Complete payment first", "需先完成付款") },
    { label: t("Residence credential", "居住凭证"), href: "/status?view=residency", state: credential === "revoked" ? "locked" : state(credential === null ? null : issued, occupancy), hint: credential === "revoked" ? t("Credential revoked. Contact the property team.", "凭证已撤销，请联系物业") : occupancy ? t("Track issuance", "查看签发进度") : t("Confirm move-in first", "需先确认搬入") },
    { label: t("Resident parking", "居民停车"), href: "/status?view=parking", state: state(has("parking_general", finished), credential === null ? null : issued), hint: issued ? t("Check parking eligibility", "办理停车资格") : t("Residence credential required", "需先取得居住凭证") },
    { label: t("Facility booking", "设施预订"), href: "/status?view=facilities", state: state(has("facility_booking", finished), credential === null ? null : issued), hint: issued ? t("Book in chat", "在对话里预订") : t("Residence credential required", "需先取得居住凭证") },
  ];
}

const stateLabels = (): Record<StepState, string> => ({ done: t("Complete", "已完成"), current: t("Available", "可办理"), locked: t("Locked", "未解锁"), unknown: t("Unknown", "状态未知") });

// Loads the facts once per refresh and derives the steps; shared by the progress bar and the
// overview's "next step" card so both always agree.
export const ReportResidency = createContext<(next: Residency) => void>(() => {});
export const RefreshPaymentProgress = createContext<() => void>(() => {});

export function useJourneySteps(refresh = 0, residencyDetail = false) {
  const [facts, setFacts] = useState<Facts>({ requests: null, residency: null, payments: "unknown", paymentConfirmed: null });
  const [paymentVersion, setPaymentVersion] = useState(0);
  const refreshPaymentProgress = useCallback(() => setPaymentVersion(value => value + 1), []);

  const reportResidency = useCallback((next: Residency) => {
    setFacts(old => old.residency?.occupancyStatus === next.occupancyStatus && old.residency?.credentialStatus === next.credentialStatus
      ? old : { ...old, residency: next });
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const live = () => !controller.signal.aborted;
    void listRequests(["income_precheck", "parking_general", "facility_booking"], 50, S2_USER_ID, controller.signal)
      .then((page) => live() && setFacts((f) => ({ ...f, requests: page.items })))
      .catch(() => undefined);
    if (!residencyDetail) void getResidency(controller.signal).then(data => live() && reportResidency(data)).catch(() => undefined);
    return () => controller.abort();
  }, [refresh, residencyDetail, reportResidency]);

  useEffect(() => {
    const controller = new AbortController();
    void getPaymentProgress(controller.signal).then(({ paymentsEnabled, paymentConfirmed }) => {
      if (!controller.signal.aborted) setFacts(f => ({
        ...f, payments: paymentsEnabled ? "enabled" : "disabled", paymentConfirmed,
      }));
    }).catch(() => {
      if (!controller.signal.aborted) setFacts(f => ({ ...f, payments: "unknown", paymentConfirmed: null }));
    });
    return () => controller.abort();
  }, [refresh, paymentVersion]);

  return { steps: buildSteps(facts), reportResidency, refreshPaymentProgress };
}

// Index of the step a sub-page (?view=…) belongs to. Residency covers steps 3 and 4: pick the first
// of them that is not done yet, otherwise the last.
function viewStepIndex(steps: Step[], view: string): number {
  const matches = steps.flatMap((step, index) => (step.href === `/status?view=${view}` ? [index] : []));
  if (!matches.length) return -1;
  return matches.find((index) => steps[index].state !== "done") ?? matches[matches.length - 1];
}

// Full bar on the overview; on a sub-page (view set) it shrinks to a one-line breadcrumb that expands.
export function JourneyProgress({ steps, view }: { steps: Step[]; view?: string }) {
  const stateLabel = stateLabels();
  const list = useRef<HTMLOListElement>(null);
  const doneCount = steps.filter((step) => step.state === "done").length;
  const currentIndex = steps.findIndex((step) => step.state !== "done");
  const viewIndex = view ? viewStepIndex(steps, view) : -1;
  const [open, setOpen] = useState(false);

  // When the row scrolls horizontally (narrow screens), bring the current step into view without
  // moving the page vertically.
  useLayoutEffect(() => {
    const ol = list.current;
    if (!ol || ol.scrollWidth <= ol.clientWidth) return;
    const item = ol.querySelector<HTMLElement>('[aria-current="step"]');
    if (!item) return;
    ol.scrollLeft = Math.max(0, item.offsetLeft - (ol.clientWidth - item.offsetWidth) / 2);
  }, [currentIndex, open]);

  const items = (
    <ol ref={list}>
      {steps.map((step, index) => (
        <li key={step.label} data-state={step.state} aria-current={index === currentIndex ? "step" : undefined}>
          {step.state === "locked" ? (
            <span className={styles.journeyStep} title={step.hint}>
              <b aria-hidden="true">{index + 1}</b>{step.label}
              <small>{stateLabel[step.state]} · {step.hint}</small>
            </span>
          ) : (
            <a className={styles.journeyStep} href={step.href} title={step.hint}>
              <b aria-hidden="true">{step.state === "done" ? "✓" : index + 1}</b>{step.label}
              <small>{stateLabel[step.state]}{step.state === "done" ? "" : " · " + step.hint}</small>
            </a>
          )}
        </li>
      ))}
    </ol>
  );

  if (view && viewIndex >= 0) {
    const step = steps[viewIndex];
    return (
      <nav className={`${styles.journey} ${styles.journeyCrumb}`} aria-label={t("Rental progress", "租住全流程进度")}>
        <button type="button" className={styles.journeyCrumbToggle} aria-expanded={open}
          aria-controls="journey-steps" onClick={() => setOpen((value) => !value)}>
          {t(`Step ${viewIndex + 1} of ${steps.length}`, `第 ${viewIndex + 1} 步，共 ${steps.length} 步`)} · {step.label}
          <small>{stateLabel[step.state]} · {t("Complete", "已完成")} {doneCount}/{steps.length}</small>
          <span aria-hidden="true">›</span>
        </button>
        <div id="journey-steps" hidden={!open}>{items}</div>
      </nav>
    );
  }

  return (
    <nav className={styles.journey} aria-label={t("Rental progress", "租住全流程进度")}>
      <p className={styles.journeySummary}>
        {t(`Rental progress · ${doneCount} of ${steps.length} complete`, `租住流程 · 已完成 ${doneCount} / ${steps.length} 步`)}
      </p>
      {items}
    </nav>
  );
}
