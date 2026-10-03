"""Zork I adapter with per-sender replayable sessions and LoRa paging."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Protocol

import pexpect

from .game import fit_utf8

_INVISIBLE_CHARACTERS = dict.fromkeys(map(ord, "\ufeff\u200b\u200c\u200d\u2060\u00ad"), None)


def normalize_command(text: str) -> str:
    """Normalize phone-entered text without changing the command's meaning."""
    normalized = unicodedata.normalize("NFKC", text).translate(_INVISIBLE_CHARACTERS)
    return " ".join(normalized.split())


class ZorkEngineError(RuntimeError):
    """Raised when the isolated Z-machine interpreter cannot complete a turn."""


class StoryRunner(Protocol):
    def run(self, commands: list[str], sender_id: str) -> str: ...


class YazmRunner:
    """Run a deterministic yazm replay in a bounded child process for one turn."""

    _PROMPT = re.compile(r"(?m)^> ?(?=\r?$)")
    _ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    _STATUS_LINE = re.compile(r"\bScore:\s*-?\d+\s+Moves:\s*\d+\b", re.IGNORECASE)

    def __init__(
        self,
        story_path: Path,
        session_root: Path,
        *,
        seed: int = 117,
        timeout_seconds: int = 15,
    ) -> None:
        self.story_path = story_path
        self.session_root = session_root
        self.seed = seed
        self.timeout_seconds = timeout_seconds

    def run(self, commands: list[str], sender_id: str) -> str:
        session_dir = self.session_root / sender_id
        session_dir.mkdir(parents=True, exist_ok=True)
        args = [
            "-m",
            "meshzork_plugin.yazm_cli",
            "--seed",
            str(self.seed),
            "--session-dir",
            str(session_dir),
            str(self.story_path),
        ]
        child: pexpect.spawn | None = None
        try:
            child = pexpect.spawn(
                sys.executable,
                args=args,
                encoding="utf-8",
                codec_errors="replace",
                timeout=self.timeout_seconds,
                echo=False,
            )
            output = self._read_turn(child)
            for command in commands:
                child.sendline(command)
                output = self._read_turn(child)
        except (OSError, pexpect.ExceptionPexpect) as exc:
            raise ZorkEngineError(f"Z-machine interpreter failed: {exc}") from exc
        finally:
            if child is not None and child.isalive():
                child.close(force=True)
        last_command = commands[-1] if commands else None
        return self._clean(output, command=last_command)

    def _read_turn(self, child: pexpect.spawn) -> str:
        index = child.expect([self._PROMPT, pexpect.EOF, pexpect.TIMEOUT])
        if index == 2:
            raise ZorkEngineError("Z-machine interpreter timed out waiting for the next prompt")
        return child.before or ""

    @classmethod
    def _clean(cls, text: str, *, command: str | None = None) -> str:
        text = cls._ANSI.sub("", text).replace("\r", "")
        lines = [
            line.rstrip()
            for line in text.splitlines()
            if not cls._STATUS_LINE.search(line)
        ]
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        if command:
            normalized_command = normalize_command(command).casefold()
            while lines and normalize_command(lines[0]).casefold() == normalized_command:
                lines.pop(0)
                while lines and not lines[0].strip():
                    lines.pop(0)
        return "\n".join(lines).strip()


