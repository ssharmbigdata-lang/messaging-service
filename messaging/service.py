"""SQLite persistence and HTTP-independent messaging operations."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


class ValidationError(ValueError):
    """Raised when a caller supplies invalid input."""


class ForbiddenError(PermissionError):
    """Raised when a user is not a participant in a conversation."""


class NotFoundError(LookupError):
    """Raised when a requested resource is absent."""


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_low TEXT NOT NULL REFERENCES users(id),
    user_high TEXT NOT NULL REFERENCES users(id),
    last_message_id INTEGER,
    created_at TEXT NOT NULL,
    CHECK (user_low < user_high),
    UNIQUE (user_low, user_high)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    sender_id TEXT NOT NULL REFERENCES users(id),
    recipient_id TEXT NOT NULL REFERENCES users(id),
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (sender_id != recipient_id)
);

CREATE INDEX IF NOT EXISTS messages_conversation_id_id
    ON messages(conversation_id, id DESC);
CREATE INDEX IF NOT EXISTS conversations_user_low_last_message
    ON conversations(user_low, last_message_id DESC);
CREATE INDEX IF NOT EXISTS conversations_user_high_last_message
    ON conversations(user_high, last_message_id DESC);
"""


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_user_id(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValidationError(f"{field} must be a non-empty string of at most 128 characters")
    return value.strip()


def _message_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "sender_id": row["sender_id"],
        "recipient_id": row["recipient_id"],
        "body": row["body"],
        "created_at": row["created_at"],
    }


class MessageStore:
    """Repository for direct-message conversations backed by SQLite."""

    def __init__(self, database_path: str | Path):
        self.database_path = str(database_path)
        self.initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
        except Exception:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            connection.close()

    def initialize(self) -> None:
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.executescript(SCHEMA)

    def send_message(self, sender_id: object, recipient_id: object, body: object) -> dict[str, object]:
        sender = _clean_user_id(sender_id, "sender_id")
        recipient = _clean_user_id(recipient_id, "recipient_id")
        if sender == recipient:
            raise ValidationError("sender_id and recipient_id must be different")
        if not isinstance(body, str) or not body.strip() or len(body) > 4_000:
            raise ValidationError("body must be a non-empty string of at most 4000 characters")

        user_low, user_high = sorted((sender, recipient))
        now = _timestamp()
        with self._connection() as connection:
            # An immediate transaction prevents two simultaneous first messages from
            # creating competing direct conversations for the same pair.
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                "INSERT OR IGNORE INTO users(id, created_at) VALUES (?, ?)",
                ((sender, now), (recipient, now)),
            )
            conversation = connection.execute(
                "SELECT id FROM conversations WHERE user_low = ? AND user_high = ?",
                (user_low, user_high),
            ).fetchone()
            if conversation is None:
                cursor = connection.execute(
                    "INSERT INTO conversations(user_low, user_high, created_at) VALUES (?, ?, ?)",
                    (user_low, user_high, now),
                )
                conversation_id = cursor.lastrowid
            else:
                conversation_id = conversation["id"]

            cursor = connection.execute(
                """INSERT INTO messages(conversation_id, sender_id, recipient_id, body, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (conversation_id, sender, recipient, body.strip(), now),
            )
            message_id = cursor.lastrowid
            connection.execute(
                "UPDATE conversations SET last_message_id = ? WHERE id = ?",
                (message_id, conversation_id),
            )
            row = connection.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
        return _message_dict(row)

    def require_participant(self, conversation_id: int, user_id: str) -> None:
        with self._connection() as connection:
            conversation = connection.execute(
                "SELECT user_low, user_high FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
        if conversation is None:
            raise NotFoundError("conversation not found")
        if user_id not in (conversation["user_low"], conversation["user_high"]):
            raise ForbiddenError("you are not a participant in this conversation")

    def message_page(
        self,
        conversation_id: int,
        snapshot_max_id: int | None,
        before_id: int | None,
        limit: int,
    ) -> tuple[list[dict[str, object]], int | None, bool]:
        """Return a newest-first page bounded by an immutable message-id snapshot."""
        with self._connection() as connection:
            if snapshot_max_id is None:
                row = connection.execute(
                    "SELECT MAX(id) AS max_id FROM messages WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                snapshot_max_id = row["max_id"]
            if snapshot_max_id is None:
                return [], None, False

            clauses = ["conversation_id = ?", "id <= ?"]
            params: list[int] = [conversation_id, snapshot_max_id]
            if before_id is not None:
                clauses.append("id < ?")
                params.append(before_id)
            rows = connection.execute(
                f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        messages = [_message_dict(row) for row in rows[:limit]]
        next_before_id = messages[-1]["id"] if has_more else None
        return messages, int(next_before_id) if next_before_id is not None else None, has_more

    def list_conversations(self, user_id: str) -> list[dict[str, object]]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT c.id, c.user_low, c.user_high, c.created_at,
                          m.id AS last_message_id, m.body AS last_message_body,
                          m.created_at AS last_message_at
                   FROM conversations AS c
                   LEFT JOIN messages AS m ON m.id = c.last_message_id
                   WHERE c.user_low = ? OR c.user_high = ?
                   ORDER BY COALESCE(c.last_message_id, 0) DESC, c.id DESC""",
                (user_id, user_id),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "participants": [row["user_low"], row["user_high"]],
                "created_at": row["created_at"],
                "last_message": (
                    None
                    if row["last_message_id"] is None
                    else {
                        "id": row["last_message_id"],
                        "body": row["last_message_body"],
                        "created_at": row["last_message_at"],
                    }
                ),
            }
            for row in rows
        ]
