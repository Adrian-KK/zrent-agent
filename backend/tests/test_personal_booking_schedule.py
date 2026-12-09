"""Resident schedule across chats, occupancy release and history isolation."""
import asyncio

import pytest

from app.business.service import CallerContext
from app.runtime.booking_lookup import lookup_intent, schedule_reply
from app.runtime.conversation import ConversationRuntime
from app.runtime.opencode import OpenCodeError
from test_facilities_d2 import QUERY, query
from test_facilities_d3 import OTHER, RENTER, consent, env
from test_facilities_d4 import CANCEL, make_booking, make_change

def user(headers):
    uid = headers["X-ZRent-User-Id"]
    return CallerContext("renter", uid, "renter:"+uid, "zrent-agent-v1")

@pytest.mark.parametrize("facility", ["basketball", "pool", "tennis", "board_game_room"])
def test_internal_schedule_complete_booking_cancel_and_hide(env, facility):
    def offers():
        r = query(env, {**QUERY, "facilityIds":[facility]}, RENTER)
        assert r.status_code == 200, r.text
        return r.json()["items"]
    items = offers()
    assert items
    initial = items[0]
    key = (initial["resourceId"], initial["startAt"])
    def remaining():
        return next((x["remaining"] for x in offers() if (x["resourceId"],x["startAt"]) == key), 0)
    record = make_booking(env, "test", offered=initial["slotOfferId"])
    booking = record["data"]["bookingId"]
    assert remaining() == initial["remaining"]-1
    page = env.client.get("/api/bookings", headers=RENTER).json()
    assert [(b["bookingId"],b["canCancel"],b["calendarSyncStatus"]) for b in page["items"]] == [(booking,True,"not_applicable")]
    assert env.client.get("/api/bookings", headers=OTHER).json()["items"] == []
    assert env.client.delete("/api/booking-history/"+booking, headers=OTHER).status_code == 404
    assert env.client.delete("/api/booking-history/"+booking, headers=RENTER).status_code == 409
    cancel_req = make_change(env, CANCEL, booking, "cancel")
    assert consent(env, cancel_req["requestId"], key="cancel-yes").json()["businessStatus"] == "completed"
    assert remaining() == initial["remaining"]
    assert env.client.get("/api/bookings",headers=RENTER).json()["items"][0]["status"] == "cancelled"
    assert env.client.delete("/api/booking-history",headers=RENTER).json()["removed"] == 1
    assert env.client.get("/api/bookings",headers=RENTER).json()["items"] == []

def test_lookup_across_chats_without_model_and_archive(env):
    booked = make_booking(env,"original")
    owner = user(RENTER)
    class Offline:
        async def create_session(self, session_id):
            raise OpenCodeError("offline")
    async def ask():
        rt = ConversationRuntime(env.svc, Offline())
        for person, text, count in [(owner,"查一下我的足球场预约",1),(user(OTHER),"Show my reservations",0)]:
            chat = await rt.create_conversation(person)
            cid = chat["conversationId"]
            _, run = env.svc.create_run(caller=person,conversation_id=cid,client_message_id="one",text=text,
                                        reply_locale="zh" if count else "en")
            reply = await rt.start(person,run,text)
            assert reply["status"] == "completed" and len(reply["result"]["cards"]) == count
            if count: assert reply["result"]["cards"][0]["requestId"] == booked["requestId"]
            assert env.client.delete("/api/conversations/"+cid,headers=RENTER if count else OTHER).json()["removed"]==1
    asyncio.run(ask())
    assert env.client.get("/api/conversations",headers=RENTER).json()["items"]==[]
    assert env.client.get("/api/bookings",headers=RENTER).json()["items"]

@pytest.mark.parametrize(("message","personal"),[("查看一下健身房有没有预约",True),("我有没有预约",True),
    ("Have I booked the gym?",True),("我的健身房可预约时段",False),("帮我预约足球场",False),
    ("I would like to book my gym session",False),("Reserve my tennis court",False),("取消我的预约",False),("查看其他人的预约",False),("我自己的",True)])
def test_lookup_intent(message,personal):
    assert lookup_intent(message)[0] is personal

def test_remove_finished_requests_isolated_and_repeatable(env):
    record = make_booking(env, "original")
    booking_id = record["data"]["bookingId"]
    history = "/api/booking-request-history"
    delete = env.client.delete
    assert delete(history + "/" + record["requestId"], headers=RENTER).status_code == 409
    assert delete(history, headers=RENTER).json()["removed"] == 0
    cancel = make_change(env, CANCEL, booking_id, "cancel")
    assert delete(history + "/" + cancel["requestId"], headers=RENTER).status_code == 409
    assert consent(env, cancel["requestId"], key="confirm").json()["businessStatus"] == "completed"
    assert delete(history, headers=OTHER).json()["removed"] == 0
    assert delete(history + "/" + cancel["requestId"], headers=RENTER).json()["removed"] == 1
    assert delete(history, headers=RENTER).json()["removed"] == 1
    assert delete(history, headers=RENTER).json()["removed"] == 0
    assert env.client.get("/api/bookings", headers=RENTER).json()["items"] == []
