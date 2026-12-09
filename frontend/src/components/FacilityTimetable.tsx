import { useEffect, useRef, useState } from "react";
import { facilityNames, loadFacilities, prepareBooking, queryOffers, type CatalogFacility, type SlotOffer, type SlotResult } from "../api/facilities";
import { ApiError } from "../api/requests";
import { useLocale } from "../i18n";
import { facilityWindow, propertyZone } from "../facilityTime";
import styles from "./FacilityTimetable.module.css";

function Offers({id, day, duration, period}: {id: string; day: string; duration: number; period: string}) {
  const {locale, t} = useLocale();
  const [result, setResult] = useState<SlotResult>();
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState("");
  const [expired, setExpired] = useState(false);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const [from, until] = facilityWindow(day, period);
  const ended = Date.parse(until) <= Date.now();

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setResult(undefined); setError(""); setExpired(false);
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    async function load(retried = false) {
      try {
        const value = await queryOffers(id, duration, from, until, controller.signal);
        if (!controller.signal.aborted) setResult(value);
      } catch (e) {
        if (controller.signal.aborted) return;
        if (!retried && e instanceof ApiError && e.code === "availability_unknown") {
          retryTimer = setTimeout(() => void load(true), 1000);
        } else setError(e instanceof ApiError ? e.code : "offline");
      }
    }
    if (!ended) void load();
    return () => { controller.abort(); clearTimeout(retryTimer); };
  }, [id, duration, from, until, ended, refresh]);
  useEffect(() => {
    if (!result?.items.length) return;
    const expiry = Math.min(...result.items.map(slot => Date.parse(slot.expiresAt)));
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, expiry - Date.now()));
    return () => window.clearTimeout(timer);
  }, [result]);
  async function select(slot: SlotOffer) {
    if (inFlight.current || Date.parse(slot.expiresAt) <= Date.now()) { if (!inFlight.current) setExpired(true); return; }
    inFlight.current = true; setBusy(slot.slotOfferId); setError("");
    try {
      const draft = await prepareBooking(slot);
      if (mounted.current) window.location.assign("/status?view=facilities&requestId=" + encodeURIComponent(draft.requestId));
    } catch (e) {
      if (mounted.current) setError(e instanceof ApiError ? e.code : "offline");
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy("");
    }
  }
  const fmt = new Intl.DateTimeFormat(locale, {timeZone: propertyZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZoneName:"short"});
  const local = new Intl.DateTimeFormat(locale, {month:"short",day:"numeric",hour:"2-digit",minute:"2-digit",hourCycle:"h23"});
  const showLocal = local.resolvedOptions().timeZone !== propertyZone;
  const reason = error === "rate_limited" ? t("Too many searches. Wait a moment, then refresh.", "查询较频繁，请稍等后刷新。")
    : error === "unsupported_action" ? t("Facility bookings are currently disabled.", "设施预约当前未启用。")
    : error === "availability_unknown" || (!result && error) ? t("Availability could not be checked. Refresh to try again.", "暂时无法核实时段，请刷新重试。")
    : t("The request could not be opened. Refresh the timetable to check this slot again.", "暂未能打开预约申请，请刷新时间表重新核实时段。");
  return <>
    <div className={styles.heading}><h4>{t("Available times", "可约时段")}</h4>
      <button type="button" disabled={!!busy || (!result && !error) || ended} onClick={() => setRefresh(n => n + 1)}>{t("Refresh times", "刷新时段")}</button></div>
    {ended ? <p role="status">{t("This time range has ended. Choose a later date or time.", "这段时间已经结束，请选择其他日期或时段。")}</p>
      : !result && !error && <p role="status">{t("Checking availability…", "正在查询可约时段…")}</p>}
    {error && <p role="alert">{reason}</p>}
    {result?.queryStatus === "partial" && <p role="status">{t("Some resources could not be checked. Only confirmed available times are shown.", "部分场地暂时无法查询，仅显示已核实可用的时段。")}</p>}
    {result?.queryStatus === "complete" && !result.items.length && <p role="status">{t("No available times in this period.", "所选时间范围内暂无可约时段。")}</p>}
    {result?.truncated && <p>{t("More slots match. Select a shorter time range to see later times.", "还有更多时段，请缩小时间范围查看。")}</p>}
    {expired && <p role="status">{t("These times have expired. Refresh for current availability.", "时段报价已过期，请刷新查看最新情况。")}</p>}
    {!!result?.items.length && <ul className={styles.slots}>{result.items.map(slot => <li key={slot.slotOfferId}>
      <button type="button" disabled={expired || !!busy} onClick={() => void select(slot)}>
        <strong>{fmt.format(Date.parse(slot.startAt))} – {fmt.format(Date.parse(slot.endAt))}</strong>
        <span>{slot.resourceId} · {t(`${slot.remaining} available`, `余 ${slot.remaining} 位`)}</span>
        {showLocal && <span>{t("Your time", "你的当地时间")} · {local.format(Date.parse(slot.startAt))}</span>}
        {busy === slot.slotOfferId && <span>{t("Opening confirmation…", "正在打开确认卡…")}</span>}
      </button>
    </li>)}</ul>}
  </>;
}

