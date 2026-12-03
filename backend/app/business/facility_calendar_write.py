"""Google Calendar v3 transport for the independent facility write identity."""
import math
import re
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from app.business.facility_projection import (
    CalendarNotModified, CalendarTransportError, CalendarWriteUncertain, event_digest,
)


EVENT_ID = re.compile(r"evt[0-9a-f]{64}")
WRITE_SCOPE = "https://www.googleapis.com/auth/calendar.events"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleCalendarWriteTransport:
    def __init__(
        self, client: httpx.Client, calendar_id: str, headers_for: Callable[[str, str], dict[str, str]],
        clock: Callable[[], datetime],
    ):
        self.client = client
        self.destination = calendar_id
        self._events_url = f"calendars/{quote(calendar_id, safe='')}/events"
        self._headers_for = headers_for
        self._clock = clock

    def _event_url(self, event_id: str) -> str:
        if not EVENT_ID.fullmatch(event_id):
            raise CalendarTransportError("calendar_write_unavailable", retryable=False)
        return f"{self._events_url}/{event_id}"

    def _request(self, method: str, url: str, *, mutation: bool = False, headers=None, **options) -> httpx.Response:
        try:
            authorization = self._headers_for(method, str(self.client.base_url.join(url)))
        except Exception:
            raise CalendarTransportError("calendar_write_unavailable") from None
        try:
            return self.client.request(method, url, headers={**authorization, **(headers or {})}, **options)
        except httpx.HTTPError:
            if mutation:
                raise CalendarWriteUncertain() from None
            raise CalendarTransportError("calendar_read_unavailable") from None

    def _retry_after(self, response: httpx.Response) -> int:
        value = response.headers.get("Retry-After", "").strip()
        if re.fullmatch(r"[0-9]{1,9}", value):
            return int(value)
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0, math.ceil((date - self._clock()).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return 0

    @staticmethod
    def _read_body(response: httpx.Response) -> tuple[str, dict]:
        try:
            body = response.json()
        except ValueError:
            raise CalendarTransportError("calendar_read_unavailable") from None
        if not isinstance(body, dict) or not isinstance(body.get("etag"), str) or not body["etag"]:
            raise CalendarTransportError("calendar_read_unavailable")
        return body["etag"], body

    def read_event(self, event_id: str, if_none_match: str | None = None) -> tuple[str | None, dict | None]:
        response = self._request("GET", self._event_url(event_id),
                                 headers={"If-None-Match": if_none_match} if if_none_match else {})
        if response.status_code == 304:
            raise CalendarNotModified()
        if response.status_code == 404:
            # Google also returns 404 for inaccessible calendars. Verify read access before treating the event as absent.
            access = self._request("GET", self._events_url, params={"maxResults": 1, "fields": "kind"})
            if access.status_code == 200:
                return None, None
            response = access
        if response.status_code != 200:
            raise CalendarTransportError(
                "calendar_read_unavailable", retry_after=self._retry_after(response),
                retryable=response.status_code not in (401, 403, 404) or self._rate_limited(response),
            )
        etag, body = self._read_body(response)
        if body.get("id") != event_id:
            raise CalendarTransportError("calendar_read_unavailable")
        return etag, body

    def upsert_event(self, event_id: str, body: dict, etag: str | None) -> str:
        url = self._event_url(event_id)
        if etag:
            response = self._request("PATCH", url, mutation=True, json=body, headers={"If-Match": etag},
                                     params={"sendUpdates": "none"})
        else:
            response = self._request("POST", self._events_url, mutation=True, json={"id": event_id, **body},
                                     params={"sendUpdates": "none"})
        code = response.status_code
        if code in (200, 201):
            try:
                new_etag, saved = self._read_body(response)
            except CalendarTransportError:
                raise CalendarWriteUncertain() from None
            if saved.get("id") != event_id or event_digest(saved) != event_digest(body):
                raise CalendarWriteUncertain()
            return new_etag
        retry_after = self._retry_after(response)
        if code in (409, 412) or (etag and code in (404, 410)):
            raise CalendarTransportError("calendar_write_conflict", retry_after=retry_after)
        if code == 429 or (code == 403 and self._rate_limited(response)):
            raise CalendarTransportError("calendar_write_unavailable", retry_after=retry_after)
        if 400 <= code < 500 and code != 408:
            stable = "calendar_write_forbidden" if code in (401, 403) else "calendar_write_unavailable"
            raise CalendarTransportError(stable, retryable=False)
        raise CalendarWriteUncertain(retry_after)

    @staticmethod
    def _rate_limited(response: httpx.Response) -> bool:
        try:
            reasons = response.json()["error"]["errors"]
            return any(item["reason"] in ("rateLimitExceeded", "userRateLimitExceeded") for item in reasons)
        except (ValueError, KeyError, TypeError):
            return False
