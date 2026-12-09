import { useEffect, useState } from "react";
import { apiCall, S2_USER_ID, type ZRentRequest } from "../api/requests";
import { facilityNames, type BookingDetail } from "../api/facilities";
import { useLocale } from "../i18n";
import styles from "./FacilityTimetable.module.css";

type Entry = BookingDetail & {requestId: string; canCancel: boolean};
type Page = {items: Entry[]; nextOffset: number | null};
const pageSize = 20;
const states = {confirmed:["Booked","已预约"], cancelled:["Cancelled","已取消"],
  completed:["Completed","已结束"], superseded:["Rescheduled","已改期"]} as const;

function exportEvent(item: Entry, label: string) {
  const utc = (value: string) => new Date(value).toISOString().replace(/[-:]/g, "").replace(/\.\d{3}/, "");
  const content = ["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//ZRent//Resident schedule//EN","BEGIN:VEVENT",
    "UID:"+item.bookingId+"@zrent", "DTSTAMP:"+utc(new Date().toISOString()), "DTSTART:"+utc(item.slot.startAt),
    "DTEND:"+utc(item.slot.endAt), "SUMMARY:ZRent - "+label,"SEQUENCE:"+item.bookingVersion,
    "END:VEVENT","END:VCALENDAR",""].join("\r\n");
  const url = URL.createObjectURL(new Blob([content], {type:"text/calendar;charset=utf-8"}));
  const a = document.createElement("a"); a.href=url; a.download="ZRent-"+item.bookingId+".ics"; a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function MyBookings({onArchived}: {onArchived: () => void}) {
  const {t,locale}=useLocale();
  const [offset,setOffset]=useState(0);
  const [revision,refresh]=useState(0);
  const [page,setPage]=useState<Page>();
  const [error,setError]=useState("");
  const [busy,setBusy]=useState(false);
  useEffect(()=>{
    const controller=new AbortController();
    let latest=0;
    async function read() {
      const seq=++latest;
      try {
        const result=await apiCall<Page>(`/api/bookings?offset=${offset}&limit=${pageSize}`,{signal:controller.signal,cache:"no-store"},S2_USER_ID);
        if (controller.signal.aborted || seq!==latest) return;
        if (offset && !result.items.length) setOffset(0);
        setPage(result);setError("");
      } catch {if (!controller.signal.aborted && seq===latest) setError("load");}
    }
    void read();
    const foreground=()=>{if (!document.hidden) void read();};
    const timer=window.setInterval(foreground,20000);
    window.addEventListener("focus",foreground);
    return ()=>{controller.abort();window.clearInterval(timer);window.removeEventListener("focus",foreground);};
  },[offset,revision]);

  async function remove(item?: Entry) {
    const question=item ? t("Remove this entry from your booking history?", "从你的预约历史中移除这条记录？")
      : t("Clear all ended, rescheduled and cancelled bookings from your history? Active bookings stay on your schedule.", "清空所有已结束、已改期和已取消的预约历史？有效预约会继续显示。");
    if (busy || !window.confirm(question)) return;
    setBusy(true);
    try {
      await apiCall("/api/booking-history"+(item?"/"+encodeURIComponent(item.bookingId):""),{method:"DELETE"},S2_USER_ID);
      onArchived(); refresh(n=>n+1);
    } catch {setError("change");} finally {setBusy(false);}
  }
  async function cancel(item: Entry) {
    if (busy) return;
    setBusy(true);
    try {
      const draft=await apiCall<ZRentRequest>("/api/requests",{method:"POST",headers:{"Content-Type":"application/json",
        "Idempotency-Key":`schedule-cancel-${item.bookingId}-${item.bookingVersion}`},
        body:JSON.stringify({action:"facility_cancel",target:{bookingId:item.bookingId,expectedVersion:item.bookingVersion}})},S2_USER_ID);
      window.location.assign("/status?view=facilities&requestId="+encodeURIComponent(draft.requestId));
    } catch {setError("change");} finally {setBusy(false);}
  }
  const when=new Intl.DateTimeFormat(locale,{timeZone:"America/New_York",dateStyle:"medium",timeStyle:"short"});
  const time=new Intl.DateTimeFormat(locale,{timeZone:"America/New_York",hour:"2-digit",minute:"2-digit",hourCycle:"h23"});
  return <section id="my-bookings" className={styles.schedule} aria-labelledby="my-bookings-title">
    <div className={styles.heading}><h3 id="my-bookings-title">{t("My bookings","我的预约")}</h3>
      <button type="button" onClick={()=>refresh(n=>n+1)}>{t("Refresh bookings","刷新预约")}</button></div>
    <p className={styles.hours}>{t("Confirmed bookings appear here automatically. Times are in New York time.", "预约确认后自动显示在此时间表中。以下为纽约当地时间。")}</p>
    {error && <p role="alert">{error==="load"?t("Could not load bookings. Refresh to retry.","暂时无法读取预约，请刷新重试。"):t("The change could not be completed. Refresh the booking status.","操作未完成，请刷新查看最新预约状态。")}</p>}
    {!page && !error && <p role="status">{t("Loading bookings…","正在读取预约…")}</p>}
    {page?.items.length===0 && <p>{t("No bookings on your schedule yet.","你的时间表中暂无预约。")}</p>}
    <ul className={styles.agenda}>{page?.items.map(item=>{
      const f=facilityNames[item.slot.facilityId]; const label=f?t(...f):item.slot.facilityId;
      return <li key={item.bookingId}><div><strong>{label}</strong> · {t(states[item.status][0], states[item.status][1])}
        <p>{when.format(new Date(item.slot.startAt))} – {time.format(new Date(item.slot.endAt))}</p></div>
        <div className={styles.actions}><a href={"/status?view=facilities&requestId="+encodeURIComponent(item.requestId)}>{t("Details","查看详情")}</a>
          {item.status==="confirmed" && <button type="button" onClick={()=>exportEvent(item,label)}>{t("Add to personal calendar (.ics)","添加到个人日历 (.ics)")}</button>}
          {item.canCancel && <button type="button" disabled={busy} onClick={()=>void cancel(item)}>{t("Cancel booking…","取消预约…")}</button>}
          {item.status!=="confirmed" && <button type="button" disabled={busy} onClick={()=>void remove(item)}>{t("Remove from history","从历史中移除")}</button>}
        </div></li>;
    })}</ul>
    <div className={styles.actions}>
      {!!offset && <button onClick={()=>setOffset(Math.max(0,offset-pageSize))}>{t("Previous","上一页")}</button>}
      {page?.nextOffset!=null && <button onClick={()=>setOffset(page.nextOffset!)}>{t("Next","下一页")}</button>}
      {!!page?.items.length && <button type="button" disabled={busy} onClick={()=>void remove()}>{t("Clear finished booking history","清空已结束的预约历史")}</button>}
    </div>
  </section>;
}
