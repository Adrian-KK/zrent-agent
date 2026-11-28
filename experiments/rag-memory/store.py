"""Local public knowledge retrieval and explicit, account-scoped preferences."""

import json
import re
import sqlite3
import time
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

from embeddings import Encoder, cosine

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    source TEXT NOT NULL,
    revision TEXT NOT NULL,
    profile TEXT,
    vector BLOB
);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(id UNINDEXED, title, body);
CREATE TABLE IF NOT EXISTS preferences (
    owner TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(owner, key)
);
CREATE TABLE IF NOT EXISTS session_memory (
    owner TEXT NOT NULL,
    session_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    context TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY(owner, session_id)
);
"""

SECTIONS = ("zone", "bedrooms", "layout", "max_monthly_rent_usd", "floor_preference")
RESPONSE_NAMES = {
    "zone": "偏好分区",
    "bedrooms": "卧室数量",
    "layout": "户型",
    "max_monthly_rent_usd": "月租预算上限（美元）",
    "floor_preference": "楼层偏好",
}
WORDS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
HAN = re.compile(r"[\u3400-\u9fff]")
QUESTION_TERMS = {"请问", "你好", "什么", "怎么", "如何", "一下", "可以", "是不是", "how", "what", "the", "can"}
QUERY_ALIASES = {"健身设施": "健身房", "泳池": "游泳池"}
DEMO_OWNER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}\Z")


def terms(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    result = []
    for word in WORDS.findall(normalized):
        if HAN.match(word) and len(word) > 1:
            result.extend(word[i : i + 2] for i in range(len(word) - 1))
        else:
            result.append(word)
    return result


def split_text(text: str, limit: int = 380, overlap: int = 48) -> list[str]:
    """Prefer sentence/paragraph boundaries and carry an overlap for long sections."""
    sentences = re.split(r"(?<=[。！？；.!?])\s*|\n+", text.strip())
    units = [sentence[i : i + limit - overlap] for sentence in sentences if sentence
             for i in range(0, len(sentence), limit - overlap)]
    chunks: list[str] = []
    current = ""
    for part in units:
        if len(current) + len(part) > limit:
            chunks.append(current)
            current = current[-overlap:] if overlap else ""
        current += part
    if current:
        chunks.append(current)
    return chunks


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA secure_delete = ON")
        db.executescript(SCHEMA)
        _migrate_preferences(db)
        with db:
            yield db
    finally:
        db.close()


def _migrate_preferences(db: sqlite3.Connection) -> None:
    fields = {row["name"] for row in db.execute("PRAGMA table_info(preferences)")}
    if {"expires_at", "version"} <= fields:
        return
    # Recheck under the write lock so two first-run processes cannot add the same column.
    with db:
        db.execute("BEGIN IMMEDIATE")
        fields = {row["name"] for row in db.execute("PRAGMA table_info(preferences)")}
        if "expires_at" not in fields:
            db.execute("ALTER TABLE preferences ADD COLUMN expires_at INTEGER")
        if "version" not in fields:
            db.execute("ALTER TABLE preferences ADD COLUMN version INTEGER NOT NULL DEFAULT 1")


def index_knowledge(db: sqlite3.Connection, source_path: Path, encoder: Encoder | None = None) -> int:
    documents = json.loads(source_path.read_text(encoding="utf-8"))
    rows = []
    document_ids = set()
    for document in documents:
        key, title, text, source, revision = (
            document[field].strip() for field in ("id", "title", "text", "source", "revision")
        )
        if (not DEMO_OWNER.fullmatch(key) or key in document_ids or not all((title, text, source, revision))
                or urlsplit(source).scheme != "https" or not urlsplit(source).hostname):
            raise ValueError(f"Invalid or duplicate public knowledge source: {key}")
        document_ids.add(key)
        rows.extend((f"{key}.{i}", title, body, source, revision)
                    for i, body in enumerate(split_text(text), start=1))
    if not rows:
        raise ValueError("Knowledge corpus is empty")
    vectors = encoder.encode([f"{row[1]}。{row[2]}" for row in rows]) if encoder else [None] * len(rows)
    if len(vectors) != len(rows):
        raise ValueError("Embedding result count differs from chunk count")

    # A rebuild replaces the public corpus atomically and leaves private preferences intact.
    with db:
        db.execute("DELETE FROM knowledge_fts")
        db.execute("DELETE FROM chunks")
        db.executemany(
            "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(*row, encoder.profile if encoder else None, vector) for row, vector in zip(rows, vectors)],
        )
        db.executemany(
            "INSERT INTO knowledge_fts VALUES (?, ?, ?)",
            [(row[0], " ".join(terms(row[1])), " ".join(terms(row[2]))) for row in rows],
        )
    return len(rows)


def retrieve(
    db: sqlite3.Connection, query: str, limit: int = 4, encoder: Encoder | None = None,
    dense_min: float = 0.53,
) -> list[dict]:
    if not query.strip() or len(query) > 600 or not 1 <= limit <= 10:
        raise ValueError("Query must contain 1–600 characters and limit must be between 1 and 10")
    expanded = " ".join([query, *(canonical for alias, canonical in QUERY_ALIASES.items() if alias in query)])
    query_terms = list(dict.fromkeys(term for term in terms(expanded) if term not in QUESTION_TERMS))[:48]
    if not query_terms:
        return []
    candidate_limit = max(12, limit * 4)
    expression = " OR ".join(f'"{term}"' for term in query_terms)
    query_set = set(query_terms)
    lexical = []
    for row in db.execute(
        """SELECT id, title, body FROM knowledge_fts WHERE knowledge_fts MATCH ?
           ORDER BY bm25(knowledge_fts, 0, 3, 1), id LIMIT ?""",
        (expression, candidate_limit),
    ):
        matched = query_set.intersection(set(row["title"].split()) | set(row["body"].split()))
        exact_id = any(term.isascii() and re.fullmatch(r"[a-z]+[0-9]+", term) for term in matched)
        if len(matched) >= 2 or exact_id or (len(query_set) == 1 and matched):
            lexical.append(row["id"])
    dense: list[str] = []
    if encoder:
        rows = db.execute("SELECT id, profile, vector FROM chunks").fetchall()
        if rows and any(row["profile"] != encoder.profile or row["vector"] is None for row in rows):
            raise ValueError("Embedding profile does not match the index. Rebuild it with this model.")
        if rows:
            query_vector = encoder.encode([query], query=True)[0]
            scores = [(row["id"], cosine(query_vector, row["vector"])) for row in rows]
            dense = [key for key, score in sorted(scores, key=lambda pair: (-pair[1], pair[0]))
                     if score >= dense_min][:candidate_limit]
    fused: dict[str, float] = defaultdict(float)
    for ranking in (lexical, dense):
        for rank, key in enumerate(ranking, 1):
            fused[key] += 1 / (60 + rank)
    ordered = sorted(fused, key=lambda key: (-fused[key], key))
    ranked = []
    for key in ordered:
        row = db.execute("SELECT id, title, body, source, revision FROM chunks WHERE id = ?", (key,)).fetchone()
        # Match exact IDs and terminology in titles before generic body matches.
        title_matches = len(query_set.intersection(terms(row["title"])))
        body_matches = len(query_set.intersection(terms(row["body"])))
        ranked.append((fused[key] + 0.0015 * title_matches + 0.0007 * body_matches, dict(row)))
    ranked.sort(key=lambda item: (-item[0], item[1]["id"]))
    return [dict(item, citation=f"K{i}") for i, (_, item) in enumerate(ranked[:limit], start=1)]


def _validate_owner(owner: str) -> None:
    if not DEMO_OWNER.fullmatch(owner):
        raise ValueError("Invalid owner identifier")


def _preference(key: str, value: str) -> str:
    value = value.strip()
    if key == "zone" and value.upper() in ("A", "B", "C", "D", "E"):
        return value.upper()
    if key == "layout" and value in ("开间", "一居室", "两居室", "三居室", "独栋"):
        return value
    if key == "floor_preference" and value in ("low", "mid", "high"):
        return value
    if key in ("bedrooms", "max_monthly_rent_usd") and re.fullmatch(r"[0-9]{1,5}", value):
        number = int(value)
        if key == "bedrooms" and 0 <= number <= 8:
            return str(number)
        if key == "max_monthly_rent_usd" and 1 <= number <= 99_999:
            return str(number)
    raise ValueError("Unsupported preference field or value")


def save_preference(db: sqlite3.Connection, owner: str, key: str, value: str,
                    *, ttl_days: int | None = None) -> None:
    _validate_owner(owner)
    if ttl_days is not None and not 1 <= ttl_days <= 365:
        raise ValueError("Preference TTL must be between 1 and 365 days")
    expires_at = int(time.time()) + ttl_days * 86400 if ttl_days is not None else None
    db.execute(
        """INSERT INTO preferences(owner, key, value, expires_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(owner, key) DO UPDATE SET value=excluded.value, expires_at=excluded.expires_at,
             updated_at=CURRENT_TIMESTAMP, version=preferences.version + 1
           WHERE preferences.value != excluded.value OR preferences.expires_at IS NOT excluded.expires_at""",
        (owner, key, _preference(key, value), expires_at),
    )


def list_preferences(db: sqlite3.Connection, owner: str) -> list[dict]:
    _validate_owner(owner)
    return [
        {"key": row["key"], "label": RESPONSE_NAMES[row["key"]], "value": row["value"],
         "updated_at": row["updated_at"], "expires_at": row["expires_at"], "version": row["version"]}
        for row in db.execute(
            """SELECT key, value, updated_at, expires_at, version FROM preferences
               WHERE owner = ? AND (expires_at IS NULL OR expires_at > ?) ORDER BY key""",
            (owner, int(time.time())),
        )
    ]


def forget_preference(db: sqlite3.Connection, owner: str, key: str | None = None) -> int:
    _validate_owner(owner)
    if key is None:
        return db.execute("DELETE FROM preferences WHERE owner = ?", (owner,)).rowcount
    if key not in SECTIONS:
        raise ValueError("Unsupported preference field")
    return db.execute("DELETE FROM preferences WHERE owner = ? AND key = ?", (owner, key)).rowcount


def prune_preferences(db: sqlite3.Connection, owner: str) -> int:
    _validate_owner(owner)
    return db.execute(
        "DELETE FROM preferences WHERE owner = ? AND expires_at <= ?", (owner, int(time.time())),
    ).rowcount


def answer(db: sqlite3.Connection, query: str, *, owner: str | None = None,
           limit: int = 3, encoder: Encoder | None = None) -> dict:
    evidence = retrieve(db, query, limit, encoder)
    preferences = list_preferences(db, owner) if owner else []
    return {
        "status": "evidence_found" if evidence else "insufficient_evidence",
        "answer": "\n".join(f"[{item['citation']}] {item['body']}" for item in evidence)
        if evidence else "本地知识库没有找到足够依据。",
        "sources": evidence,
        "preferences": preferences,
        "retrieval_mode": "hybrid" if encoder else "lexical",
    }
