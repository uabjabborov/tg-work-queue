import os
import sqlite3
from typing import Optional
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from review_urls import ReviewIdentity, parse_review_url

# Use /app/data in Docker, current directory otherwise
DATA_DIR = os.environ.get("DATA_DIR", ".")
DB_PATH = os.path.join(DATA_DIR, "workqueue.db")


def utc_timestamp(now: Optional[datetime] = None) -> str:
    """Use one sortable, timezone-aware UTC representation for new records."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("A timezone-aware datetime is required")
    return now.astimezone(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class Task:
    id: int
    chat_id: int
    seq_num: int
    task_id: str
    url: str
    assignees: list[str]
    created_by: str
    created_at: datetime
    created_by_id: Optional[int] = None


@dataclass
class ReviewActivity:
    chat_id: int
    review_identity: Optional[ReviewIdentity]
    outcome: str
    created_by: str
    created_by_id: Optional[int]
    completed_by: str
    completed_by_id: Optional[int]
    completed_at: datetime
    has_comments: bool = False


@dataclass
class FinishedReview:
    """A review that left the queue as approved (done) or bounced and now waits on its submitter."""
    activity_id: int
    chat_id: int
    task_id: str
    url: str
    outcome: str
    completed_by: str
    completed_at: datetime
    has_comments: bool = False


@dataclass
class SyncTarget:
    """The queue entries and latest personal entry for one PR/MR at lookup time."""
    task_id: str
    url: str
    queue_ids: list[int] = field(default_factory=list)
    activity_id: int | None = None


@dataclass
class LeaderboardSettings:
    chat_id: int
    enabled: bool
    enabled_since: datetime


@dataclass
class Reminder:
    chat_id: int
    cron_expression: str
    enabled: bool
    created_at: datetime
    updated_at: datetime


class Database:
    def __init__(self, db_path: str = DB_PATH, now: Optional[datetime] = None):
        self.db_path = db_path
        # Ensure data directory exists
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init_db(now)

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self, now: Optional[datetime] = None) -> None:
        with self._get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    seq_num INTEGER NOT NULL,
                    task_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    assigned_to TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_by_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, task_id),
                    UNIQUE(chat_id, seq_num)
                )
            """)
            # Existing queue entries keep their saved names and a NULL user ID.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            if "created_by_id" not in columns:
                conn.execute("ALTER TABLE tasks ADD COLUMN created_by_id INTEGER")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS task_assignees (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    assignee TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                    UNIQUE(task_id, assignee)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS seq_counters (
                    chat_id INTEGER PRIMARY KEY,
                    next_num INTEGER DEFAULT 1
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS reminders (
                    chat_id INTEGER PRIMARY KEY,
                    cron_expression TEXT NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS review_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    queue_task_id INTEGER NOT NULL UNIQUE,
                    chat_id INTEGER NOT NULL,
                    task_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    review_host TEXT,
                    review_project TEXT,
                    review_number TEXT,
                    outcome TEXT NOT NULL CHECK(outcome IN ('done', 'bounce')),
                    created_by TEXT NOT NULL,
                    created_by_id INTEGER,
                    completed_by TEXT NOT NULL,
                    completed_by_id INTEGER,
                    completed_at TEXT NOT NULL,
                    has_comments BOOLEAN NOT NULL DEFAULT 0
                )
            """)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(review_activity)")}
            if "has_comments" not in columns:
                conn.execute("ALTER TABLE review_activity ADD COLUMN has_comments BOOLEAN NOT NULL DEFAULT 0")
            conn.execute("""
                CREATE INDEX IF NOT EXISTS review_activity_chat_time
                ON review_activity (chat_id, completed_at)
            """)
            # Lets !wme find each review's latest outcome without scanning a chat's whole history.
            conn.execute("""
                CREATE INDEX IF NOT EXISTS review_activity_identity
                ON review_activity (chat_id, review_host, review_project, review_number, completed_at)
            """)
            # Approved reviews their submitters have merged; kept apart from review_activity,
            # which the leaderboard scores.
            has_merged_reviews = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'merged_reviews'"
            ).fetchone() is not None
            conn.execute("""
                CREATE TABLE IF NOT EXISTS merged_reviews (
                    activity_id INTEGER PRIMARY KEY REFERENCES review_activity(id),
                    merged_by TEXT NOT NULL,
                    merged_by_id INTEGER,
                    merged_at TEXT NOT NULL
                )
            """)
            if not has_merged_reviews:
                # Approvals from before merges were tracked were most likely merged long ago.
                conn.execute("""
                    INSERT OR IGNORE INTO merged_reviews (activity_id, merged_by, merged_at)
                    SELECT id, 'Unknown', ? FROM review_activity WHERE outcome = 'done'
                """, (utc_timestamp(now),))
            # Approved or bounced reviews their submitters cleared from !wme.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cleared_reviews (
                    activity_id INTEGER PRIMARY KEY REFERENCES review_activity(id),
                    cleared_by TEXT NOT NULL,
                    cleared_by_id INTEGER,
                    cleared_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS review_titles (
                    chat_id INTEGER NOT NULL,
                    review_host TEXT NOT NULL,
                    review_project TEXT NOT NULL,
                    review_number TEXT NOT NULL,
                    title TEXT NOT NULL,
                    PRIMARY KEY (chat_id, review_host, review_project, review_number)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS leaderboard_users (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    seen_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, user_id, name)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS leaderboard_settings (
                    chat_id INTEGER PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT 1,
                    enabled_since TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS leaderboard_deliveries (
                    chat_id INTEGER NOT NULL,
                    week_start TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, week_start)
                )
            """)
            timestamp = utc_timestamp(now)
            conn.execute("""
                INSERT OR IGNORE INTO leaderboard_settings
                    (chat_id, enabled, enabled_since, created_at, updated_at)
                SELECT chat_id, 1, ?, ?, ? FROM (
                    SELECT chat_id FROM seq_counters
                    UNION SELECT chat_id FROM tasks
                    UNION SELECT chat_id FROM reminders
                )
            """, (timestamp, timestamp, timestamp))

            # Migrate existing assigned_to data to task_assignees table
            self._migrate_assignees(conn)

    def _get_next_seq_num(self, conn: sqlite3.Connection, chat_id: int) -> int:
        cursor = conn.execute(
            "SELECT next_num FROM seq_counters WHERE chat_id = ?",
            (chat_id,)
        )
        row = cursor.fetchone()
        
        if row is None:
            conn.execute(
                "INSERT INTO seq_counters (chat_id, next_num) VALUES (?, 2)",
                (chat_id,)
            )
            return 1
        else:
            next_num = row["next_num"]
            conn.execute(
                "UPDATE seq_counters SET next_num = ? WHERE chat_id = ?",
                (next_num + 1, chat_id)
            )
            return next_num

    def _migrate_assignees(self, conn: sqlite3.Connection) -> None:
        """Migrate existing assigned_to data to task_assignees table."""
        # Check if migration is needed (task_assignees is empty)
        cursor = conn.execute("SELECT COUNT(*) as count FROM task_assignees")
        if cursor.fetchone()["count"] > 0:
            return  # Already migrated
        
        # Get all tasks with assignees
        cursor = conn.execute("""
            SELECT id, assigned_to FROM tasks 
            WHERE assigned_to != 'unassigned' AND assigned_to != ''
        """)
        
        for row in cursor.fetchall():
            task_id = row["id"]
            assigned_to = row["assigned_to"]
            
            # Insert into task_assignees table
            try:
                conn.execute(
                    "INSERT INTO task_assignees (task_id, assignee) VALUES (?, ?)",
                    (task_id, assigned_to)
                )
            except sqlite3.IntegrityError:
                pass  # Skip duplicates
        
    def _get_task_assignees(self, conn: sqlite3.Connection, task_id: int) -> list[str]:
        """Get all assignees for a task."""
        cursor = conn.execute(
            "SELECT assignee FROM task_assignees WHERE task_id = ? ORDER BY assignee",
            (task_id,)
        )
        return [row["assignee"] for row in cursor.fetchall()]

    def _set_task_assignees(self, conn: sqlite3.Connection, task_id: int, assignees: list[str]) -> None:
        """Replace all assignees for a task."""
        # Delete existing assignees
        conn.execute("DELETE FROM task_assignees WHERE task_id = ?", (task_id,))
        
        # Insert new assignees
        for assignee in assignees:
            if assignee:  # Skip empty strings
                try:
                    conn.execute(
                        "INSERT INTO task_assignees (task_id, assignee) VALUES (?, ?)",
                        (task_id, assignee)
                    )
                except sqlite3.IntegrityError:
                    pass  # Skip duplicates

    def _record_user(self, conn: sqlite3.Connection, chat_id: int, user_id: Optional[int], name: str, timestamp: str) -> None:
        if user_id is not None:
            conn.execute("""
                INSERT INTO leaderboard_users (chat_id, user_id, name, seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id, name) DO UPDATE SET seen_at = excluded.seen_at
            """, (chat_id, user_id, name, timestamp))

    def _enroll_leaderboard(self, conn: sqlite3.Connection, chat_id: int, timestamp: str) -> None:
        conn.execute("""
            INSERT OR IGNORE INTO leaderboard_settings
                (chat_id, enabled, enabled_since, created_at, updated_at)
            VALUES (?, 1, ?, ?, ?)
        """, (chat_id, timestamp, timestamp, timestamp))

    def add_task(self, chat_id: int, task_id: str, url: str, assignees: list[str], created_by: str,
                 created_by_id: Optional[int] = None, now: Optional[datetime] = None) -> Optional[int]:
        """Add a task. Returns sequence number if added, None if already exists."""
        try:
            with self._get_connection() as conn:
                seq_num = self._get_next_seq_num(conn, chat_id)
                # Keep assigned_to for backward compatibility (use first assignee or 'unassigned')
                assigned_to = assignees[0] if assignees else "unassigned"
                timestamp = utc_timestamp(now)
                
                cursor = conn.execute(
                    """
                    INSERT INTO tasks (chat_id, seq_num, task_id, url, assigned_to, created_by, created_by_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (chat_id, seq_num, task_id, url, assigned_to, created_by, created_by_id, timestamp)
                )
                
                # Get the inserted task id and add assignees
                task_db_id = cursor.lastrowid
                self._set_task_assignees(conn, task_db_id, assignees)
                self._record_user(conn, chat_id, created_by_id, created_by, timestamp)
                self._enroll_leaderboard(conn, chat_id, timestamp)
                
                conn.commit()
                return seq_num
        except sqlite3.IntegrityError:
            return None

    def get_tasks(self, chat_id: int) -> list[Task]:
        """Get all tasks for a chat, ordered by sequence number."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT *
                FROM tasks
                WHERE chat_id = ?
                ORDER BY seq_num ASC
                """,
                (chat_id,)
            )
            return [self._row_to_task(conn, row) for row in cursor.fetchall()]

    def has_tasks(self, chat_id: int) -> bool:
        """Whether this chat's queue has any review, without loading the queue and its assignees."""
        with self._get_connection() as conn:
            return conn.execute("SELECT EXISTS(SELECT 1 FROM tasks WHERE chat_id = ?)", (chat_id,)).fetchone()[0] == 1

    def get_tasks_assigned_to(self, assignee: str, chat_id: Optional[int] = None) -> list[Task]:
        """Get tasks assigned to a @username, ignoring case, in one chat or across all chats."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT tasks.*
                FROM tasks
                WHERE (? IS NULL OR chat_id = ?)
                  AND EXISTS (
                      SELECT 1 FROM task_assignees
                      WHERE task_assignees.task_id = tasks.id AND LOWER(assignee) = LOWER(?)
                  )
                ORDER BY chat_id, seq_num ASC
                """,
                (chat_id, chat_id, assignee)
            )
            return [self._row_to_task(conn, row) for row in cursor.fetchall()]

    @staticmethod
    def _finished_rows(conn: sqlite3.Connection, since: datetime, chat_id: int | None,
                       submitter: tuple[int | None, str | None] | None = None) -> list[sqlite3.Row]:
        """Latest uncleared outcomes, including those temporarily hidden by a re-add."""
        user_id, name = submitter or (None, None)
        return conn.execute("""
            SELECT * FROM review_activity AS activity
            WHERE review_host IS NOT NULL AND completed_at >= ?
              AND (? IS NULL OR chat_id = ?)
              AND (? OR created_by_id = ? OR (created_by_id IS NULL AND LOWER(created_by) = LOWER(?)))
              AND id NOT IN (SELECT activity_id FROM cleared_reviews)
              AND (outcome = 'bounce' OR (
                  (completed_by_id IS NULL OR created_by_id IS NULL OR completed_by_id != created_by_id)
                  AND id NOT IN (SELECT activity_id FROM merged_reviews)
              ))
              AND NOT EXISTS (
                  SELECT 1 FROM review_activity AS later
                  WHERE later.chat_id = activity.chat_id
                    AND later.review_host = activity.review_host
                    AND later.review_project = activity.review_project
                    AND later.review_number = activity.review_number
                    AND (later.completed_at > activity.completed_at
                         OR (later.completed_at = activity.completed_at AND later.id > activity.id))
              )
            ORDER BY chat_id, completed_at, id
        """, (utc_timestamp(since), chat_id, chat_id, submitter is None, user_id, name)).fetchall()

    def get_finished_reviews(self, user_id: Optional[int], name: Optional[str], since: datetime,
                             chat_id: Optional[int] = None) -> list[FinishedReview]:
        """Reviews this user submitted that are waiting on them: approved and not yet marked merged,
        or bounced, and not cleared. Only each review's latest outcome after `since` counts, and reviews
        that were queued again are left out. Approvals the user gave their own review are skipped.

        Submitters are matched by user ID; entries saved before IDs were recorded match by name.
        """
        with self._get_connection() as conn:
            rows = self._finished_rows(conn, since, chat_id, (user_id, name))
            if not rows:
                return []
            # Queue entries only store URLs, so compare identities in Python, for the affected chats only.
            chat_ids = sorted({row["chat_id"] for row in rows})
            queued = {
                (task["chat_id"], parsed[1])
                for task in conn.execute(
                    f"SELECT chat_id, url FROM tasks WHERE chat_id IN ({', '.join('?' * len(chat_ids))})", chat_ids
                )
                if (parsed := parse_review_url(task["url"]))
            }
            return [
                FinishedReview(row["id"], row["chat_id"], row["task_id"], row["url"], row["outcome"],
                               row["completed_by"], datetime.fromisoformat(row["completed_at"]),
                               has_comments=bool(row["has_comments"]))
                for row in rows
                if (row["chat_id"], (row["review_host"], row["review_project"], row["review_number"])) not in queued
            ]

    def review_titles(self, chat_id: int, identities: set[ReviewIdentity]) -> dict[ReviewIdentity, str]:
        if not identities:
            return {}
        with self._get_connection() as conn:
            values = ", ".join(["(?, ?, ?)"] * len(identities))
            rows = conn.execute(f"""
                SELECT review_host, review_project, review_number, title FROM review_titles
                WHERE chat_id = ? AND (review_host, review_project, review_number) IN (VALUES {values})
            """, (chat_id, *(part for key in identities for part in key)))
            return {(row[0], row[1], row[2]): row["title"] for row in rows}

    def add_review_titles(self, chat_id: int, titles: dict[ReviewIdentity, str]) -> None:
        """Fill cache misses on !wadd without overwriting a concurrent refresh."""
        if not titles:
            return
        with self._get_connection() as conn:
            conn.executemany("""
                INSERT OR IGNORE INTO review_titles (chat_id, review_host, review_project, review_number, title)
                VALUES (?, ?, ?, ?, ?)
            """, [(chat_id, *key, title) for key, title in titles.items()])

    def sync_targets(self, chat_id: int, since: datetime) -> dict[ReviewIdentity, SyncTarget]:
        with self._get_connection() as conn:
            conn.execute("BEGIN")
            return self._sync_targets(conn, chat_id, since)

    def _sync_targets(self, conn: sqlite3.Connection, chat_id: int, since: datetime) -> dict[ReviewIdentity, SyncTarget]:
        targets = {}
        for row in conn.execute("SELECT id, task_id, url FROM tasks WHERE chat_id = ? ORDER BY seq_num", (chat_id,)):
            if parsed := parse_review_url(row["url"]):
                target = targets.setdefault(parsed[1], SyncTarget(row["task_id"], row["url"]))
                target.queue_ids.append(row["id"])
        for row in self._finished_rows(conn, since, chat_id):
            key = row["review_host"], row["review_project"], row["review_number"]
            target = targets.setdefault(key, SyncTarget(row["task_id"], row["url"]))
            target.activity_id = row["id"]
        return targets

    def apply_review_sync(self, chat_id: int, since: datetime, targets: dict[ReviewIdentity, SyncTarget],
                          titles: dict[ReviewIdentity, str], terminal: set[ReviewIdentity]
                          ) -> tuple[dict[ReviewIdentity, str | None], int]:
        """Refresh titles and remove unchanged entries without recording new reviewer activity."""
        with self._get_connection() as conn:
            # A command or another sync may have completed, cleared or re-added a review during HTTP.
            conn.execute("BEGIN IMMEDIATE")
            current = self._sync_targets(conn, chat_id, since)
            cached = {
                (row["review_host"], row["review_project"], row["review_number"]): row["title"]
                for row in conn.execute("SELECT * FROM review_titles WHERE chat_id = ?", (chat_id,))
            }
            removed = {}
            for key, target in targets.items():
                if current.get(key) != target:
                    continue
                if key not in terminal:
                    if key in titles and titles[key] != cached.get(key):
                        conn.execute("""
                            INSERT OR REPLACE INTO review_titles
                                (chat_id, review_host, review_project, review_number, title)
                            VALUES (?, ?, ?, ?, ?)
                        """, (chat_id, *key, titles[key]))
                    continue
                conn.executemany("DELETE FROM tasks WHERE chat_id = ? AND id = ?",
                                 [(chat_id, task_id) for task_id in target.queue_ids])
                # Also clear a previous bounce hidden by a re-add, or it would reappear in !wme.
                if target.activity_id is not None:
                    conn.execute("""
                        INSERT INTO cleared_reviews (activity_id, cleared_by, cleared_at)
                        VALUES (?, 'Automatic cleanup', ?)
                    """, (target.activity_id, utc_timestamp()))
                removed[key] = titles.get(key, cached.get(key))
            # Discard private titles once a review is removed, manually cleared or ages out.
            stale = (cached.keys() - current.keys()) | removed.keys()
            conn.executemany("""
                DELETE FROM review_titles
                WHERE chat_id = ? AND review_host = ? AND review_project = ? AND review_number = ?
            """, [(chat_id, *key) for key in stale])
            remaining = conn.execute("SELECT COUNT(*) FROM tasks WHERE chat_id = ?", (chat_id,)).fetchone()[0]
            return removed, remaining

    def mark_merged(self, activity_ids: list[int], merged_by: str, merged_by_id: Optional[int] = None,
                    now: Optional[datetime] = None) -> None:
        if not activity_ids:
            return
        timestamp = utc_timestamp(now)
        with self._get_connection() as conn:
            conn.executemany("""
                INSERT OR IGNORE INTO merged_reviews (activity_id, merged_by, merged_by_id, merged_at)
                VALUES (?, ?, ?, ?)
            """, [(activity_id, merged_by, merged_by_id, timestamp) for activity_id in activity_ids])

    def clear_finished_reviews(self, activity_ids: list[int], cleared_by: str, cleared_by_id: Optional[int] = None,
                               now: Optional[datetime] = None) -> None:
        timestamp = utc_timestamp(now)
        with self._get_connection() as conn:
            conn.executemany("""
                INSERT OR IGNORE INTO cleared_reviews (activity_id, cleared_by, cleared_by_id, cleared_at)
                VALUES (?, ?, ?, ?)
            """, [(activity_id, cleared_by, cleared_by_id, timestamp) for activity_id in activity_ids])

    def _row_to_task(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Task:
        assignees = self._get_task_assignees(conn, row["id"])
        return Task(
            id=row["id"],
            chat_id=row["chat_id"],
            seq_num=row["seq_num"],
            task_id=row["task_id"],
            url=row["url"],
            assignees=assignees,
            created_by=row["created_by"],
            created_at=row["created_at"],
            created_by_id=row["created_by_id"]
        )

    def remove_task_by_id(self, chat_id: int, task_id: str) -> Optional[Task]:
        """Remove and archive a task without an identified reviewer."""
        return self._complete_task(chat_id, "task_id", task_id, "done", "Unknown")

    def remove_task_by_seq(self, chat_id: int, seq_num: int) -> Optional[Task]:
        """Remove and archive a task without an identified reviewer."""
        return self._complete_task(chat_id, "seq_num", seq_num, "done", "Unknown")

    def complete_task(self, chat_id: int, task_db_id: int, outcome: str, completed_by: str,
                      completed_by_id: Optional[int] = None, completed_at: Optional[datetime] = None, *,
                      has_comments: bool = False) -> Optional[Task]:
        """Archive exactly this queue entry and remove it and its assignees atomically."""
        removed = self.complete_tasks(chat_id, [task_db_id], outcome, completed_by, completed_by_id,
                                      completed_at, has_comments=has_comments)
        return removed[0] if removed else None

    def complete_tasks(self, chat_id: int, task_db_ids: list[int], outcome: str, completed_by: str,
                       completed_by_id: Optional[int] = None, completed_at: Optional[datetime] = None, *,
                       has_comments: bool = False) -> list[Task]:
        """Archive and remove these queue entries in one transaction: all of them or, on error, none.

        Returns the removed tasks; entries already gone from the queue are skipped.
        """
        self._check_outcome(outcome)
        if has_comments and outcome != "done":
            raise ValueError("Only approvals can have non-blocking comments")
        if not task_db_ids:
            return []
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            removed = []
            for task_db_id in task_db_ids:
                row = conn.execute("SELECT * FROM tasks WHERE chat_id = ? AND id = ?", (chat_id, task_db_id)).fetchone()
                if row is not None:
                    removed.append(self._archive_task(conn, chat_id, row, outcome, completed_by, completed_by_id,
                                                      completed_at, has_comments=has_comments))
            return removed

    @staticmethod
    def _check_outcome(outcome: str) -> None:
        if outcome not in ("done", "bounce"):
            raise ValueError("Outcome must be done or bounce")

    def _complete_task(self, chat_id: int, column: str, value: int | str, outcome: str,
                       completed_by: str, completed_by_id: Optional[int] = None,
                       completed_at: Optional[datetime] = None) -> Optional[Task]:
        self._check_outcome(outcome)
        with self._get_connection() as conn:
            # Serialize the read and deletion so repeated commands cannot create events.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT * FROM tasks WHERE chat_id = ? AND {column} = ?",
                (chat_id, value)
            ).fetchone()
            if row is None:
                return None
            return self._archive_task(conn, chat_id, row, outcome, completed_by, completed_by_id, completed_at)

    def _archive_task(self, conn: sqlite3.Connection, chat_id: int, row: sqlite3.Row, outcome: str,
                      completed_by: str, completed_by_id: Optional[int], completed_at: Optional[datetime], *,
                      has_comments: bool = False) -> Task:
        task = self._row_to_task(conn, row)
        parsed = parse_review_url(task.url)
        identity = parsed[1] if parsed else (None, None, None)
        timestamp = utc_timestamp(completed_at)
        conn.execute("""
            INSERT INTO review_activity (
                queue_task_id, chat_id, task_id, url, review_host, review_project, review_number,
                outcome, created_by, created_by_id, completed_by, completed_by_id, completed_at, has_comments
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (task.id, chat_id, task.task_id, task.url, *identity, outcome,
              task.created_by, task.created_by_id, completed_by, completed_by_id, timestamp, has_comments))
        self._record_user(conn, chat_id, completed_by_id, completed_by, timestamp)
        conn.execute("DELETE FROM task_assignees WHERE task_id = ?", (task.id,))
        conn.execute("DELETE FROM tasks WHERE id = ?", (task.id,))
        return task

    def get_review_activity(self, chat_id: int, start: datetime, end: datetime) -> list[ReviewActivity]:
        """Fetch activity by UTC completion time, with an exclusive end boundary."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM review_activity
                WHERE chat_id = ? AND completed_at >= ? AND completed_at < ?
                ORDER BY completed_at, id
            """, (chat_id, utc_timestamp(start), utc_timestamp(end))).fetchall()
            return [self._row_to_activity(row) for row in rows]

    def get_bounces(self, chat_id: int, identities: list[ReviewIdentity]) -> list[ReviewActivity]:
        """Every bounce in this chat of the PRs/MRs with these URL identities, in one query."""
        identities = sorted(set(identities))
        if not identities:
            return []
        matches = " OR ".join(["(review_host = ? AND review_project = ? AND review_number = ?)"] * len(identities))
        with self._get_connection() as conn:
            rows = conn.execute(f"""
                SELECT * FROM review_activity
                WHERE chat_id = ? AND outcome = 'bounce' AND ({matches})
                ORDER BY completed_at, id
            """, (chat_id, *(part for identity in identities for part in identity))).fetchall()
            return [self._row_to_activity(row) for row in rows]

    def get_reintroduced_urls(self, chat_id: int, urls: list[str]) -> set[str]:
        """Return the supplied URLs whose latest outcome in this chat was a bounce."""
        requests = [(url, *parsed[1]) for url in urls if (parsed := parse_review_url(url))]
        if not requests:
            return set()
        # Look up each canonical identity in the activity index, keeping the URL used in the message.
        values = ", ".join(["(?, ?, ?, ?)"] * len(requests))
        with self._get_connection() as conn:
            rows = conn.execute(f"""
                WITH requests(url, host, project, number) AS (VALUES {values})
                SELECT url FROM requests
                WHERE (
                    SELECT outcome FROM review_activity
                    WHERE chat_id = ? AND review_host = requests.host
                      AND review_project = requests.project AND review_number = requests.number
                    ORDER BY completed_at DESC, id DESC LIMIT 1
                ) = 'bounce'
            """, (*(part for request in requests for part in request), chat_id))
            return {row["url"] for row in rows}

    @staticmethod
    def _row_to_activity(row: sqlite3.Row) -> ReviewActivity:
        return ReviewActivity(
            chat_id=row["chat_id"],
            review_identity=(row["review_host"], row["review_project"], row["review_number"])
                if row["review_host"] is not None else None,
            outcome=row["outcome"],
            created_by=row["created_by"], created_by_id=row["created_by_id"],
            completed_by=row["completed_by"], completed_by_id=row["completed_by_id"],
            completed_at=datetime.fromisoformat(row["completed_at"]),
            has_comments=bool(row["has_comments"])
        )

    def get_known_users(self, chat_id: int) -> list[tuple[int, str]]:
        """Return all observed names, oldest first, to retain rename and ambiguity evidence."""
        with self._get_connection() as conn:
            return [(row["user_id"], row["name"]) for row in conn.execute("""
                SELECT user_id, name FROM leaderboard_users
                WHERE chat_id = ? ORDER BY seen_at, rowid
            """, (chat_id,))]

    def set_leaderboard_enabled(self, chat_id: int, enabled: bool, now: Optional[datetime] = None) -> None:
        timestamp = utc_timestamp(now)
        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO leaderboard_settings
                    (chat_id, enabled, enabled_since, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    enabled_since = CASE
                        WHEN leaderboard_settings.enabled = 0 AND excluded.enabled = 1
                        THEN excluded.enabled_since ELSE leaderboard_settings.enabled_since END,
                    updated_at = excluded.updated_at
            """, (chat_id, enabled, timestamp, timestamp, timestamp))

    def get_leaderboard_settings(self, chat_id: int) -> Optional[LeaderboardSettings]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM leaderboard_settings WHERE chat_id = ?", (chat_id,)).fetchone()
            return self._row_to_leaderboard_settings(row) if row else None

    def _row_to_leaderboard_settings(self, row: sqlite3.Row) -> LeaderboardSettings:
        return LeaderboardSettings(row["chat_id"], bool(row["enabled"]), datetime.fromisoformat(row["enabled_since"]))

    def get_active_leaderboard_settings(self) -> list[LeaderboardSettings]:
        with self._get_connection() as conn:
            return [self._row_to_leaderboard_settings(row) for row in conn.execute(
                "SELECT * FROM leaderboard_settings WHERE enabled = 1 ORDER BY chat_id"
            )]

    def has_leaderboard_delivery(self, chat_id: int, week_start: date) -> bool:
        with self._get_connection() as conn:
            return conn.execute("""
                SELECT 1 FROM leaderboard_deliveries WHERE chat_id = ? AND week_start = ?
            """, (chat_id, week_start.isoformat())).fetchone() is not None

    def record_leaderboard_delivery(self, chat_id: int, week_start: date, now: Optional[datetime] = None) -> None:
        with self._get_connection() as conn:
            conn.execute("""
                INSERT OR IGNORE INTO leaderboard_deliveries (chat_id, week_start, sent_at)
                VALUES (?, ?, ?)
            """, (chat_id, week_start.isoformat(), utc_timestamp(now)))

    def update_task_assignees_by_seq(self, chat_id: int, seq_num: int, assignees: list[str]) -> Optional[Task]:
        """Update a task's assignees by sequence number and return the updated task, or None if not found."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT *
                FROM tasks
                WHERE chat_id = ? AND seq_num = ?
                """,
                (chat_id, seq_num)
            )
            row = cursor.fetchone()
            
            if row is None:
                return None
            
            task_db_id = row["id"]
            
            # Update assignees in junction table
            self._set_task_assignees(conn, task_db_id, assignees)
            
            # Update assigned_to for backward compatibility
            assigned_to = assignees[0] if assignees else "unassigned"
            conn.execute(
                "UPDATE tasks SET assigned_to = ? WHERE chat_id = ? AND seq_num = ?",
                (assigned_to, chat_id, seq_num)
            )
            conn.commit()
            
            # Return updated task
            cursor = conn.execute(
                """
                SELECT *
                FROM tasks
                WHERE chat_id = ? AND seq_num = ?
                """,
                (chat_id, seq_num)
            )
            row = cursor.fetchone()
            return self._row_to_task(conn, row)

    def assign_tasks(self, chat_id: int, assignments: list[tuple[int, list[str]]]) -> list[Task]:
        """Replace the assignees of queue entries, given as (task database id, assignees), in one
        transaction: all of them or, on error, none.

        Returns the updated tasks; entries already gone from the queue are skipped.
        """
        if not assignments:
            return []
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = []
            for task_db_id, assignees in assignments:
                row = conn.execute("SELECT * FROM tasks WHERE chat_id = ? AND id = ?", (chat_id, task_db_id)).fetchone()
                if row is None:
                    continue
                self._set_task_assignees(conn, task_db_id, assignees)
                # assigned_to is kept for backward compatibility.
                conn.execute("UPDATE tasks SET assigned_to = ? WHERE id = ?",
                             (assignees[0] if assignees else "unassigned", task_db_id))
                updated.append(self._row_to_task(conn, row))
            return updated

    def set_reminder(self, chat_id: int, cron_expression: str, enabled: bool = True) -> None:
        """Set or update a reminder configuration for a chat."""
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO reminders (chat_id, cron_expression, enabled, created_at, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id) DO UPDATE SET
                    cron_expression = excluded.cron_expression,
                    enabled = excluded.enabled,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (chat_id, cron_expression, enabled)
            )
            conn.commit()

    def get_reminder(self, chat_id: int) -> Optional[Reminder]:
        """Get reminder configuration for a chat."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT chat_id, cron_expression, enabled, created_at, updated_at
                FROM reminders
                WHERE chat_id = ?
                """,
                (chat_id,)
            )
            row = cursor.fetchone()
            
            if row is None:
                return None
            
            return Reminder(
                chat_id=row["chat_id"],
                cron_expression=row["cron_expression"],
                enabled=bool(row["enabled"]),
                created_at=row["created_at"],
                updated_at=row["updated_at"]
            )

    def get_all_active_reminders(self) -> list[Reminder]:
        """Get all enabled reminders."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT chat_id, cron_expression, enabled, created_at, updated_at
                FROM reminders
                WHERE enabled = 1
                """
            )
            return [
                Reminder(
                    chat_id=row["chat_id"],
                    cron_expression=row["cron_expression"],
                    enabled=bool(row["enabled"]),
                    created_at=row["created_at"],
                    updated_at=row["updated_at"]
                )
                for row in cursor.fetchall()
            ]

    def disable_reminder(self, chat_id: int) -> bool:
        """Disable a reminder without deleting it. Returns True if reminder exists, False otherwise."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                "UPDATE reminders SET enabled = 0, updated_at = CURRENT_TIMESTAMP WHERE chat_id = ?",
                (chat_id,)
            )
            conn.commit()
            return cursor.rowcount > 0

    def delete_reminder(self, chat_id: int) -> bool:
        """Delete a reminder configuration. Returns True if reminder existed, False otherwise."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM reminders WHERE chat_id = ?",
                (chat_id,)
            )
            conn.commit()
            return cursor.rowcount > 0
