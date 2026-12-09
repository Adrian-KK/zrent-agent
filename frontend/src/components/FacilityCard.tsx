import { useEffect, useRef, useState } from "react";
import { facilityNames as names, getBooking, type BookingDetail, type FacilitySlot } from "../api/facilities";
import { getProofRequest, getRequest, postConsent, postPresentation, postWalletOutcome, type ZRentRequest } from "../api/requests";
import { useLocale } from "../i18n";
import { requestWalletProof } from "../wallet/concordium";
import { Deadline, formatNotice, NoticeDetail, toNotice, type Notice } from "./Feedback";
import styles from "./C03Card.module.css";

type Copy = [string, string];
const requestStates: Record<string, Copy> = {
  awaiting_confirmation: ["Awaiting confirmation", "待你确认"], awaiting_proof: ["Awaiting Residence proof", "等待居住证明"],
  processing: ["Verifying proof", "正在核验"], confirmed: ["Booking recorded", "预约已登记"],
  completed: ["Request completed", "申请已完成"], slot_conflict: ["Slot unavailable", "时段已被占用"],
  expired: ["Request expired", "申请已过期"], stale_version: ["Booking changed", "预约已变更"], failed: ["Request unsuccessful", "申请未完成"],
};
const bookingStates: Record<BookingDetail["status"], Copy> = {
  confirmed: ["Booked", "已预约"], cancelled: ["Cancelled", "已取消"], superseded: ["Rescheduled", "已改期"], completed: ["Completed", "已结束"],
};
const calendarStates: Record<string, Copy> = {
  pending: ["Sync pending", "等待同步"], synced: ["Synced", "已同步"], retrying: ["Retrying", "正在重试"], failed: ["Sync failed", "同步失败"],
};

function SlotRows({ slot }: { slot: FacilitySlot }) {
  const { locale, t } = useLocale();
  const start = new Date(slot.startAt);
  const end = new Date(slot.endAt);
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: slot.timezone });
  const time = new Intl.DateTimeFormat(locale, { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: slot.timezone });
  return <>
    <h3 className={styles.room}>{names[slot.facilityId] ? t(...names[slot.facilityId]) : slot.facilityId}</h3>
    <p className={styles.roomId}>{date.format(start)} · {t("New York local time", "纽约当地时间")}</p>
    <dl className={styles.rows}>
      <div><dt>{t("Time slot", "预约时段")}</dt><dd className={styles.threshold}>{time.format(start)} – {time.format(end)}</dd></div>
      <div><dt>{t("Facility resources", "场地")}</dt><dd>{slot.resourceIds.join(t(", ", "、"))}</dd></div>
    </dl>
  </>;
}

function BookingReceipt({ bookingId, userId }: { bookingId: string; userId: string }) {
  const { t } = useLocale();
  const [detail, setDetail] = useState<BookingDetail>();
  const [error, setError] = useState<Notice>();
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(undefined);
    setDetail(undefined);
    getBooking(bookingId, userId, controller.signal).then(next => {
      if (!controller.signal.aborted) setDetail(next);
    }).catch(err => {
      if (!controller.signal.aborted) setError(toNotice(err));
    });
    return () => controller.abort();
  }, [bookingId, userId, refresh]);
  return <section aria-label={t("Booking details", "预约详情")} aria-live="polite">
    {detail && <><SlotRows slot={detail.slot} /><dl className={styles.rows}>
      <div><dt>{t("Booking status", "预约状态")}</dt><dd>{t(...bookingStates[detail.status])}</dd></div>
      {calendarStates[detail.calendarSyncStatus] && <div><dt>{t("External venue calendar", "场地外部日历")}</dt><dd>{t(...calendarStates[detail.calendarSyncStatus])}</dd></div>}
    </dl></>}
    <a className={styles.link} href="/status?view=facilities#my-bookings">{t("View my bookings", "查看我的预约时间表")} →</a>
    <p className={styles.meta}>{t("Booking number", "预约编号")} {bookingId}</p>
    {error && <p role="alert" className={styles.error}>{formatNotice(error)}</p>}
    {!detail && !error && <p className={styles.note}>{t("Reading booking details…", "正在读取预约详情…")}</p>}
    {(detail || error) && <button type="button" className={styles.confirm} onClick={() => setRefresh(n => n + 1)}>{t("Refresh booking details", "刷新预约详情")}</button>}
  </section>;
}

