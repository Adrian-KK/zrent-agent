"""Opt-in, single-step calendar worker. Run with python -m app.facility_sync_worker."""
import argparse
import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.business.facility_calendar import calendar_mapping_or_empty
from app.business.facility_calendar_write import GoogleCalendarWriteTransport, OAUTH_TOKEN_URL, WRITE_SCOPE
from app.business.facility_projection import CalendarTransportError, FacilityProjectionWorker
from app.config import Settings
from app.db.database import Database


def _write_credentials(path: Path | None):
    if path is None:
        return None
    try:
        from google.oauth2.service_account import Credentials

        info = json.loads(path.read_text(encoding="utf-8"))
        if info.get("type") != "service_account" or info.get("token_uri") != OAUTH_TOKEN_URL:
            return None
        return Credentials.from_service_account_info(info, scopes=[WRITE_SCOPE])
    except Exception:
        return None  # Credential parser errors can contain file paths or private configuration.


def _valid_api_base(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(url.hostname and url.scheme == "https" and url.username is None
                    and url.password is None and not url.query and not url.fragment)
    except ValueError:
        return False


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def main(argv: list[str] | None = None, *, clock: Callable[[], datetime] = _utc_now) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retry", nargs=2, metavar=("RESOURCE", "SLOT_START_UTC"),
                        help="Reopen an eligible failed key; unresolved writes can only be read again.")
    args = parser.parse_args(argv)
    settings = Settings()
    if not settings.zrent_facility_sync_worker:
        print("Facility calendar worker is disabled.")
        return 0

    credentials = (_write_credentials(settings.zrent_calendar_write_credentials)
                   if settings.zrent_calendar_write_transport == "google" else None)
    calendars = calendar_mapping_or_empty(settings.zrent_facility_calendar_map)
    api_base = settings.zrent_calendar_api_base
    if not _valid_api_base(api_base):
        print("Invalid facility calendar API configuration.")
        return 1
    with httpx.Client(base_url=api_base.rstrip("/") + "/", timeout=10, follow_redirects=False,
                      trust_env=False) as client:
        def headers_for(method: str, url: str) -> dict[str, str]:
            from google.auth.transport.requests import Request

            headers: dict[str, str] = {}
            credentials.before_request(Request(), method, url, headers)
            return headers

        def transport_for(resource_id: str) -> GoogleCalendarWriteTransport:
            if credentials is None:
                # Mock transports are supplied by callers in isolation. A local default cannot report a live write.
                raise CalendarTransportError("write_identity_missing")
            if resource_id not in calendars:
                raise CalendarTransportError("calendar_mapping_missing")
            return GoogleCalendarWriteTransport(client, calendars[resource_id], headers_for, clock)

        worker = FacilityProjectionWorker(Database(settings.zrent_db_path), transport_for, clock)
        if args.retry:
            reopened = worker.retry_failed(*args.retry)
            print("Facility calendar retry registered." if reopened else "No eligible facility calendar failure.")
            return 0 if reopened else 1
        print("Facility calendar step ran." if worker.run_once() else "No eligible facility calendar work.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
