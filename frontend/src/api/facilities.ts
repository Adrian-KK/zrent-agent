import { apiCall, S2_USER_ID, type ZRentRequest } from "./requests";

export const facilityActions = ["facility_booking", "facility_cancel", "facility_reschedule"];
export const isFacilityAction = (action: string) => facilityActions.includes(action);

export interface FacilitySlot {
  facilityId: string;
  resourceId: string;
  resourceIds: string[];
  startAt: string;
  endAt: string;
  timezone: "America/New_York";
  quantity: 1;
  ruleVersion: number;
}

export interface BookingDetail {
  bookingId: string;
  bookingVersion: number;
  status: "confirmed" | "cancelled" | "superseded" | "completed";
  calendarSyncStatus: string;
  slot: FacilitySlot;
}

export function getBooking(bookingId: string, userId: string, signal?: AbortSignal) {
  return apiCall<BookingDetail>("/api/bookings/" + encodeURIComponent(bookingId), { signal, cache: "no-store" }, userId);
}

export const facilityNames: Record<string, [string, string]> = {
  soccer: ["Soccer field", "足球场"], basketball: ["Basketball court", "篮球场"], tennis: ["Tennis court", "网球场"],
  pool: ["Swimming pool", "游泳池"], gym: ["Gym", "健身房"], board_game_room: ["Board game room", "桌游室"],
};

export interface CatalogFacility {
  facilityId: string;
  label: string;
  enabled: boolean;
  durationMinutes: number[];
  openingWindows: {startLocal: string; endLocal: string}[];
}
export type SlotOffer = FacilitySlot & {slotOfferId: string; remaining: number; expiresAt: string};
export interface SlotResult {items: SlotOffer[]; queryStatus: "complete" | "partial"; truncated: boolean}

export function loadFacilities(date: string, signal: AbortSignal) {
  return apiCall<{date: string; items: CatalogFacility[]}>("/api/facilities" + (date ? "?date=" + encodeURIComponent(date) : ""),
    {signal, cache: "no-store"}, S2_USER_ID);
}

export function queryOffers(facilityId: string, durationMinutes: number, timeMin: string, timeMax: string, signal: AbortSignal) {
  return apiCall<SlotResult>("/api/facility-slot-queries", {method: "POST", signal, cache: "no-store",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify({facilityIds: [facilityId], durationMinutes, timeMin, timeMax})}, S2_USER_ID);
}

export function prepareBooking(offer: SlotOffer) {
  return apiCall<ZRentRequest>("/api/requests", {method: "POST", headers: {"Content-Type": "application/json",
    "Idempotency-Key": "timetable-" + offer.slotOfferId}, body: JSON.stringify({action: "facility_booking", target: {slotOfferId: offer.slotOfferId}})}, S2_USER_ID);
}