class ZorkStore:
    """Persist each player's command history and replay it deterministically."""

    def __init__(
        self,
        database_path: Path | str,
        runner: StoryRunner,
        *,
        max_reply_bytes: int = 145,
        duplicate_ttl_seconds: int = 600,
        max_history_commands: int = 2500,
        max_active_players: int = 3,
        active_player_timeout_seconds: int = 900,
        busy_notice_ttl_seconds: int = 300,
        save_retention_seconds: int = 30 * 86400,
        queue_max: int = 20,
        queue_offer_timeout_seconds: int = 900,
    ) -> None:
        self.database_path = Path(database_path)
        self.runner = runner
        self.max_reply_bytes = max_reply_bytes
        self.duplicate_ttl_seconds = duplicate_ttl_seconds
        self.max_history_commands = max_history_commands
        self.max_active_players = max_active_players
        self.active_player_timeout_seconds = active_player_timeout_seconds
        self.busy_notice_ttl_seconds = busy_notice_ttl_seconds
        self.save_retention_seconds = save_retention_seconds
        self.queue_max = queue_max
        self.queue_offer_timeout_seconds = queue_offer_timeout_seconds
        self._lock = threading.Lock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS zork_sessions (
                    sender_id TEXT PRIMARY KEY,
                    history_json TEXT NOT NULL DEFAULT '[]',
                    pending_json TEXT NOT NULL DEFAULT '[]',
                    last_reply_json TEXT NOT NULL DEFAULT '[]',
                    slot_released INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS processed_messages (
                    dedupe_key TEXT PRIMARY KEY,
                    processed_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS busy_notices (
                    sender_id TEXT PRIMARY KEY,
                    sent_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS player_queue (
                    sender_id TEXT PRIMARY KEY,
                    enqueued_at INTEGER NOT NULL,
                    offer_expires_at INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(zork_sessions)")
            }
            if "last_reply_json" not in columns:
                connection.execute(
                    "ALTER TABLE zork_sessions ADD COLUMN last_reply_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "slot_released" not in columns:
                connection.execute(
                    "ALTER TABLE zork_sessions ADD COLUMN slot_released INTEGER NOT NULL DEFAULT 0"
                )

    def handle(self, sender_id: str, command: str, *, timestamp: int | None = None) -> str | None:
        normalized = normalize_command(command)
        lower = normalized.casefold()
        now = int(time.time())
        digest = hashlib.sha256(lower.encode("utf-8")).hexdigest()[:20]
        dedupe_key = f"{sender_id}:{int(timestamp or 0)}:{digest}"

        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM processed_messages WHERE processed_at < ?",
                (now - self.duplicate_ttl_seconds,),
            )
            connection.execute(
                "DELETE FROM zork_sessions WHERE updated_at < ?",
                (now - self.save_retention_seconds,),
            )
            connection.execute(
                "DELETE FROM busy_notices WHERE sent_at < ?",
                (now - self.save_retention_seconds,),
            )
            connection.execute(
                "DELETE FROM player_queue WHERE enqueued_at < ?",
                (now - self.save_retention_seconds,),
            )
            if not self._claim_active_slot(connection, sender_id, now):
                return self._queue_notice(connection, sender_id, now)
            try:
                connection.execute(
                    "INSERT INTO processed_messages(dedupe_key, processed_at) VALUES (?, ?)",
                    (dedupe_key, now),
                )
            except sqlite3.IntegrityError:
                return None

            history, pending, last_reply = self._load_session(connection, sender_id, now)
            connection.execute(
                "UPDATE zork_sessions SET updated_at=?, slot_released=0 WHERE sender_id=?",
                (now, sender_id),
            )
            connection.execute("DELETE FROM busy_notices WHERE sender_id=?", (sender_id,))
            if lower in {"next", "more"}:
                return self._next_page(connection, sender_id, history, pending, now)
            if lower in {"resend", "repeat reply", "repeat response"}:
                return self._resend(connection, sender_id, history, last_reply, now)
            if lower in {"help", "?"}:
                return fit_utf8(
                    "Send one Zork command per DM. Replies continue automatically; NEXT retrieves "
                    "any remaining text. RESEND repeats the last reply. QUIT saves and releases "
                    "your turn. RESET starts over. SAVE is automatic.",
                    self.max_reply_bytes,
                )
            if lower in {"save", "restore"}:
                return "Your game is saved automatically after every accepted command."
            if lower == "quit":
                connection.execute(
                    "UPDATE zork_sessions SET pending_json='[]', slot_released=1, updated_at=? "
                    "WHERE sender_id=?",
                    (now, sender_id),
                )
                return "Game saved. Your player slot is released. Send a command to play again."
            if lower in {"restart", "reset", "new", "/reset", "/new"}:
                history = []
                try:
                    output = self.runner.run(history, sender_id)
                except ZorkEngineError:
                    return "The Zork engine is unavailable. Your previous game is still saved."
                return self._save_response(connection, sender_id, history, output, now)
            if lower.startswith("\\"):
                return "Interpreter control commands are disabled. Send HELP for MeshZork commands."
            if len(history) >= self.max_history_commands:
                return "This game reached its command limit. Send RESET to start a new game."

            candidate = [*history, normalized]
            try:
                output = self.runner.run(candidate, sender_id)
            except ZorkEngineError:
                return "The Zork engine had a problem. Your previous turn is still saved; try again."
            return self._save_response(connection, sender_id, candidate, output, now)

    def _claim_active_slot(
        self, connection: sqlite3.Connection, sender_id: str, now: int
    ) -> bool:
        cutoff = now - self.active_player_timeout_seconds
        connection.execute(
            "UPDATE player_queue SET offer_expires_at=0, enqueued_at=? "
            "WHERE offer_expires_at>0 AND offer_expires_at<=?",
            (now, now),
        )
        row = connection.execute(
            "SELECT updated_at, slot_released FROM zork_sessions WHERE sender_id=?",
            (sender_id,),
        ).fetchone()
        if (
            row is not None
            and not int(row["slot_released"])
            and int(row["updated_at"]) >= cutoff
        ):
            connection.execute("DELETE FROM player_queue WHERE sender_id=?", (sender_id,))
            return True
        active_count = connection.execute(
            "SELECT COUNT(*) FROM zork_sessions WHERE updated_at>=? AND slot_released=0",
            (cutoff,),
        ).fetchone()[0]
        offered_count = connection.execute(
            "SELECT COUNT(*) FROM player_queue WHERE offer_expires_at>?",
            (now,),
        ).fetchone()[0]
        queue_row = connection.execute(
            "SELECT offer_expires_at FROM player_queue WHERE sender_id=?",
            (sender_id,),
        ).fetchone()
        capacity = int(active_count) + int(offered_count) < self.max_active_players
        if queue_row is not None and int(queue_row["offer_expires_at"]) > now:
            connection.execute("DELETE FROM player_queue WHERE sender_id=?", (sender_id,))
            self._activate_session(connection, sender_id)
            return True
        first_waiting = connection.execute(
            "SELECT sender_id FROM player_queue WHERE offer_expires_at=0 "
            "ORDER BY enqueued_at, sender_id LIMIT 1"
        ).fetchone()
        may_claim = first_waiting is None or first_waiting["sender_id"] == sender_id
        if capacity and may_claim:
            connection.execute("DELETE FROM player_queue WHERE sender_id=?", (sender_id,))
            self._activate_session(connection, sender_id)
            return True
        return False

    @staticmethod
    def _activate_session(connection: sqlite3.Connection, sender_id: str) -> None:
        connection.execute(
            "UPDATE zork_sessions SET slot_released=0 WHERE sender_id=?", (sender_id,)
        )

    def _queue_notice(
        self, connection: sqlite3.Connection, sender_id: str, now: int
    ) -> str | None:
        queued = connection.execute(
            "SELECT 1 FROM player_queue WHERE sender_id=?", (sender_id,)
        ).fetchone()
        if queued is None:
            queue_size = int(connection.execute("SELECT COUNT(*) FROM player_queue").fetchone()[0])
            if self.queue_max <= 0 or queue_size >= self.queue_max:
                return self._busy_notice(connection, sender_id, now, queue_full=True)
            connection.execute(
                "INSERT INTO player_queue(sender_id, enqueued_at) VALUES (?, ?)",
                (sender_id, now),
            )
        position = int(
            connection.execute(
                "SELECT COUNT(*) FROM player_queue WHERE (enqueued_at, sender_id) <= "
                "(SELECT enqueued_at, sender_id FROM player_queue WHERE sender_id=?)",
                (sender_id,),
            ).fetchone()[0]
        )
        return self._busy_notice(connection, sender_id, now, position=position)

    def _busy_notice(
        self,
        connection: sqlite3.Connection,
        sender_id: str,
        now: int,
        *,
        position: int | None = None,
        queue_full: bool = False,
    ) -> str | None:
        row = connection.execute(
            "SELECT sent_at FROM busy_notices WHERE sender_id=?",
            (sender_id,),
        ).fetchone()
        if row is not None and int(row["sent_at"]) >= now - self.busy_notice_ttl_seconds:
            return None
        connection.execute(
            "INSERT INTO busy_notices(sender_id, sent_at) VALUES (?, ?) "
            "ON CONFLICT(sender_id) DO UPDATE SET sent_at=excluded.sent_at",
            (sender_id, now),
        )
        if queue_full:
            return "MeshZork and its waiting queue are full. Try again later; your save is safe."
        return (
            f"MeshZork is full. You are #{position} in the queue. I will DM when a slot "
            "opens; your saved game is safe."
        )

    def _load_session(
        self, connection: sqlite3.Connection, sender_id: str, now: int
    ) -> tuple[list[str], list[str], list[str]]:
        row = connection.execute(
            "SELECT history_json, pending_json, last_reply_json FROM zork_sessions WHERE sender_id=?",
            (sender_id,),
        ).fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO zork_sessions(sender_id, history_json, pending_json, "
                "last_reply_json, slot_released, updated_at) VALUES (?, '[]', '[]', '[]', 0, ?)",
                (sender_id, now),
            )
            return [], [], []
        return (
            json.loads(row["history_json"]),
            json.loads(row["pending_json"]),
            json.loads(row["last_reply_json"]),
        )

    def _save_response(
        self,
        connection: sqlite3.Connection,
        sender_id: str,
        history: list[str],
        output: str,
        now: int,
    ) -> str:
        pages = paginate_text(output or "The game produced no text. Try LOOK.", self.max_reply_bytes)
        connection.execute(
            "UPDATE zork_sessions SET history_json=?, pending_json=?, last_reply_json=?, "
            "slot_released=0, updated_at=? WHERE sender_id=?",
            (json.dumps(history), json.dumps(pages[1:]), json.dumps(pages), now, sender_id),
        )
        return pages[0]

    def _resend(
        self,
        connection: sqlite3.Connection,
        sender_id: str,
        history: list[str],
        last_reply: list[str],
        now: int,
    ) -> str:
        if not last_reply:
            return "There is no previous reply to resend. Send LOOK or another game command."
        connection.execute(
            "UPDATE zork_sessions SET history_json=?, pending_json=?, updated_at=? WHERE sender_id=?",
            (json.dumps(history), json.dumps(last_reply[1:]), now, sender_id),
        )
        return last_reply[0]

    def _next_page(
        self,
        connection: sqlite3.Connection,
        sender_id: str,
        history: list[str],
        pending: list[str],
        now: int,
    ) -> str:
        if not pending:
            return "No more text is waiting. Send LOOK or another game command."
        page = pending.pop(0)
        connection.execute(
            "UPDATE zork_sessions SET history_json=?, pending_json=?, updated_at=? WHERE sender_id=?",
            (json.dumps(history), json.dumps(pending), now, sender_id),
        )
        return page

    def take_pending_pages(self, sender_id: str, limit: int) -> list[str]:
        """Atomically reserve pending pages for automatic radio delivery."""
        if limit <= 0:
            return []
        now = int(time.time())
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT pending_json FROM zork_sessions WHERE sender_id=?",
                (sender_id,),
            ).fetchone()
            if row is None:
                return []
            pending = json.loads(row["pending_json"])
            selected = pending[:limit]
            connection.execute(
                "UPDATE zork_sessions SET pending_json=?, updated_at=? WHERE sender_id=?",
                (json.dumps(pending[limit:]), now, sender_id),
            )
            return selected

    def requeue_pending_pages(self, sender_id: str, pages: list[str]) -> None:
        """Put unsent automatic pages back so the player can request NEXT."""
        if not pages:
            return
        now = int(time.time())
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT pending_json FROM zork_sessions WHERE sender_id=?",
                (sender_id,),
            ).fetchone()
            if row is None:
                return
            pending = json.loads(row["pending_json"])
            connection.execute(
                "UPDATE zork_sessions SET pending_json=?, updated_at=? WHERE sender_id=?",
                (json.dumps([*pages, *pending]), now, sender_id),
            )

    def take_queue_offers(self) -> list[str]:
        """Reserve available player slots for the oldest waiting players."""
        now = int(time.time())
        cutoff = now - self.active_player_timeout_seconds
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE player_queue SET offer_expires_at=0, enqueued_at=? "
                "WHERE offer_expires_at>0 AND offer_expires_at<=?",
                (now, now),
            )
            active = int(
                connection.execute(
                    "SELECT COUNT(*) FROM zork_sessions WHERE updated_at>=? AND slot_released=0",
                    (cutoff,),
                ).fetchone()[0]
            )
            offered = int(
                connection.execute(
                    "SELECT COUNT(*) FROM player_queue WHERE offer_expires_at>?", (now,)
                ).fetchone()[0]
            )
            available = max(0, self.max_active_players - active - offered)
            rows = connection.execute(
                "SELECT sender_id FROM player_queue WHERE offer_expires_at=0 "
                "ORDER BY enqueued_at, sender_id LIMIT ?",
                (available,),
            ).fetchall()
            recipients = [str(row["sender_id"]) for row in rows]
            for sender_id in recipients:
                connection.execute(
                    "UPDATE player_queue SET offer_expires_at=? WHERE sender_id=?",
                    (now + self.queue_offer_timeout_seconds, sender_id),
                )
            return recipients

    def requeue_offer(self, sender_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE player_queue SET offer_expires_at=0 WHERE sender_id=?", (sender_id,)
            )


def paginate_text(text: str, max_bytes: int) -> list[str]:
    """Split output into numbered UTF-8-safe radio packets."""
    compact = " ".join(text.replace("\t", " ").split())
    if len(compact.encode("utf-8")) <= max_bytes:
        return [compact]

    body_budget = max(20, max_bytes - 18)
    words = compact.split(" ")
    bodies: list[str] = []
    current = ""
    for word in words:
        candidate = word if not current else f"{current} {word}"
        if len(candidate.encode("utf-8")) <= body_budget:
            current = candidate
            continue
        if current:
            bodies.append(current)
        current = fit_utf8(word, body_budget)
    if current:
        bodies.append(current)

    total = len(bodies)
    return [
        fit_utf8(
            f"{body} {index}/{total}" + ("..." if index < total else " END"),
            max_bytes,
        )
        for index, body in enumerate(bodies, start=1)
    ]
