"""Short-lived, account-scoped topic memory for local multi-turn retrieval."""

import json
import re
import sqlite3
import time
from uuid import uuid4

from embeddings import Encoder
from store import DEMO_OWNER, _validate_owner, answer, list_preferences

SESSION_TTL = 24 * 60 * 60
MAX_RECENT = 4
MAX_TOPICS = 6
CONTEXT_CHARS = 1_500
FOLLOW_UPS = {
    "那如果失败呢", "如果失败呢", "那失败了怎么办", "失败了怎么办", "那怎么办",
    "接着说", "刚才那个呢", "那还能按原计划去吗", "还能按原计划去吗",
}
PREFERENCE_REQUEST = re.compile(r"(我的|记得|保存的).{0,8}(偏好|预算|楼层|户型|分区)")
HOUSE_SEARCH = re.compile(r"(帮我|给我|想|继续)?(找房|看房|找套|选房|筛选房源|推荐房源)")


def _session_key(owner: str, session_id: str) -> tuple[str, str]:
    _validate_owner(owner)
    if not DEMO_OWNER.fullmatch(session_id):
        raise ValueError("Invalid session identifier")
    return owner, session_id


def _snapshot(db: sqlite3.Connection, owner: str, session_id: str) -> tuple[str | None, dict, int | None]:
    key = _session_key(owner, session_id)
    row = db.execute(
        "SELECT revision, context, expires_at FROM session_memory WHERE owner = ? AND session_id = ?", key,
    ).fetchone()
    if row is None:
        return None, {"recent": [], "summary": []}, None
    context = json.loads(row["context"]) if row["expires_at"] > int(time.time()) else {"recent": [], "summary": []}
    return row["revision"], context, row["expires_at"]


def session_status(db: sqlite3.Connection, owner: str, session_id: str) -> dict:
    revision, context, expires_at = _snapshot(db, owner, session_id)
    now = int(time.time())
    status = "missing" if revision is None else "expired" if expires_at <= now else "active"
    return {"session_id": session_id, "status": status, "expires_at": expires_at, **context}


def clear_session(db: sqlite3.Connection, owner: str, session_id: str) -> int:
    return db.execute(
        "DELETE FROM session_memory WHERE owner = ? AND session_id = ?", _session_key(owner, session_id),
    ).rowcount


def _append(context: dict, turn: dict) -> str:
    context["recent"].append(turn)
    while len(context["recent"]) > MAX_RECENT or len(json.dumps(context, ensure_ascii=False)) > CONTEXT_CHARS:
        if len(context["recent"]) <= 1:
            if context["summary"]:
                context["summary"].pop()
                continue
            raise ValueError("Session context exceeds configured budget")
        retired = context["recent"].pop(0)["topic"]
        if retired:
            summary = [item for item in context["summary"] if item["id"] != retired["id"]]
            context["summary"] = [retired, *summary][:MAX_TOPICS]
    return json.dumps(context, ensure_ascii=False)


def chat(
    db: sqlite3.Connection, query: str, *, owner: str, session_id: str, limit: int = 3,
    encoder: Encoder | None = None,
) -> dict:
    if not query.strip() or len(query) > 600 or not 1 <= limit <= 10:
        raise ValueError("Query must contain 1–600 characters and limit must be between 1 and 10")
    revision, context, _ = _snapshot(db, owner, session_id)
    compact_query = re.sub(r"[\s，,。.!！?？]+", "", query)
    continued_from = None
    preferences = []
    preference_request = bool(PREFERENCE_REQUEST.search(query))
    if preference_request or HOUSE_SEARCH.search(query):
        preferences = list_preferences(db, owner)

    if compact_query in FOLLOW_UPS:
        previous = context["recent"][-1]["topic"] if context["recent"] else None
        if previous:
            # Re-read public source metadata so a reindex cannot revive an old revision.
            current = db.execute(
                "SELECT title FROM chunks WHERE id = ? AND revision = ?", (previous["id"], previous["revision"]),
            ).fetchone()
            if current:
                continued_from = previous["id"]
                query = f"{current['title']}。{query}"
        if not continued_from:
            return {"status": "clarification_needed", "answer": "你指的是哪项业务？请补充主题。",
                    "sources": [], "preferences": [], "session_id": session_id}

    if preference_request:
        text = "；".join(f"{item['label']}：{item['value']}" for item in preferences)
        result = {"status": "preferences_found" if preferences else "no_preferences",
                  "answer": text or "当前账号还没有已保存的偏好。", "sources": [], "retrieval_mode": None}
    else:
        result = answer(db, query[:600], limit=limit, encoder=encoder)

    source = next(iter(result["sources"]), None)
    topic = {key: source[key] for key in ("id", "revision")} if source else None
    serialized = _append(context, {"topic": topic, "status": result["status"]})
    # Each invocation completes one short write transaction after retrieval.
    # The old revision prevents a concurrent update or clear from being overwritten.
    with db:
        key = _session_key(owner, session_id)
        expiry = int(time.time()) + SESSION_TTL
        if revision is None:
            updated = db.execute(
                """INSERT INTO session_memory VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(owner, session_id) DO NOTHING""",
                (*key, uuid4().hex, serialized, expiry),
            )
        else:
            updated = db.execute(
                """UPDATE session_memory SET revision = ?, context = ?, expires_at = ?
                   WHERE owner = ? AND session_id = ? AND revision = ?""",
                (uuid4().hex, serialized, expiry, *key, revision),
            )
        if updated.rowcount != 1:
            raise ValueError("Session changed during retrieval. Retry the turn.")
        db.execute("DELETE FROM session_memory WHERE owner = ? AND expires_at <= ?", (owner, int(time.time())))
    return {**result, "preferences": preferences, "session_id": session_id, "continued_from": continued_from}
