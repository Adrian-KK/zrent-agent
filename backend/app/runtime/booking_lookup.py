"""Read-only renter booking lookups for chat. Writes stay in the consent workflow."""
import re
from datetime import datetime

from app.business.facility_time import NEW_YORK, utc_text

NAMES = {
    "gym": ("Gym", "健身房"), "soccer": ("Soccer field", "足球场"),
    "basketball": ("Basketball court", "篮球场"), "tennis": ("Tennis court", "网球场"),
    "pool": ("Swimming pool", "游泳池"), "board_game_room": ("Board game room", "桌游室"),
}
FACILITIES = {"gym": r"健身|\bgym\b", "soccer": r"足球|\bsoccer\b|\bfootball\b",
              "basketball": r"篮球|\bbasketball\b", "tennis": r"网球|\btennis\b",
              "pool": r"泳池|游泳|\bpool\b", "board_game_room": r"棋牌|桌游|board[ -]game"}
PERSONAL = re.compile(r"(?:我的|自己的|我有|我订|我预[约订]|我是否|我有没有|有没有预约|约过|已经预约|预约了|"
                      r"预约(?:情况|记录|状态|成功|了吗)|我.*(?:哪些|什么).*(?:约|订)|(?:查|看|列出|显示).{0,8}(?:已有|已订|已约|预约记录|预约情况|预约列表)|"
                      r"\b(?:my|mine|our|did i|do i have|have i|am i booked|did my|have we)\b)", re.I)
BOOKING = re.compile(r"预约|预订|预定|日程|book(?:ed|ing|ings)?\b|reservations?\b|schedule", re.I)
OTHER = re.compile(r"其他人|别人|他人|室友|所有住户|everyone|other (?:people|residents)|roommate", re.I)
ACTION = re.compile(r"取消|删除|清空|改约|改期|空位|空闲|可约|可预约|可用时段|cancel|delete|clear|reschedul|available|availability|free slot|帮我(?:约|订)|(?:want|like|need) to (?:book|reserve)\b|\b(?:book|reserve) (?:me|a|the|my|our)\b", re.I)

def lookup_intent(message):
    text = message.strip()
    if OTHER.search(text) or ACTION.search(text) or re.search(r"\b(?:req|bk)_", text):
        return False, None
    facility = next((f for f, pat in FACILITIES.items() if re.search(pat, text, re.I)), None)
    short_followup = re.fullmatch(r"(?:查|看)?(?:一下)?(?:我自己的|我已有的|我已预约的|我订的|my own|mine)[。.!！?？]?",text,re.I)
    if re.search(r"(?:帮我|给我|我要|我想)(?:预约|预订|预定)|(?:能否|可以|能不能).{0,8}(?:预约|预订)|\b(?:can|could) (?:i|we) (?:book|reserve)\b",text,re.I):
        return False, facility
    neutral_lookup = re.fullmatch(r"(?:查看|查询|列出|显示|查|看)(?:一下|下)?(?:全部|所有)?(?:设施)?预约(?:记录|情况|状态|列表)?[。？！?！]?|(?:show|list|check) (?:bookings|reservations)[.!?]?",text,re.I)
    query = (BOOKING.search(text) or facility) and PERSONAL.search(text)
    return bool(query or short_followup or neutral_lookup), facility

def previous_lookup(service, caller, conversation_id, run_id):
    with service.db.read() as conn:
        row = conn.execute("""
            SELECT json_extract(result_json,'$.bookingLookup') FROM conversation_runs
            WHERE user_id=? AND conversation_id=? AND run_id<>?
            ORDER BY created_at DESC, run_id DESC LIMIT 1
        """,(caller.user_id, conversation_id, run_id)).fetchone()
    return row[0] if row else None

def schedule_reply(service, caller, facility, locale):
    service.check_agent_badge(caller, required=True)
    zh = locale == "zh"
    def msg(en, cn): return cn if zh else en
    def display(f): return NAMES.get(f, (f, f))[int(zh)]
    items = service.booking_schedule(caller, facility, limit=8)
    title = display(facility) if facility else msg("facility", "设施")
    intro = msg(f"Your {title.lower()} bookings (New York time):", f"你的{title}预约（纽约时间）：")
    states = {"confirmed": ("Confirmed","已预约"), "completed": ("Completed","已结束"),
              "cancelled": ("Cancelled","已取消"), "superseded": ("Rescheduled","已改期")}
    lines = [intro] if items["items"] else [msg(f"No {title.lower()} bookings are on your schedule.",
                                              f"你的时间表里还没有{title}预约记录。")]
    requests = []
    for b in items["items"]:
        slot = b["slot"]
        start, end = (datetime.fromisoformat(slot[k].replace("Z","+00:00")).astimezone(NEW_YORK) for k in ("startAt","endAt"))
        lines.append(f"- {display(slot['facilityId'])} · {start:%Y-%m-%d %H:%M}–{end:%H:%M} · {msg(*states[b['status']])}")
        if b["status"] == "confirmed": requests.append(b["requestId"])
    if items["nextOffset"] is not None:
        lines.append(msg("More bookings are in My bookings.", "更多记录可在「我的预约」中查看。"))
    with service.db.read() as conn:
        pending = conn.execute("""
            SELECT request_id FROM requests WHERE user_id=? AND action IN ('facility_booking','facility_reschedule')
              AND business_status IN ('awaiting_confirmation','awaiting_proof','processing')
              AND (julianday(expires_at) > julianday(?) OR business_status='processing')
              AND (? IS NULL OR json_extract(target_json,'$.facilityId')=?)
            ORDER BY created_at DESC LIMIT 3
            """, (caller.user_id, utc_text(service.facility_clock()), facility, facility)).fetchall()
    if pending:
        lines.append(msg("You also have pending requests. Open a card to see the next step.",
                         "还有未完成的预约申请，可打开确认卡查看下一步。"))
        requests.extend(row["request_id"] for row in pending)
    lines.append(msg("[Open my bookings](/status?view=facilities#my-bookings)", "[查看我的预约时间表](/status?view=facilities#my-bookings)"))
    return "\n".join(lines), requests
