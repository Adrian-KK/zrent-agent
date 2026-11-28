"""Command line entry point for the local ZRent RAG experiment."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from embeddings import BgeEncoder
from session_memory import chat, clear_session, session_status
from store import SECTIONS, answer, connect, forget_preference, index_knowledge, list_preferences, prune_preferences, save_preference

ROOT = Path(__file__).resolve().parent


def main() -> int:
    output_encoding = getattr(sys.stdout, "reconfigure", None)
    if output_encoding:
        output_encoding(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / ".local" / "knowledge.sqlite3")
    parser.add_argument("--model-dir", type=Path, help="Use local model files to enable hybrid search.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("index", help="Rebuild the public index from the supplied fixture.")
    ask = commands.add_parser("ask", help="Return grounded excerpts and source references.")
    ask.add_argument("query")
    ask.add_argument("--limit", type=int, default=3)
    ask.add_argument("--user", help="Explicitly include the selected synthetic account's preferences.")
    turn = commands.add_parser("chat", help="Ask with short-lived context for one synthetic session.")
    turn.add_argument("query")
    turn.add_argument("--user", required=True)
    turn.add_argument("--session", required=True)
    turn.add_argument("--limit", type=int, default=3)
    sessions = commands.add_parser("session")
    session_actions = sessions.add_subparsers(dest="action", required=True)
    for action in ("show", "clear"):
        command = session_actions.add_parser(action)
        command.add_argument("--user", required=True)
        command.add_argument("--session", required=True)
    memory = commands.add_parser("memory")
    actions = memory.add_subparsers(dest="action", required=True)
    for action in ("set", "list", "forget", "prune"):
        command = actions.add_parser(action)
        command.add_argument("--user", required=True)
        if action == "set":
            command.add_argument("key", choices=SECTIONS)
            command.add_argument("value")
            command.add_argument("--ttl-days", type=int, help="Expire this preference after 1–365 days.")
        elif action == "forget":
            targets = command.add_mutually_exclusive_group(required=True)
            targets.add_argument("--key", choices=SECTIONS)
            targets.add_argument("--all", action="store_true")
    args = parser.parse_args()

    try:
        encoder = None
        if args.model_dir and args.command in ("ask", "chat", "index"):
            deps = ROOT / ".local" / "deps"
            if deps.is_dir():
                sys.path.append(str(deps))
            encoder = BgeEncoder(args.model_dir)
        with connect(args.db) as db:
            if args.command == "index":
                count = index_knowledge(db, ROOT / "knowledge.json", encoder)
                result = {"indexed_chunks": count, "retrieval_mode": "hybrid" if encoder else "lexical"}
            elif args.command == "ask":
                result = answer(db, args.query, owner=args.user, limit=args.limit, encoder=encoder)
            elif args.command == "chat":
                result = chat(db, args.query, owner=args.user, session_id=args.session,
                              limit=args.limit, encoder=encoder)
            elif args.command == "session":
                if args.action == "show":
                    result = session_status(db, args.user, args.session)
                else:
                    result = {"deleted": clear_session(db, args.user, args.session)}
            elif args.action == "set":
                save_preference(db, args.user, args.key, args.value, ttl_days=args.ttl_days)
                result = {"saved": args.key}
            elif args.action == "list":
                result = {"preferences": list_preferences(db, args.user)}
            elif args.action == "prune":
                result = {"deleted": prune_preferences(db, args.user)}
            else:
                result = {"deleted": forget_preference(db, args.user, args.key)}
    except (OSError, ImportError, ValueError, sqlite3.Error) as error:
        print(f"RAG error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