export function FacilityTimetable() {
  const {t} = useLocale();
  const [date, setDate] = useState("");
  const [catalog, setCatalog] = useState<{date:string; items:CatalogFacility[]}>();
  const [selected, setSelected] = useState("gym");
  const [duration, setDuration] = useState(60);
  const [period, setPeriod] = useState("all");
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    void loadFacilities(date, controller.signal).then(data => {
      if (!controller.signal.aborted) setCatalog(data);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [date, retry]);
  const available = catalog?.items.filter(f => f.enabled && f.durationMinutes.length) ?? [];
  const facility = available.find(f => f.facilityId === selected) ?? available[0];
  const minutes = facility?.durationMinutes.includes(duration) ? duration : facility?.durationMinutes[0];
  const day = date || catalog?.date || "";
  return <section className={styles.schedule} aria-label={t("Facility timetable", "设施时间表")}>
    <div className={styles.heading}><h3>{t("Facility timetable", "设施时间表")}</h3>
      <span>{t("New York time", "纽约当地时间")}</span></div>
    <div className={styles.filters}>
      <label>{t("Facility", "设施")}<select aria-label={t("Facility", "设施")} value={facility?.facilityId ?? ""} onChange={e => setSelected(e.target.value)}>
        {available.map(f => <option key={f.facilityId} value={f.facilityId}>{facilityNames[f.facilityId] ? t(...facilityNames[f.facilityId]) : f.label}</option>)}</select></label>
      <label>{t("Booking date", "预约日期")}<input type="date" value={day} onChange={e => {if (e.target.value) setDate(e.target.value);}} /></label>
      <label>{t("Time range", "时间范围")}<select aria-label={t("Time range", "时间范围")} value={period} onChange={e => setPeriod(e.target.value)}>
        <option value="all">{t("All day", "全天")}</option><option value="early">00:00 – 08:00</option>
        <option value="day">08:00 – 16:00</option><option value="late">16:00 – 24:00</option></select></label>
      <label>{t("Duration", "时长")}<select aria-label={t("Duration", "时长")} value={minutes ?? ""} onChange={e => setDuration(Number(e.target.value))}>
        {facility?.durationMinutes.map(n => <option key={n} value={n}>{t(`${n} min`, `${n} 分钟`)}</option>)}</select></label>
    </div>
    {facility && catalog?.date === day && <p className={styles.hours}>
      {t("Opening hours", "开放时间")} · {facility.openingWindows.map(w => w.startLocal + "–" + w.endLocal).join(", ") || t("Closed", "未开放")}
    </p>}
    {error ? <p role="alert">{t("The facility directory could not be loaded.", "暂时无法加载设施目录。")} <button type="button" onClick={() => setRetry(n => n + 1)}>{t("Retry", "重试")}</button></p>
      : !catalog || catalog.date !== day ? <p role="status">{t("Loading the facility timetable…", "正在加载设施时间表…")}</p>
      : facility && minutes ? <Offers key={[day, facility.facilityId, minutes, period].join("/")} id={facility.facilityId} day={day} duration={minutes} period={period} />
      : <p>{t("No facilities are open for booking on this date.", "当天没有开放预约的设施。")}</p>}
  </section>;
}
