import re
from html import escape as html_escape, unescape as html_unescape
from typing import TYPE_CHECKING, Callable, Optional

from leaderboard import TASHKENT

if TYPE_CHECKING:
    from database import FinishedReview, SyncTarget, Task

# Telegram's limit applies to the visible text after entity parsing, counted in UTF-16 code units.
MESSAGE_LIMIT = 4096
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
# By then a bounced PR/MR that wasn't re-added was probably closed or replaced, and an approved one merged.
FINISHED_VISIBLE_DAYS = 14
TITLE_LIMIT = 50


def short_title(title: str | None) -> str:
    """Keep one logical line and count characters before escaping Telegram HTML."""
    text = " ".join((title or "").split())
    if len(text) > TITLE_LIMIT:
        return text[:TITLE_LIMIT - 1].rstrip() + "…"
    return text


def title_suffix(title: str | None) -> str:
    text = short_title(title)
    return f" — {html_escape(text)}" if text else ""


def review_link(task_id: str, url: str) -> str:
    return f'<a href="{html_escape(url)}">{html_escape(task_id)}</a>'


def review_request(task_id: str, url: str, assignees: Optional[list[str]] = None, *,
                   reintroduced: bool = False, title: str | None = None) -> str:
    entry = review_link(task_id, url)
    if reintroduced:
        entry = f"🔁 {entry}"
    if assignees:
        entry += " → " + ", ".join(html_escape(assignee) for assignee in assignees)
    return entry + title_suffix(title)


def task_listing(task: "Task", *, reintroduced: bool = False, title: str | None = None) -> str:
    entry = review_request(task.task_id, task.url, task.assignees, reintroduced=reintroduced)
    return f"{entry} (by {html_escape(task.created_by)}){title_suffix(title)}"


def visible_length(message: str) -> int:
    """Length Telegram checks: tags and link targets are not counted, entities count once."""
    return len(html_unescape(HTML_TAG_PATTERN.sub("", message)).encode("utf-16-le")) // 2


def split_messages(blocks: list[str], separator: str = "\n") -> list[str]:
    """Pack blocks into as few messages as fit under Telegram's limit, never splitting a block."""
    messages = []
    for block in blocks:
        if messages and visible_length(messages[-1] + separator + block) <= MESSAGE_LIMIT:
            messages[-1] += separator + block
        else:
            messages.append(block)
    return messages


def cleanup_message(merged: list[tuple["SyncTarget", str | None]], closed: list[tuple["SyncTarget", str | None]],
                    remaining: int) -> str:
    """Fit one update into one Telegram message, summarizing very large batches."""
    lines = ["<b>🧹 Queue updated</b>"]
    for heading, reviews in (("✅ Merged", merged), ("❌ Closed", closed)):
        if reviews:
            lines.append(f"\n<b>{heading}</b>")
            lines.extend(f"• {review_request(review.task_id, review.url, title=title)}" for review, title in reviews)
    footer = f"\n{remaining} {'review' if remaining == 1 else 'reviews'} remaining"
    message = "\n".join([*lines, footer])
    if visible_length(message) > MESSAGE_LIMIT or len(merged) + len(closed) > 90:
        return f"{lines[0]}\n\n✅ Merged ({len(merged)})\n❌ Closed ({len(closed)})\n{footer}"
    return message


def finished_listing(review: "FinishedReview", *, title: str | None = None) -> str:
    if review.outcome == "done":
        verb = "💬 approved with comments" if review.has_comments else "approved"
    else:
        verb = "bounced"
    finished_on = review.completed_at.astimezone(TASHKENT).strftime("%b %d")
    return (f"{review_link(review.task_id, review.url)} — {verb} by "
            f"{html_escape(review.completed_by)} on {finished_on}{title_suffix(title)}")


def grouped_by_chat(items: list, listing: Callable, chat_titles: Optional[dict[int, str]]) -> list[str]:
    """List items, under a line naming each chat when they come from several chats."""
    if chat_titles is None:
        return [listing(item) for item in items]
    blocks = []
    for chat_id in dict.fromkeys(item.chat_id for item in items):
        blocks.append(f"<i>{html_escape(chat_titles.get(chat_id, f'Chat {chat_id}'))}</i>")
        blocks += [listing(item) for item in items if item.chat_id == chat_id]
    return blocks


def my_reviews(assigned: list["Task"], finished: list["FinishedReview"], has_username: bool = True,
               chat_titles: Optional[dict[int, str]] = None, unchecked_chats: int = 0,
               titles: dict[str, str] | None = None) -> list[str]:
    """The !wme reply: reviews waiting on you, then your PRs/MRs to merge, then ones that need changes.

    `chat_titles` names each chat when the reply covers several chats.
    """
    def assigned_entry(task):
        return task_listing(task, title=titles.get(task.url) if titles else None)

    def finished_entry(review):
        return finished_listing(review, title=titles.get(review.url) if titles else None)

    blocks = []
    if assigned:
        blocks.append(f"<b>Assigned to you ({len(assigned)})</b>")
        blocks += grouped_by_chat(assigned, assigned_entry, chat_titles)
    elif has_username:
        blocks.append("No reviews are assigned to you.")
    else:
        blocks.append("Set a Telegram username to see reviews assigned to you. Reviews are assigned by @username.")
    approved = [review for review in finished if review.outcome == "done"]
    if approved:
        blocks.append(f"\n<b>Approved, ready to merge ({len(approved)})</b>")
        blocks += grouped_by_chat(approved, finished_entry, chat_titles)
        if titles is not None:
            blocks.append("<i>Connected reviews clear automatically. You can also send "
                          "<code>!wmerged &lt;PR/MR reference&gt;</code> after merging.</i>")
        else:
            blocks.append("<i>After merging, send <code>!wmerged &lt;PR/MR reference&gt;</code> in its chat.</i>")
    bounced = [review for review in finished if review.outcome == "bounce"]
    if bounced:
        blocks.append(f"\n<b>Your PRs/MRs that need changes ({len(bounced)})</b>")
        blocks += grouped_by_chat(bounced, finished_entry, chat_titles)
        blocks.append("<i>Re-add one with <code>!wadd</code> once it's fixed.</i>")
    if finished:
        blocks.append(f"<i>Approvals and bounces older than {FINISHED_VISIBLE_DAYS} days are hidden. "
                      "Clear them sooner with <code>!wclear &lt;PR/MR references&gt;</code> or <code>!wclear all</code>.</i>")
    if unchecked_chats:
        groups = "1 of your groups" if unchecked_chats == 1 else f"{unchecked_chats} of your groups"
        blocks.append(f"\n⚠️ I couldn't check {groups} right now, so some reviews may be missing. "
                      "Send <code>!wme</code> again later.")
    return split_messages(blocks)
