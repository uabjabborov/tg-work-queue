"""Keep API metadata and automatic cleanup scoped to the bot's verified group."""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import Application

from database import Database, Task
from presentation import FINISHED_VISIBLE_DAYS, cleanup_message, short_title, task_listing
from review_api import ReviewAPI
from review_urls import parse_review_url

logger = logging.getLogger(__name__)


def group_api(bot_data: dict, chat_id: int | None) -> ReviewAPI | None:
    if chat_id is not None and chat_id == bot_data["allowed_group_id"]:
        return bot_data.get("review_api")
    return None


async def review_titles(bot_data: dict, db: Database, chat_id: int, urls: list[str], *,
                        fetch_missing: bool = False) -> dict[str, str] | None:
    """Only !wadd waits for lookups. Lists and reminders read the last successful titles."""
    api = group_api(bot_data, chat_id)
    if not api:
        return None
    keys = {url: parsed[1] for url in urls if (parsed := parse_review_url(url)) and api.endpoint(parsed[1])}
    try:
        cached = db.review_titles(chat_id, set(keys.values()))
        if fetch_missing:
            missing = list(dict.fromkeys(key for key in keys.values() if key not in cached))
            results = await api.fetch_many(missing, timeout=3)
            new = {key: title for key, result in results.items() if (title := short_title(result.title))}
            db.add_review_titles(chat_id, new)
            cached.update(new)
        return {url: cached[key] for url, key in keys.items() if key in cached}
    except sqlite3.Error:
        logger.exception("Could not cache review titles")
        return {}


async def queue_entries(bot_data: dict, db: Database, chat_id: int, tasks: list[Task]) -> list[str]:
    """Shared queue lines for !w and scheduled reminders."""
    urls = [task.url for task in tasks]
    reintroduced = db.get_reintroduced_urls(chat_id, urls)
    titles = await review_titles(bot_data, db, chat_id, urls) or {}
    return [task_listing(task, reintroduced=task.url in reintroduced, title=titles.get(task.url)) for task in tasks]


async def sync_reviews(application: Application, db: Database) -> None:
    """Poll once and announce only removals committed by this cycle."""
    chat_id = application.bot_data["allowed_group_id"]
    api = group_api(application.bot_data, chat_id)
    if not api:
        return
    since = datetime.now(timezone.utc) - timedelta(days=FINISHED_VISIBLE_DAYS)
    targets = db.sync_targets(chat_id, since)
    results = await api.fetch_many(list(targets), timeout=240)
    titles = {key: title for key, result in results.items() if (title := short_title(result.title))}
    # Only a fresh, explicit terminal state can change the queue. Never cache decisions.
    terminal = {key for key, result in results.items() if result.state in ("merged", "closed")}
    removed, remaining = db.apply_review_sync(chat_id, since, targets, titles, terminal)
    if not removed:
        return

    def entries(state: str):
        return [(targets[key], title) for key, title in removed.items() if results[key].state == state]

    try:
        await application.bot.send_message(
            chat_id=chat_id,
            text=cleanup_message(entries("merged"), entries("closed"), remaining),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except TelegramError as error:
        # Telegram may have accepted the message even on a timeout. Don't repeat it.
        logger.warning("Could not confirm queue update in chat %s (%s)", chat_id, type(error).__name__)
