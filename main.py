from __future__ import annotations

import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from bot.client import create_bot
from config import load_settings
from db.database import Database


def _setup_logging(log_level: str) -> logging.Logger:
    configured_level = getattr(logging, log_level, logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    root = logging.getLogger()
    # Root at DEBUG so handlers can decide; console gets everything for live diagnosis.
    root.setLevel(logging.DEBUG)
    logging.captureWarnings(True)

    # Avoid duplicate handlers on repeated setup/import edge cases.
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers):
        console = logging.StreamHandler(sys.stdout)
        console.setLevel(logging.DEBUG)
        console.setFormatter(fmt)
        root.addHandler(console)

    log_path = Path(__file__).resolve().parent / "bot.log"
    log_path.touch(exist_ok=True)
    if not any(isinstance(h, RotatingFileHandler) and getattr(h, "baseFilename", "") == str(log_path) for h in root.handlers):
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)

    # Tame extremely noisy third-party debug loggers while keeping errors/warnings visible.
    for noisy in ("discord.http", "discord.gateway", "discord.client", "aiosqlite"):
        logging.getLogger(noisy).setLevel(max(configured_level, logging.INFO))

    def _handle_exception(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logging.getLogger("football-bot").critical("Unhandled exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = _handle_exception

    logger = logging.getLogger("football-bot")
    logger.info(
        "Logging initialized (configured=%s, console=DEBUG, file=DEBUG, file_path=%s)",
        logging.getLevelName(configured_level),
        log_path,
    )
    return logger


async def main() -> None:
    settings = load_settings()
    logger = _setup_logging(settings.log_level)

    db = Database(settings.database_path)
    await db.connect()
    await db.initialize()

    loop = asyncio.get_running_loop()

    def _asyncio_exception_handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        if exc is not None:
            logger.error("Unhandled asyncio exception: %s", context.get("message", ""), exc_info=exc)
        else:
            logger.error("Unhandled asyncio error: %s", context)

    loop.set_exception_handler(_asyncio_exception_handler)

    bot = create_bot(settings=settings, db=db)
    if not settings.has_discord_token:
        logger.error("DISCORD_BOT_TOKEN is missing or placeholder. Set it in .env or hosting environment variables.")
        logger.info("Database initialized. Core modules can be imported and tests can run without a Discord token.")
        await db.close()
        return

    async with bot:
        await bot.start(settings.discord_bot_token)


if __name__ == "__main__":
    asyncio.run(main())
