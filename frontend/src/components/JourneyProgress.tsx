// Seven-step renter journey. Every lock/unlock is derived from backend-verified records and the
// payments switch; nothing here hardcodes which step is reachable.
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { DEMO_B02_LEASE_ID, getPaymentsAvailability, listPayments } from "../api/payments";
import { listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { getResidency, type Residency } from "../api/residency";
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
  // null = the payment list could not be read, so we do not know whether rent was paid.
  paymentConfirmed: boolean | null;
}

function buildSteps(f: Facts): Step[] {
  const req = f.requests;
  const has = (action: string, test: (item: RequestSummary) => boolean) =>
    req ? req.some((item) => item.action === action && test(item)) : null;

  const precheckDone = has("income_precheck", (item) => verified(item) && item.businessStatus === "completed");
  const occupancy = f.residency ? f.residency.occupancyStatus === "confirmed" : null;
  const credential = f.residency?.credentialStatus ?? null;
  // Occupancy is only confirmed by the property after a verified payment, so it also proves step 2.
  const paymentDone = occupancy === true || f.paymentConfirmed === true ? true : f.paymentConfirmed === null ? null : false;
  const issued = credential === "issued";

  const state = (done: boolean | null, unlocked: boolean | null): StepState => {
    if (done) return "done";
    if (done === null || unlocked === null) return "unknown";
    return unlocked ? "current" : "locked";
  };

  const paymentUnlocked = f.payments === "unknown" ? null : f.payments === "enabled" && !!precheckDone;
  return [
    { label: "收入预检", href: "/status?view=precheck", state: state(precheckDone, true), hint: "在对话里发起，钱包出证" },
    {
      label: "首月付款", href: "/status?view=payment",
      state: paymentDone ? "done" : precheckDone === null || paymentDone === null ? "unknown" : state(false, paymentUnlocked),
      hint: f.payments === "disabled" ? "服务端暂未开放测试网付款" : paymentDone === null ? "暂时读不到付款记录，请稍后刷新" : precheckDone ? "测试网 CCD 付款" : "需先通过收入预检",
    },
    { label: "物业确认搬入", href: "/status?view=residency", state: state(occupancy, paymentDone), hint: paymentDone ? "等待物业确认" : paymentDone === null ? "付款状态未知" : "需先完成付款" },
    { label: "居住凭证", href: "/status?view=residency", state: state(credential === null ? null : issued, occupancy), hint: occupancy ? "签发后可在钱包查看" : "需先确认搬入" },
    { label: "居民停车", href: "/status?view=parking", state: state(has("parking_general", finished), credential === null ? null : issued), hint: issued ? "办理停车资格" : "需先取得居住凭证" },
    { label: "匿名评价", href: "/status?view=reviews", state: state(has("resident_review", finished), credential === null ? null : issued), hint: issued ? "住户匿名发布" : "需先取得居住凭证" },
    { label: "设施预订", href: "/", state: state(has("facility_booking", finished), credential === null ? null : issued), hint: issued ? "在对话里预订" : "需先取得居住凭证" },
  ];
}

const stateLabel: Record<StepState, string> = { done: "已完成", current: "可办理", locked: "未解锁", unknown: "状态未知" };

// Loads the facts once per refresh and derives the seven steps; shared by the progress bar and the
// overview's "next step" card so both always agree.
export function useJourneySteps(refresh = 0): Step[] {
  const [facts, setFacts] = useState<Facts>({ requests: null, residency: null, payments: "unknown", paymentConfirmed: false });

  useEffect(() => {
    const controller = new AbortController();
    const live = () => !controller.signal.aborted;
    void listRequests(["income_precheck", "parking_general", "resident_review", "facility_booking"], 50, S2_USER_ID, controller.signal)
      .then((page) => live() && setFacts((f) => ({ ...f, requests: page.items })))
      .catch(() => undefined);
    void getResidency().then((residency) => live() && setFacts((f) => ({ ...f, residency }))).catch(() => undefined);
    void getPaymentsAvailability().then(async (availability) => {
      if (!live()) return;
      setFacts((f) => ({ ...f, payments: availability.state }));
      if (availability.state !== "enabled") return;
      // Only the seeded B02 demo lease can be listed without knowing a lease id (see report gap).
      // A failed lookup must surface as "状态未知", never as "可办理".
      const items = await listPayments(DEMO_B02_LEASE_ID, S2_USER_ID).then((res) => res.items).catch(() => null);
      if (live()) setFacts((f) => ({ ...f, paymentConfirmed: items === null ? null : items.some((p) => p.status === "confirmed") }));
    });
    return () => controller.abort();
  }, [refresh]);

  return buildSteps(facts);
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
      <nav className={`${styles.journey} ${styles.journeyCrumb}`} aria-label="租住全流程进度">
        <button type="button" className={styles.journeyCrumbToggle} aria-expanded={open}
          aria-controls="journey-steps" onClick={() => setOpen((value) => !value)}>
          租住流程 {viewIndex + 1}/{steps.length} · {step.label}
          <small>{stateLabel[step.state]} · 已完成 {doneCount}/{steps.length}</small>
          <span aria-hidden="true">›</span>
        </button>
        <div id="journey-steps" hidden={!open}>{items}</div>
      </nav>
    );
  }

  return (
    <nav className={styles.journey} aria-label="租住全流程进度">
      <p className={styles.journeySummary}>
        租住流程 · 已完成 {doneCount} / {steps.length} 步
      </p>
      {items}
    </nav>
  );
}