export function FacilityCard({ request, userId, embedded, onUpdate }: {
  request: ZRentRequest; userId: string; embedded: boolean; onUpdate: (request: ZRentRequest) => void;
}) {
  const { t } = useLocale();
  const { requestId, action, data, businessStatus, proofStatus, nextAction, version } = request;
  const isCancel = action === "facility_cancel";
  const isMove = action === "facility_reschedule";
  const slot = isCancel ? data.oldBooking?.slot : data.slot;
  const confirm = businessStatus === "awaiting_confirmation" && nextAction === "open_confirm_card";
  const wallet = !isCancel && businessStatus === "awaiting_proof" &&
    (nextAction === "open_wallet" || (nextAction === "wait_service" && proofStatus === "service_error"));
  const processing = businessStatus === "processing";
  const receipt = ["confirmed", "completed"].includes(businessStatus) && data.bookingId;
  const pending = confirm || wallet || processing;
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | Copy>();
  const locked = useRef(false);
  const present = useRef(false);
  const notify = useRef(onUpdate);
  notify.current = onUpdate;
  useEffect(() => {
    present.current = true;
    return () => { present.current = false; };
  }, []);
  useEffect(() => {
    if (!pending) return;
    let closed = false;
    let reading = false;
    const refresh = async () => {
      if (locked.current || reading || document.hidden) return;
      reading = true;
      try {
        const next = await getRequest(requestId, userId);
        if (!closed && next.version > version) notify.current(next);
      } catch { /* Keep the last server state and read it again on the next tick. */ }
      finally { reading = false; }
    };
    const timer = window.setInterval(refresh, 5000);
    window.addEventListener("focus", refresh);
    return () => { closed = true; window.clearInterval(timer); window.removeEventListener("focus", refresh); };
  }, [requestId, userId, version, pending]);

  async function authorize() {
    if (locked.current || !slot || !(confirm || wallet)) return;
    locked.current = true;
    setBusy(true);
    setNotice(undefined);
    try {
      if (confirm) {
        const next = await postConsent(requestId, version, "facility-consent-" + requestId + "-" + version, { userId });
        if (!present.current) return;
        onUpdate(next);
        if (isCancel || next.nextAction !== "open_wallet") return;
      }
      const proof = await getProofRequest(requestId, userId);
      if (!present.current) return;
      if (proof.requestId !== requestId || proof.credentialType !== "Residence" || proof.statement.type !== "AttributeInSet") {
        setNotice(["The verification service returned an unexpected proof request. Reload this card.", "核验服务返回了异常的凭证请求，请重新打开确认卡。"]);
        return;
      }
      const result = await requestWalletProof(proof);
      if (!present.current) return;
      if (result.kind === "unavailable" || result.kind === "error") {
        setNotice(result.kind === "unavailable"
          ? ["Install and unlock Concordium Browser Wallet, then reopen it.", "请安装并解锁 Concordium 浏览器钱包，再打开钱包。"]
          : ["Check the wallet’s testnet connection and Residence credential, then try again.", "请检查钱包的测试网连接和居住凭证，再重试。"]);
        return;
      }
      const next = result.kind === "cancelled"
        ? await postWalletOutcome(requestId, "user_cancelled", userId)
        : await postPresentation(requestId, result.presentation, userId);
      if (present.current) onUpdate(next);
    } catch (err) {
      if (!present.current) return;
      setNotice(toNotice(err));
      try {
        const next = await getRequest(requestId, userId);
        if (present.current) onUpdate(next);
      } catch { /* Reopening this card reads the same request. */ }
    } finally {
      locked.current = false;
      if (present.current) setBusy(false);
    }
  }
  const label = isCancel ? t("Cancel facility booking", "取消设施预约") : isMove ? t("Reschedule facility booking", "设施预约改期") : t("Facility booking", "设施预约");
  return <section aria-label={label} className={(embedded ? styles.embedded : styles.card) + " " + styles.confirmation}>
    <header className={styles.header}><h2 className={styles.tag}>{label}</h2>
      <span className={styles.status} role="status">{t(...(requestStates[businessStatus] ?? ["Awaiting update", "等待更新"]))}</span></header>
    {receipt ? <BookingReceipt key={receipt} bookingId={receipt} userId={userId} /> : <>
      {isMove && data.oldBooking && <><p className={styles.note}>{t("Original booking", "原预约")}</p><SlotRows slot={data.oldBooking.slot} />
        <p className={styles.note}>{t("Requested time", "拟改时段")}</p></>}
      {slot && <SlotRows slot={slot} />}
      {data.oldBooking && <p className={styles.meta}>{t("Original booking number", "原预约编号")} {data.oldBooking.bookingId}</p>}
    </>}
    {(confirm || wallet) && <>
      <p className={styles.note}>{isCancel ? t("Confirm to release this booking.", "确认后将释放这笔预约的场地。")
        : proofStatus === "user_cancelled" ? t("You cancelled the wallet request. You can reopen it while the request is valid.", "你已取消本次钱包操作，可在申请有效期内重新打开钱包。")
        : proofStatus === "service_error" ? t("Verification is temporarily unavailable. Retry while the request is valid.", "核验服务暂不可用，可在申请有效期内重试。")
        : t("Use your Residence credential in the wallet to prove community membership. The service will check availability before reserving the slot.", "请在钱包中使用居住凭证证明你是本社区住户。系统将再次核对空位后为你预约。")}</p>
      {data.expiresAt && <p className={styles.note}><Deadline iso={data.expiresAt} /></p>}
      <button type="button" className={styles.confirm} disabled={busy || !slot} onClick={authorize}>
        {busy ? t("Processing…", "正在办理…") : isCancel ? t("Confirm cancellation", "确认取消预约") : confirm ? t("Confirm time and open wallet", "确认时段并打开钱包") : t("Reopen wallet", "重新打开钱包")}
      </button>
    </>}
    {processing && <p className={styles.note}>{t("Checking verification. This card updates automatically.", "正在查询核验结果，此卡会自动更新。")}</p>}
    <a className={pending || receipt ? styles.link : styles.confirm} href="/status?view=facilities">{t("View facility timetable", "查看设施时间表")} →</a>
    {notice && !receipt && <div role="alert" className={styles.error}>{Array.isArray(notice) ? t(...notice) : <>{formatNotice(notice)}<NoticeDetail code={notice.code} /></>}</div>}
    <p className={styles.meta}>{t("Request", "申请编号")} {requestId}</p>
  </section>;
}
