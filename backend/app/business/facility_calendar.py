"""Pinned, read-only A2A 1.0 JSON-RPC client for facility availability."""
import asyncio
import ipaddress
import json
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict

from app.business.facility_time import TIMEZONE_NAME, utc_text


logger = logging.getLogger(__name__)
SKILL = "facility_availability"
FORK_VERSION = "0.5.23-zrent.d2"
A2A_TIMEOUT = 8.0
MAX_RESPONSE_BYTES = 256 * 1024
ATOMIC_CALENDAR_RESOURCES = frozenset({
    "soccer-field-1", "basketball-1-left", "basketball-1-right", "basketball-2-left", "basketball-2-right",
    "gym-pool-1", "pool-lane-access-1", "tennis-court-1", "tennis-court-2", "board-game-room-1",
})
GROUP_CALENDAR_ID = re.compile(r"[a-z0-9._+-]{1,254}@group\.calendar\.google\.com")
INTERNAL_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
)))
UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)


@dataclass(frozen=True)
class CalendarBinding:
    facility_id: str
    resource_id: str
    calendar_id: str | None
    timezone: str


Interval = tuple[datetime, datetime]
# None is unknown. An empty tuple is an authoritative response saying the calendar is busy.
Availability = dict[str, tuple[Interval, ...] | None]


class CalendarProtocolError(ValueError):
    pass


def configured_calendars(value: str) -> dict[str, str]:
    calendars: dict[str, str] = {}
    for entry in value.split(",") if value.strip() else ():
        resource_id, _, calendar_id = (part.strip() for part in entry.partition("="))
        if (
            resource_id not in ATOMIC_CALENDAR_RESOURCES or not GROUP_CALENDAR_ID.fullmatch(calendar_id)
            or resource_id in calendars or calendar_id in calendars.values()
        ):
            raise ValueError("Invalid facility calendar mapping")
        calendars[resource_id] = calendar_id
    return calendars


def calendar_mapping_or_empty(value: str) -> dict[str, str]:
    try:
        return configured_calendars(value)
    except ValueError:
        return {}  # Reject the whole deployment mapping to avoid querying an unintended calendar.


def _internal_endpoint(url: str) -> bool:
    try:
        endpoint = urlsplit(url)
        addr = ipaddress.ip_address(endpoint.hostname or "")
        return (
            endpoint.scheme in ("http", "https") and
            endpoint.path == "/a2a" and not endpoint.query and not endpoint.fragment
            and endpoint.username is None and endpoint.password is None
            and (endpoint.port is None or endpoint.port > 0)
            and (addr.is_loopback or any(addr in net for net in INTERNAL_NETWORKS))
        )
    except ValueError:
        return False


def _utc(value: object) -> datetime:
    if not isinstance(value, str) or not UTC_TIMESTAMP.fullmatch(value):
        raise CalendarProtocolError
    return datetime.fromisoformat(value)


class UpstreamResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    queryId: str
    checkedAt: str
    results: list[object]


def _coverage(raw: object, query_id: str, resources: Sequence[str], lower: datetime, upper: datetime) -> Availability:
    payload = UpstreamResponse.model_validate(raw)
    if payload.queryId != query_id:
        raise CalendarProtocolError
    _utc(payload.checkedAt)
    results: Availability = dict.fromkeys(resources)
    seen = set()
    for result in payload.results:
        if not isinstance(result, dict):
            continue
        resource = result.get("resourceId")
        if not isinstance(resource, str) or resource not in results:
            continue
        if resource in seen:
            results[resource] = None
            continue
        seen.add(resource)
        if result.get("status") != "ok" or not isinstance(result.get("intervals"), list):
            continue
        try:
            intervals = []
            for interval in result["intervals"]:
                if not isinstance(interval, dict):
                    raise CalendarProtocolError
                start, end = _utc(interval.get("startAt")), _utc(interval.get("endAt"))
                if not lower <= start < end <= upper or any(
                    point.minute or point.second or point.microsecond for point in (start, end)
                ):
                    raise CalendarProtocolError
                intervals.append((start, end))
            results[resource] = tuple(intervals)
        except ValueError:
            continue
    return results


def _data_part(message: object) -> object:
    if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
        raise CalendarProtocolError
    parts = message["parts"]
    if len(parts) != 1 or not isinstance(parts[0], dict) or set(parts[0]) != {"data"}:
        raise CalendarProtocolError
    return parts[0]["data"]


