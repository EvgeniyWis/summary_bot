"""SQLite storage: chats with their digest settings, and collected messages."""
import sqlite3
import time
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id       INTEGER PRIMARY KEY,
    title         TEXT NOT NULL DEFAULT '',
    username      TEXT,
    enabled       INTEGER NOT NULL DEFAULT 0,
    post_time     TEXT NOT NULL DEFAULT '08:00',
    tz            TEXT NOT NULL DEFAULT 'Europe/Moscow',
    hours         INTEGER NOT NULL DEFAULT 24,
    max_topics    INTEGER NOT NULL DEFAULT 6,
    min_messages  INTEGER NOT NULL DEFAULT 10,
    last_run_date TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    date       INTEGER NOT NULL,
    author     TEXT NOT NULL,
    text       TEXT NOT NULL,
    reply_to   INTEGER,
    reactions  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS messages_by_date ON messages (chat_id, date);
CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Settings an admin may change, with their column type.
SETTINGS = {"enabled": int, "post_time": str, "tz": str, "hours": int,
            "max_topics": int, "min_messages": int, "last_run_date": str}


@dataclass
class Chat:
    chat_id: int
    title: str
    username: str | None
    enabled: int
    post_time: str
    tz: str
    hours: int
    max_topics: int
    min_messages: int
    last_run_date: str | None


@dataclass
class Message:
    message_id: int
    date: int
    author: str
    text: str
    reply_to: int | None
    reactions: int
    image_id: str | None = None  # Telegram file_id of an attached photo


class Store:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        # Migration: databases created before image analysis lack this column.
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(messages)")}
        if "image_id" not in cols:
            self.conn.execute("ALTER TABLE messages ADD COLUMN image_id TEXT")
        self.conn.commit()

    # --- state -----------------------------------------------------------
    def get_state(self, key, default=None):
        row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key, value):
        with self.conn:
            if value is None:
                self.conn.execute("DELETE FROM state WHERE key=?", (key,))
            else:
                self.conn.execute(
                    "INSERT INTO state(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )

    # --- chats -----------------------------------------------------------
    def upsert_chat(self, chat_id, title, username):
        """Insert a chat or refresh its title. Returns True if it is new."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO chats(chat_id, title, username) VALUES(?, ?, ?) "
                "ON CONFLICT(chat_id) DO NOTHING",
                (chat_id, title, username),
            )
            if cur.rowcount:
                return True
            self.conn.execute(
                "UPDATE chats SET title=COALESCE(NULLIF(?, ''), title), username=? "
                "WHERE chat_id=?",
                (title, username, chat_id),
            )
            return False

    def chat(self, chat_id):
        row = self.conn.execute(
            "SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
        return Chat(*row) if row else None

    def chats(self, enabled_only=False):
        sql = "SELECT * FROM chats"
        if enabled_only:
            sql += " WHERE enabled=1"
        return [Chat(*r) for r in self.conn.execute(sql + " ORDER BY title")]

    def update_chat(self, chat_id, **fields):
        for name in fields:
            if name not in SETTINGS:
                raise ValueError(name)
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.conn:
            self.conn.execute(
                f"UPDATE chats SET {cols} WHERE chat_id=?", (*fields.values(), chat_id))

    # --- messages --------------------------------------------------------
    def add_message(self, chat_id, message_id, date, author, text, reply_to, image_id=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO messages(chat_id, message_id, date, author, text, reply_to, image_id) "
                "VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, message_id) "
                "DO UPDATE SET text=excluded.text, image_id=COALESCE(excluded.image_id, image_id)",
                (chat_id, message_id, date, author, text, reply_to, image_id),
            )

    def set_reactions(self, chat_id, message_id, total):
        with self.conn:
            self.conn.execute(
                "UPDATE messages SET reactions=? WHERE chat_id=? AND message_id=?",
                (total, chat_id, message_id),
            )

    def add_reactions(self, chat_id, message_id, delta):
        with self.conn:
            self.conn.execute(
                "UPDATE messages SET reactions=MAX(0, reactions+?) "
                "WHERE chat_id=? AND message_id=?",
                (delta, chat_id, message_id),
            )

    def migrate_chat(self, old_id, new_id):
        """Group -> supergroup: keep the settings under the new id. Old messages
        are dropped, their ids do not exist in the supergroup."""
        with self.conn:
            self.conn.execute("DELETE FROM chats WHERE chat_id=?", (new_id,))
            self.conn.execute("UPDATE chats SET chat_id=? WHERE chat_id=?", (new_id, old_id))
            self.conn.execute("DELETE FROM messages WHERE chat_id=?", (old_id,))

    def messages_since(self, chat_id, since_ts):
        rows = self.conn.execute(
            "SELECT message_id, date, author, text, reply_to, reactions, image_id FROM messages "
            "WHERE chat_id=? AND date>=? ORDER BY message_id",
            (chat_id, since_ts),
        )
        return [Message(*r) for r in rows]

    def prune(self, keep_days=8):
        with self.conn:
            self.conn.execute(
                "DELETE FROM messages WHERE date<?", (int(time.time()) - keep_days * 86400,))
