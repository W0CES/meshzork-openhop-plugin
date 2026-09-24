from pathlib import Path

import pytest

from meshzork_plugin.config import Settings
from meshzork_plugin.game import GameStore
from meshzork_plugin.meshcore_client import IncomingMessage
from meshzork_plugin.service import MeshZorkService


class FakeMeshCore:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, str]] = []

    async def send_text(self, recipient: bytes, text: str) -> bool:
        self.sent.append((recipient, text))
        return True


class FakePagedGame:
    def handle(self, sender_id: str, command: str, *, timestamp: int | None = None) -> str:
        return "First half 1/2..."

    def take_pending_pages(self, sender_id: str, limit: int) -> list[str]:
        return ["Second half 2/2 END"][:limit]


class FakeQueueGame:
    def __init__(self) -> None:
        self.offers = ["414243444546"]

    def handle(self, sender_id: str, command: str, *, timestamp: int | None = None) -> str:
        return "Game saved. Your player slot is released."

    def take_queue_offers(self) -> list[str]:
        offers, self.offers = self.offers, []
        return offers


def settings(tmp_path: Path) -> Settings:
    return Settings(
        meshcore_host="127.0.0.1",
        meshcore_port=5001,
        database_path=tmp_path / "sessions.sqlite3",
        max_reply_bytes=80,
        max_command_bytes=160,
        duplicate_ttl_seconds=600,
        auto_page_limit=4,
        page_delay_seconds=0.5,
        reply_settle_seconds=0,
        max_active_players=3,
        active_player_timeout_seconds=900,
        busy_notice_ttl_seconds=300,
        queue_max=20,
        queue_offer_timeout_seconds=900,
        queue_poll_seconds=30,
        save_retention_days=30,
        story_path=None,
        random_seed=117,
        log_level="INFO",
    )


@pytest.mark.asyncio
async def test_dm_creates_session_and_sends_one_short_reply(tmp_path) -> None:
    mesh = FakeMeshCore()
    service = MeshZorkService(settings(tmp_path), mesh, GameStore(tmp_path / "sessions.sqlite3"))
    message = IncomingMessage(b"ABCDEF", "look", 123, 0, 1, 4.5)

    await service.handle_message(message)

    assert len(mesh.sent) == 1
    assert mesh.sent[0][0] == b"ABCDEF"
    assert len(mesh.sent[0][1].encode("utf-8")) <= 80


@pytest.mark.asyncio
async def test_non_plain_message_is_ignored(tmp_path) -> None:
    mesh = FakeMeshCore()
    service = MeshZorkService(settings(tmp_path), mesh, GameStore(tmp_path / "sessions.sqlite3"))
    await service.handle_message(IncomingMessage(b"ABCDEF", "look", 1, 1, 0, None))
    assert mesh.sent == []


@pytest.mark.asyncio
async def test_numbered_followup_pages_are_sent_automatically(tmp_path) -> None:
    mesh = FakeMeshCore()
    service = MeshZorkService(settings(tmp_path), mesh, FakePagedGame())

    await service.handle_message(IncomingMessage(b"ABCDEF", "look", 123, 0, 1, 4.5))

    assert mesh.sent == [
        (b"ABCDEF", "First half 1/2..."),
        (b"ABCDEF", "Second half 2/2 END"),
    ]


@pytest.mark.asyncio
async def test_waiting_player_is_notified_when_slot_opens(tmp_path) -> None:
    mesh = FakeMeshCore()
    service = MeshZorkService(settings(tmp_path), mesh, FakeQueueGame())

    await service.handle_message(IncomingMessage(b"123456", "quit", 123, 0, 1, 4.5))

    assert mesh.sent[0][0] == b"123456"
    assert mesh.sent[1][0] == b"ABCDEF"
    assert "turn is ready" in mesh.sent[1][1]