class CalendarAvailability:
    def __init__(
        self,
        endpoint: str,
        token: str | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = A2A_TIMEOUT,
        poll_interval: float = 0.2,
    ) -> None:
        self.endpoint = endpoint if _internal_endpoint(endpoint) else None
        self.token = token
        self.transport = transport
        self.timeout = min(timeout, A2A_TIMEOUT)
        self.poll_interval = poll_interval

    async def lookup(
        self, query_id: str, bindings: Sequence[CalendarBinding], lower: datetime, upper: datetime,
        duration: int,
    ) -> Availability:
        results: Availability = dict.fromkeys(binding.resource_id for binding in bindings)
        mapped = [binding.calendar_id for binding in bindings if binding.calendar_id]
        unique_calendars = {value for value in mapped if mapped.count(value) == 1}
        resources = sorted({
            binding.resource_id for binding in bindings
            if binding.calendar_id in unique_calendars and binding.timezone == TIMEZONE_NAME
        })
        unbound = sorted(results.keys() - set(resources))
        if unbound:
            logger.warning("Facility calendar binding unavailable: query_id=%s resources=%s", query_id, unbound)
        if not resources:
            return results
        if not self.endpoint or (not self.token and self.transport is None):
            reason = "invalid_endpoint" if not self.endpoint else "missing_auth"
            logger.warning("Facility calendar agent unavailable: query_id=%s reason=%s", query_id, reason)
            return results

        headers = {"A2A-Version": "1.0"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        stage = "agent_card"
        try:
            async with asyncio.timeout(self.timeout), httpx.AsyncClient(
                headers=headers, transport=self.transport, trust_env=False, follow_redirects=False,
                timeout=self.timeout,
            ) as client:
                await self._check_card(client)
                stage = "availability"
                raw = await self._get_availability(client, {
                    "queryId": query_id,
                    "resourceIds": resources,
                    "timeMin": utc_text(lower),
                    "timeMax": utc_text(upper),
                    "durationMinutes": duration,
                    "timezone": TIMEZONE_NAME,
                })
                results.update(_coverage(raw, query_id, resources, lower, upper))
        except (TimeoutError, httpx.HTTPError, ValueError) as exc:
            status_code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            logger.warning(
                "Facility calendar request failed: query_id=%s stage=%s error_type=%s http_status=%s",
                query_id, stage, type(exc).__name__, status_code,
            )
        else:
            unknown = [resource for resource in resources if results[resource] is None]
            if unknown:
                logger.warning("Facility calendar coverage unavailable: query_id=%s resources=%s", query_id, unknown)
        return results

    async def _json(self, client: httpx.AsyncClient, method: str, url: str, **kwargs) -> dict:
        async with client.stream(method, url, **kwargs) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise CalendarProtocolError
        result = json.loads(data)
        if not isinstance(result, dict):
            raise CalendarProtocolError
        return result

    async def _check_card(self, client: httpx.AsyncClient) -> None:
        card = await self._json(client, "GET", self.endpoint.removesuffix("/a2a") + "/.well-known/agent-card.json")
        skills = card.get("skills")
        if (
            card.get("name") != "zrent-calendar-agent" or card.get("version") != FORK_VERSION
            or card.get("supportedInterfaces") != [
                {"protocolBinding": "JSONRPC", "protocolVersion": "1.0", "url": self.endpoint},
            ]
            or card.get("securitySchemes") != {"bearer": {"httpAuthSecurityScheme": {"scheme": "bearer"}}}
            or card.get("securityRequirements") != [{"schemes": {"bearer": {"scopes": []}}}]
            or card.get("defaultInputModes") != ["application/json"]
            or card.get("defaultOutputModes") != ["application/json"]
            or card.get("capabilities") != {"streaming": False, "pushNotifications": False}
            or not isinstance(skills, list) or len(skills) != 1
            or not isinstance(skills[0], dict) or skills[0].get("id") != SKILL
        ):
            raise CalendarProtocolError

    async def _rpc(self, client: httpx.AsyncClient, method: str, params: dict) -> dict:
        rpc_id = uuid.uuid4().hex
        reply = await self._json(client, "POST", self.endpoint, json={
            "jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params,
        })
        if (
            reply.get("jsonrpc") != "2.0" or reply.get("id") != rpc_id
            or "error" in reply or not isinstance(reply.get("result"), dict)
        ):
            raise CalendarProtocolError
        return reply["result"]

    async def _get_availability(self, client: httpx.AsyncClient, query: dict) -> object:
        reply = await self._rpc(client, "SendMessage", {
            "message": {
                "messageId": uuid.uuid4().hex,
                "role": "ROLE_USER",
                "parts": [{"data": query}],
            },
        })
        if set(reply) == {"message"}:
            message = reply["message"]
            if not isinstance(message, dict) or message.get("role") != "ROLE_AGENT":
                raise CalendarProtocolError
            return _data_part(message)
        task = reply.get("task")
        if set(reply) != {"task"} or not isinstance(task, dict):
            raise CalendarProtocolError
        task_id, context_id = task.get("id"), task.get("contextId")
        if not all(isinstance(value, str) and 0 < len(value) <= 128 for value in (task_id, context_id)):
            raise CalendarProtocolError
        while True:
            status = task.get("status")
            if not isinstance(status, dict) or task.get("id") != task_id or task.get("contextId") != context_id:
                raise CalendarProtocolError
            state = status.get("state")
            if state == "TASK_STATE_COMPLETED":
                artifacts = task.get("artifacts")
                if not isinstance(artifacts, list) or len(artifacts) != 1:
                    raise CalendarProtocolError
                return _data_part(artifacts[0])
            if state not in ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"):
                raise CalendarProtocolError
            await asyncio.sleep(self.poll_interval)
            task = await self._rpc(client, "GetTask", {"id": task_id})
