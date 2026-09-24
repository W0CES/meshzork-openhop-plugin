"""Supervised MeshZork service entrypoint."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import signal
from importlib.resources import files
from pathlib import Path
from typing import Protocol

from .config import ConfigError, Settings
from .game import fit_utf8
from .meshcore_client import IncomingMessage, MeshCoreClient
from .zork import YazmRunner, ZorkStore

logger = logging.getLogger(__name__)
_NUMBERED_PAGE = re.compile(r"(?:^\d+/\d+\s|\s1/\d+\.\.\.$)")


class GameHandler(Protocol):
    def handle(self, sender_id: str, command: str, *, timestamp: int | None = None) -> str | None: ...


class MeshZorkService:
    def __init__(self, settings: Settings, meshcore: MeshCoreClient, game: GameHandler) -> None:
        self.settings = settings
        self.meshcore = meshcore
        self.game = game
        self.stop_event = asyncio.Event()

    async def run(self) -> None:
        self._register_signals()
        notifier = asyncio.create_task(self._queue_notifier())
        try:
            await self.meshcore.run(self.handle_message, self.stop_event)
        finally:
            notifier.cancel()
            await asyncio.gather(notifier, return_exceptions=True)
            await self.meshcore.close()

    async def handle_message(self, message: IncomingMessage) -> None:
        if message.txt_type != 0:
            return
        command = message.text.strip()
        if not command:
            return
        if len(command.encode("utf-8")) > self.settings.max_command_bytes:
            await self.meshcore.send_text(
                message.sender_prefix,
                fit_utf8(
                    "Command too long. Send HELP for the command list.",
                    self.settings.max_reply_bytes,
                ),
            )
            return

        sender_id = message.sender_prefix[:6].hex()
        logger.info(
            "Game command from sender=%s command_sha=%s",
            sender_id,
            hashlib.sha256(command.encode()).hexdigest()[:10],
        )
        response = await asyncio.to_thread(
            self.game.handle,
            sender_id,
            command,
            timestamp=message.timestamp,
        )
        if response is not None:
            if self.settings.reply_settle_seconds:
                await asyncio.sleep(self.settings.reply_settle_seconds)
            sent = await self.meshcore.send_text(
                message.sender_prefix,
                fit_utf8(response, self.settings.max_reply_bytes),
            )
            if sent and _NUMBERED_PAGE.search(response):
                await self._send_followup_pages(message.sender_prefix, sender_id)
        await self._offer_waiting_players()

    async def _send_followup_pages(self, recipient: bytes, sender_id: str) -> None:
        take_pages = getattr(self.game, "take_pending_pages", None)
        requeue_pages = getattr(self.game, "requeue_pending_pages", None)
        if not callable(take_pages):
            return
        pages = await asyncio.to_thread(
            take_pages,
            sender_id,
            self.settings.auto_page_limit - 1,
        )
        for index, page in enumerate(pages):
            await asyncio.sleep(self.settings.page_delay_seconds)
            if await self.meshcore.send_text(recipient, page):
                continue
            logger.warning("Could not send follow-up page to sender=%s", sender_id)
            if callable(requeue_pages):
                await asyncio.to_thread(requeue_pages, sender_id, pages[index:])
            break

    async def _queue_notifier(self) -> None:
        while not self.stop_event.is_set():
            await self._offer_waiting_players()
            try:
                await asyncio.wait_for(
                    self.stop_event.wait(), timeout=self.settings.queue_poll_seconds
                )
            except TimeoutError:
                pass

    async def _offer_waiting_players(self) -> None:
        take_offers = getattr(self.game, "take_queue_offers", None)
        requeue_offer = getattr(self.game, "requeue_offer", None)
        if not callable(take_offers):
            return
        sender_ids = await asyncio.to_thread(take_offers)
        minutes = max(1, self.settings.queue_offer_timeout_seconds // 60)
        notice = (
            f"Your MeshZork turn is ready. Reply within {minutes} minutes or your place "
            "returns to the queue."
        )
        for sender_id in sender_ids:
            try:
                recipient = bytes.fromhex(sender_id)
            except ValueError:
                logger.warning("Ignoring invalid queued sender id=%s", sender_id)
                continue
            if await self.meshcore.send_text(recipient, notice):
                continue
            if callable(requeue_offer):
                await asyncio.to_thread(requeue_offer, sender_id)

    def _register_signals(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop_event.set)
            except NotImplementedError:
                signal.signal(sig, lambda *_: self.stop_event.set())


async def _async_main() -> int:
    settings = Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    meshcore = MeshCoreClient(host=settings.meshcore_host, port=settings.meshcore_port)
    story_path = settings.story_path or Path(
        str(files("meshzork_plugin").joinpath("assets/zork1.z3"))
    )
    runner = YazmRunner(
        story_path,
        settings.database_path.parent / "zork-files",
        seed=settings.random_seed,
    )
    game = ZorkStore(
        settings.database_path,
        runner,
        max_reply_bytes=settings.max_reply_bytes,
        duplicate_ttl_seconds=settings.duplicate_ttl_seconds,
        max_active_players=settings.max_active_players,
        active_player_timeout_seconds=settings.active_player_timeout_seconds,
        busy_notice_ttl_seconds=settings.busy_notice_ttl_seconds,
        save_retention_seconds=settings.save_retention_days * 86400,
        queue_max=settings.queue_max,
        queue_offer_timeout_seconds=settings.queue_offer_timeout_seconds,
    )
    await MeshZorkService(settings, meshcore, game).run()
    return 0


def main() -> int:
    try:
        return asyncio.run(_async_main())
    except ConfigError as exc:
        print(f"Configuration error: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
