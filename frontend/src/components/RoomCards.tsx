import { flowLabel, roomDisplayName } from "../flowLabels";
import { useLocale } from "../i18n";
// Room cards under an Agent reply: each room mentioned in the reply gets a card with a one-click
// income pre-check that uses the room's full catalog roomId (existing GET /api/rooms/{id} + POST /api/requests).
import { useEffect, useState } from "react";
import { apiCall, createDraft, S2_USER_ID } from "../api/requests";
import { formatNotice, NoticeDetail, toNotice, type Notice } from "./Feedback";
import styles from "./Workspace.module.css";

interface Room {
  roomId: string;
  name: string;
  layoutLabel?: string;
  areaSqM?: number;
  monthlyRent: number;
  minimumMonthlyIncome?: number;
}

// Catalog ids look like B02 or C02-6A; candidates are confirmed against the catalog before showing.
const ROOM_ID = /\b([A-E]\d{2}(?:-\d{1,2}[A-Z])?)\b/g;
const MAX_ROOMS = 6;
const cache = new Map<string, Promise<Room | null>>();

function getRoom(roomId: string): Promise<Room | null> {
  let pending = cache.get(roomId);
  if (!pending) {
    pending = apiCall<{ room: Room }>(`/api/rooms/${encodeURIComponent(roomId)}`, {}, S2_USER_ID)
      .then((res) => res.room)
      .catch(() => {
        cache.delete(roomId);
        return null;
      });
    cache.set(roomId, pending);
  }
  return pending;
}

export function roomIdsIn(text: string): string[] {
  return [...new Set([...text.matchAll(ROOM_ID)].map((match) => match[1]))].slice(0, MAX_ROOMS);
}

export function openPrecheck(requestId: string) {
  window.history.pushState(null, "", "/verify/" + encodeURIComponent(requestId) + "?flow=agent");
  window.dispatchEvent(new PopStateEvent("popstate"));
}

export function RoomCards({ text, disabled = false }: { text: string; disabled?: boolean }) {
  const { t } = useLocale();
  const ids = roomIdsIn(text).join(",");
  const [rooms, setRooms] = useState<Room[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<{ roomId: string; notice: Notice } | null>(null);

  useEffect(() => {
    setRooms([]);
    if (!ids) return;
    let cancelled = false;
    void Promise.all(ids.split(",").map(getRoom)).then((found) => {
      if (!cancelled) setRooms(found.filter((room): room is Room => !!room));
    });
    return () => { cancelled = true; };
  }, [ids]);

  async function start(roomId: string) {
    setBusy(roomId);
    setError(null);
    try {
      const created = await createDraft(roomId, S2_USER_ID);
      openPrecheck(created.requestId);
    } catch (err) {
      setError({ roomId, notice: toNotice(err, "暂时无法发起预检，请稍后重试。") });
    } finally {
      setBusy(null);
    }
  }

  if (!rooms.length) return null;
  return (
    <ul className={styles.roomCards} aria-label={flowLabel("提到的房源")}>
      {rooms.map((room) => (
        <li key={room.roomId} className={styles.roomCard}>
          <span className={styles.roomCardTitle}>{room.roomId} · {roomDisplayName(room.name.split("·")[0].trim())}</span>
          <span className={styles.roomCardMeta}>
            {room.layoutLabel ? roomDisplayName(room.layoutLabel) : flowLabel("房源")}{room.areaSqM ? ` · ${room.areaSqM} m²` : ""}
          </span>
          <span className={styles.roomCardMeta}>
            {flowLabel("月租 $")}{room.monthlyRent.toLocaleString("en-US")}
            {room.minimumMonthlyIncome ? t(` · Minimum income $${room.minimumMonthlyIncome.toLocaleString("en-US")}/month`, ` · 收入门槛 $${room.minimumMonthlyIncome.toLocaleString("en-US")}/月`) : ""}
          </span>
          <button type="button" className={styles.secondary} disabled={disabled || busy !== null}
            onClick={() => void start(room.roomId)}>
            {busy === room.roomId ? flowLabel("正在发起…") : flowLabel("发起收入预检")}
          </button>
          {error?.roomId === room.roomId && (
            <div className={styles.feedback} role="alert">{formatNotice(error.notice)}<NoticeDetail code={error.notice.code} /></div>
          )}
        </li>
      ))}
    </ul>
  );
}
