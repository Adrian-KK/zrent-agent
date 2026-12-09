"""Private HTTP client for the pinned OpenCode 2.4.1 session API."""
from dataclasses import dataclass
import json
import asyncio
from urllib.parse import quote

import httpx


class OpenCodeError(Exception):
    """An unavailable runtime or a response outside the pinned protocol."""
    def __init__(self, message: str, code: str = "runtime_unavailable"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Reply:
    text: str
    request_ids: tuple[str, ...]
    failed: bool


class OpenCodeClient:
    def __init__(
        self,
        base_url: str,
        password: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        enable_facilities: bool = False,
    ) -> None:
        self._base_url = base_url
        self._auth = ("opencode", password) if password else None
        self._transport = transport
        self.enable_facilities = enable_facilities

    async def _request(self, method: str, path: str, *, timeout: float = 5, **kwargs) -> httpx.Response:
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                auth=self._auth,
                transport=self._transport,
                trust_env=False,
                timeout=timeout,
            ) as client:
                try:
                    response = await client.request(method, path, **kwargs)
                except (httpx.ConnectError, httpx.ReadError):
                    if method != "GET":
                        raise
                    await asyncio.sleep(0.15)
                    response = await client.request(method, path, **kwargs)
                response.raise_for_status()
                return response
        except httpx.TimeoutException as exc:
            raise TimeoutError("OpenCode request timed out") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            code = {401: "runtime_auth_failed", 403: "runtime_auth_failed", 429: "runtime_rate_limited",
                    408: "runtime_timeout", 504: "runtime_timeout"}.get(status, "runtime_unavailable")
            raise OpenCodeError(f"OpenCode HTTP {status}", code) from exc
        except httpx.HTTPError as exc:
            raise OpenCodeError("OpenCode 请求未完成。") from exc

    @staticmethod
    def _data(response: httpx.Response):
        try:
            return response.json()["data"]
        except (ValueError, KeyError, TypeError) as exc:
            raise OpenCodeError("OpenCode 响应格式异常。") from exc

    async def create_session(self, session_id: str) -> None:
        response = await self._request(
            "POST", "/api/session", json={"id": session_id, "agent": "zrent", "title": "ZRent"}
        )
        session = self._data(response)
        if not isinstance(session, dict) or session.get("id") != session_id:
            raise OpenCodeError("OpenCode 返回了意外的会话编号。")

    async def send_message(self, session_id: str, message_id: str, text: str) -> None:
        response = await self._request(
            "POST", f"/api/session/{quote(session_id, safe='')}/prompt",
            json={"id": message_id, "text": text}, timeout=12,
        )
        item = self._data(response)
        if not isinstance(item, dict) or item.get("id") != message_id:
            raise OpenCodeError("OpenCode 未确认收到本轮消息。")

    async def remember_income_draft(self, session_id: str, message_id: str, room_id: str, request_id: str) -> None:
        await self._request(
            "POST", f"/api/session/{quote(session_id, safe='')}/synthetic", timeout=1,
            json={
                "id": message_id,
                "text": f"本轮已按用户要求为房源 {room_id} 创建收入预检申请 {request_id}。"
                        "回答后续进度时通过 get_request_status 获取当前状态。",
                "resume": False,
            },
        )

    async def wait_for_reply(self, session_id: str, message_id: str, timeout: int) -> Reply:
        segment = quote(session_id, safe="")
        await self._request("POST", f"/api/experimental/session/{segment}/wait", timeout=timeout)
        response = await self._request(
            "GET", f"/api/session/{segment}/message", params={"limit": 64, "order": "desc"},
        )
        messages = self._data(response)
        if not isinstance(messages, list):
            raise OpenCodeError("OpenCode 消息列表格式异常。")

        assistant = []
        for message in messages:
            if not isinstance(message, dict):
                raise OpenCodeError("OpenCode 消息格式异常。")
            if message.get("type") == "user":
                if message.get("id") != message_id:
                    raise OpenCodeError("OpenCode 最新消息与当前轮次不匹配。")
                break
            if message.get("type") == "assistant" and message.get("agent") == "zrent":
                assistant.append(message)
        else:
            raise OpenCodeError("OpenCode 未返回本轮用户消息。")

        text = []
        request_ids: dict[str, None] = {}
        for message in reversed(assistant):
            parts = message.get("content")
            if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
                raise OpenCodeError("OpenCode 回复内容格式异常。")
            for part in parts:
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    text.append(part["text"])
                elif part.get("type") == "tool":
                    request_id = self._request_id(part)
                    if request_id:
                        request_ids[request_id] = None
        return Reply(
            text="\n".join(text).strip()[:8000],
            request_ids=tuple(request_ids),
            failed=not assistant or bool(assistant[0].get("error")),
        )

    def _request_id(self, part: dict) -> str | None:
        tool = part.get("name")
        if tool not in {"create_income_check_draft", "get_request_status"} and not (
            self.enable_facilities and tool == "create_facility_booking_request"
        ):
            return None
        state = part.get("state") or {}
        if not isinstance(state, dict) or state.get("status") != "completed":
            return None
        content = state.get("content")
        if not isinstance(content, list):
            return None
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            try:
                payload = json.loads(item.get("text", ""))
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                continue
            identifier = payload.get("requestId")
            if isinstance(identifier, str) and identifier.startswith("req_") and len(identifier) <= 128:
                return identifier
        return None

    async def interrupt(self, session_id: str) -> None:
        await self._request("POST", f"/api/session/{quote(session_id, safe='')}/interrupt")
