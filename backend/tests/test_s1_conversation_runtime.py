"""Exercise the product Run entry point with the pinned OpenCode HTTP protocol."""
import asyncio
import json
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.main import create_app
from app.runtime.opencode import OpenCodeClient
from app.trust.badge import AgentBadgeGate


async def _submit(client: httpx.AsyncClient, path: str, message_id: str, text: str, *, stream=False):
    return await client.post(path, json={"clientMessageId": message_id, "text": text, "stream": stream})


@pytest.mark.parametrize("instruction", [
    "给 C02-6A 做收入预检",
    "起 C02-6A 预检",
    "帮我发起收入预检：C02-6A",
    "Please start an income precheck for C02-6A",
    "Start an income pre-check for C02-6A.",
    "给 c02-6a 发起收入预检吧",
])
def test_b02_lookup_then_explicit_c02_draft(tmp_path: Path, instruction: str) -> None:
    async def scenario() -> None:
        messages = []
        remembered = []

        async def native(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/session":
                return httpx.Response(200, json={"data": {"id": json.loads(request.content)["id"]}})
            if request.url.path.endswith("/synthetic"):
                remembered.append(json.loads(request.content))
                return httpx.Response(200, json={"data": {"id": remembered[-1]["id"]}})
            if request.url.path.endswith("/prompt"):
                prompt = json.loads(request.content)
                assert prompt["text"] == "Reply in Simplified Chinese.\n\n查一下 B02"
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as tool:
                    response = await tool.get("/api/rooms/B02")
                    room = response.json()["room"]
                    assert (room["roomId"], room["unitNumber"], room["monthlyRent"]) == ("B02", "6A", 6900)
                messages.extend([
                    {"type": "assistant", "agent": "zrent", "content": [
                        {"type": "text", "text": "房源 B02，月租 $6,900。"},
                    ]},
                    {"type": "user", "id": prompt["id"]},
                ])
                return httpx.Response(200, json={"data": {"id": prompt["id"]}})
            if request.url.path.endswith("/wait"):
                return httpx.Response(204)
            assert request.url.path.endswith("/message")
            return httpx.Response(200, json={"data": messages})

        app = create_app(
            settings=Settings(zrent_db_path=str(tmp_path / "switch.db")),
            badge_gate=AgentBadgeGate(),
            opencode=OpenCodeClient("http://native", transport=httpx.MockTransport(native)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test", headers={"X-ZRent-User-Id": "alice"},
        ) as client:
            conversation = (await client.post("/api/conversations", json={})).json()
            path = f"/api/conversations/{conversation['conversationId']}/runs"
            lookup = await _submit(client, path, "turn1", "查一下 B02")
            assert lookup.json()["result"]["text"] == "房源 B02，月租 $6,900。"
            draft = await _submit(client, path, "turn2", instruction)
            assert draft.status_code == 201
            assert draft.json()["waitReason"] == "waiting_user"
            english = instruction.startswith("Please") or instruction.startswith("Start")
            assert draft.json()["replyLocale"] == ("en" if english else "zh")
            assert ("Review room C02-6A" if english else "请在确认卡上核对房源 C02-6A") in draft.json()["result"]["text"]
            card, = draft.json()["result"]["cards"]
            assert card["roomId"] == "C02-6A"
            request = (await client.get(card["verificationUrl"].replace("/verify/", "/api/requests/"))).json()
            assert request["requestId"] == card["cardRef"]["id"]
            assert request["data"]["roomId"] == "C02-6A"
            assert request["data"]["monthlyRent"] == 7220
            assert request["data"]["minimumMonthlyIncome"] == 21660
            event, = remembered
            assert event["resume"] is False
            assert f"C02-6A 创建收入预检申请 {request['requestId']}" in event["text"]
            replay = await _submit(client, path, "turn2", instruction)
            assert replay.json() == draft.json()
            with app.state.zrent_service.db.read() as conn:
                assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 1

    asyncio.run(scenario())


def test_b02_own_card_can_be_recovered_and_followed_up(tmp_path: Path) -> None:
    async def scenario() -> None:
        calls = []
        request_id = None
        messages = []
        session_id = None
        settings = Settings(zrent_db_path=str(tmp_path / "conversation.db"))

        async def native(request: httpx.Request) -> httpx.Response:
            nonlocal request_id, session_id
            if request.url.path == "/api/session":
                payload = json.loads(request.content)
                assert payload["agent"] == "zrent"
                session_id = payload["id"]
                return httpx.Response(200, json={"data": {"id": session_id}})
            if request.url.path.endswith("/prompt"):
                assert request.url.path == f"/api/session/{session_id}/prompt"
                prompt = json.loads(request.content)
                calls.append(prompt)
                service_headers = {
                    "X-ZRent-Service-Token": settings.zrent_service_token,
                    "X-ZRent-Runtime-Session-Id": session_id,
                }
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://test",
                ) as tool_client:
                    if request_id is None:
                        tool = await tool_client.post(
                            "/api/requests",
                            headers={**service_headers, "Idempotency-Key": "first-b02"},
                            json={"action": "income_precheck", "target": {"roomId": "B02"}},
                        )
                        assert tool.status_code == 201
                        request_id = tool.json()["requestId"]
                        tool_name = "create_income_check_draft"
                    else:
                        tool = await tool_client.get(f"/api/requests/{request_id}", headers=service_headers)
                        assert tool.status_code == 200
                        tool_name = "get_request_status"
                messages[:0] = [
                    {
                        "type": "assistant", "agent": "zrent", "content": [
                            {"type": "reasoning", "text": "private reasoning stays in OpenCode"},
                            {"type": "tool", "name": tool_name, "state": {
                                "status": "completed",
                                "content": [{"type": "text", "text": tool.text}],
                            }},
                        ],
                    },
                    {"type": "user", "id": prompt["id"], "text": prompt["text"]},
                ]
                return httpx.Response(200, json={"data": {"id": prompt["id"]}})
            if request.url.path.endswith("/wait"):
                return httpx.Response(204)
            assert request.url.path.endswith("/message")
            return httpx.Response(200, json={"data": messages})

        app = create_app(
            settings=settings,
            badge_gate=AgentBadgeGate(),
            opencode=OpenCodeClient("http://native", transport=httpx.MockTransport(native)),
        )
        renter = {"X-ZRent-User-Id": "alice"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test", headers=renter,
        ) as client:
            injected = await client.post("/api/conversations", json={"runtimeSessionId": "ses_someone_else"})
            assert injected.status_code == 422
            conversation = await client.post("/api/conversations", json={})
            assert conversation.status_code == 201
            path = f"/api/conversations/{conversation.json()['conversationId']}/runs"
            first = await _submit(client, path, "turn1", "就是刚才那套，帮我做收入预检")
            assert first.status_code == 201
            run = first.json()
            assert run["status"] == "waiting"
            assert run["waitReason"] == "waiting_user"
            assert run["result"]["cards"][0]["cardRef"] == {"kind": "request", "id": request_id}
            assert "private reasoning" not in first.text

            replay = await _submit(client, path, "turn1", "就是刚才那套，帮我做收入预检", stream=True)
            assert "event: card.updated" in replay.text and "event: run.completed" in replay.text
            assert "event: run.started" not in replay.text
            assert len(calls) == 1

            denied = await client.get(run["statusUrl"], headers={"X-ZRent-User-Id": "bob"})
            assert denied.status_code == 404
            conflict = await _submit(client, path, "turn1", "换一条消息")
            assert conflict.status_code == 409

            follow_up = await _submit(client, path, "turn2", "查原申请", stream=True)
            assert "event: run.started" in follow_up.text
            assert "event: card.updated" in follow_up.text
            assert f'"requestId": "{request_id}"' in follow_up.text
            assert len(calls) == 2
            assert calls[0]["id"] != calls[1]["id"]

            history = await client.get("/api/conversations?limit=1")
            assert history.status_code == 200
            assert history.headers["cache-control"] == "no-store"
            assert history.json()["items"][0]["conversationId"] == conversation.json()["conversationId"]
            assert history.json()["items"][0]["turnCount"] == 2
            newer = await client.get(f"{path}?limit=1")
            assert newer.status_code == 200
            assert newer.json()["items"][0]["runId"] != run["runId"]
            earlier = await client.get(path, params={"before": newer.json()["nextBefore"], "limit": 1})
            assert [item["runId"] for item in earlier.json()["items"]] == [run["runId"]]
            assert "text_hash" not in earlier.text and "就是刚才那套，帮我做收入预检" not in earlier.text
            other_user = {"X-ZRent-User-Id": "bob"}
            assert (await client.get("/api/conversations", headers=other_user)).json()["items"] == []
            assert (await client.get(path, headers=other_user)).status_code == 404

    asyncio.run(scenario())


def test_cancelling_an_active_run_interrupts_native_session_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        waiting = asyncio.Event()
        stopping = asyncio.Event()
        sends = 0

        async def native(request: httpx.Request) -> httpx.Response:
            nonlocal sends
            if request.url.path == "/api/session":
                return httpx.Response(200, json={"data": {"id": json.loads(request.content)["id"]}})
            if request.url.path.endswith("/prompt"):
                sends += 1
                return httpx.Response(200, json={"data": {"id": json.loads(request.content)["id"]}})
            if request.url.path.endswith("/wait"):
                waiting.set()
                await stopping.wait()
                return httpx.Response(204)
            assert request.url.path.endswith("/interrupt") and not stopping.is_set()
            stopping.set()
            return httpx.Response(200, json={"interrupted": True})

        app = create_app(
            settings=Settings(zrent_db_path=str(tmp_path / "cancel.db")),
            opencode=OpenCodeClient("http://native", transport=httpx.MockTransport(native)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test", headers={"X-ZRent-User-Id": "alice"},
        ) as client:
            conversation = (await client.post("/api/conversations", json={})).json()
            path = f"/api/conversations/{conversation['conversationId']}/runs"
            first = asyncio.create_task(_submit(client, path, "turn1", "帮我做刚才那套的预检"))
            await asyncio.wait_for(waiting.wait(), timeout=3)
            duplicate = await _submit(client, path, "turn1", "帮我做刚才那套的预检")
            assert duplicate.status_code == 202 and sends == 1
            conflict = await _submit(client, path, "turn2", "给 C03 做预检")
            assert conflict.status_code == 409
            cancelled = await client.post(duplicate.json()["statusUrl"] + "/cancel")
            assert cancelled.json()["status"] == "cancelled" and stopping.is_set()
            assert (await first).json()["status"] == "cancelled"
            assert (await client.post(duplicate.json()["statusUrl"] + "/cancel")).json()["status"] == "cancelled"

    asyncio.run(scenario())


def test_timed_out_run_releases_slot_and_does_not_resubmit_on_reload(tmp_path: Path) -> None:
    async def scenario() -> None:
        calls = []

        async def native(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("/session"):
                return httpx.Response(200, json={"data": {"id": json.loads(request.content)["id"]}})
            if request.url.path.endswith("/prompt"):
                return httpx.Response(200, json={"data": {"id": json.loads(request.content)["id"]}})
            if request.url.path.endswith("/wait"):
                await asyncio.Event().wait()
            assert request.url.path.endswith("/interrupt")
            return httpx.Response(200, json={"interrupted": True})

        app = create_app(
            settings=Settings(zrent_db_path=str(tmp_path / "timeout.db"), zrent_run_timeout_seconds=1),
            opencode=OpenCodeClient("http://native", transport=httpx.MockTransport(native)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test", headers={"X-ZRent-User-Id": "alice"},
        ) as client:
            conversation = (await client.post("/api/conversations", json={})).json()
            path = f"/api/conversations/{conversation['conversationId']}/runs"
            first = await _submit(client, path, "turn1", "帮我做刚才那套的预检")
            run = first.json()
            assert run["status"] == "failed" and run["errorCode"] == "runtime_timeout"
            assert calls[-1].endswith("/interrupt")
            snapshot = list(calls)
            assert (await _submit(client, path, "turn1", "帮我做刚才那套的预检")).json() == run
            assert calls == snapshot
            second = await _submit(client, path, "turn2", "再查房源")
            assert second.status_code == 201
            assert second.json()["runId"] != run["runId"]

    asyncio.run(scenario())


@pytest.mark.parametrize(("message", "interface", "expected"), [
    ("Start an income pre-check for C02-6A.", "zh", "en"),
    ("帮我查一下 B02 的月租", "en", "zh"),
    ("What is the monthly rent for 花园?", "zh", "en"),
    ("C02-6A", "zh", "zh"), ("7220", "en", "en"),
])
def test_turn_language(message, interface, expected):
    from app.runtime.conversation import reply_language
    assert reply_language(message, interface) == expected
