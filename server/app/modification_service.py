"""Recently-modified tracking.

Edits are recorded per document in 10-minute modification windows: the first
edit to a document opens a window, and every user who edits it before the
window closes is added to that window. The first edit after it closes opens
the next one. The DB therefore gets at most one write per (document, window,
user), no matter how many keystrokes arrive, and an in-memory cache means
the hot path (another keystroke from someone already recorded) never touches
the DB at all.
"""

import asyncio
import datetime
import logging
import weakref

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.app.db import AsyncSessionLocal
from server.app.models import DocModification, Node

logger = logging.getLogger(__name__)

WINDOW = datetime.timedelta(minutes=10)
RECENT_LOOKBACK = datetime.timedelta(days=30)
MAX_RESULTS = 100

# doc_id -> (current window_start, user ids already recorded in it).
_current: dict[str, tuple[datetime.datetime, set[int]]] = {}
# (doc_id, user_id) -> in-flight record task, so a burst of keystrokes
# schedules one DB write rather than one per keystroke.
_pending: dict[tuple[str, int], asyncio.Task] = {}
# Serializes window selection per doc so two users' first edits can't open
# two windows at once. Weak values: gone once nobody holds or awaits it.
_doc_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value: datetime.datetime) -> datetime.datetime:
    # SQLite hands DateTime(timezone=True) columns back naive; they are stored as UTC.
    return value.replace(tzinfo=datetime.timezone.utc) if value.tzinfo is None else value


def _already_recorded(doc_id: str, user_id: int, now: datetime.datetime) -> bool:
    current = _current.get(doc_id)
    return current is not None and now - current[0] < WINDOW and user_id in current[1]


def note_edit(doc_id: str, user_id: int, display_name: str) -> None:
    """Cheap, synchronous hook for the per-keystroke path: schedules
    record_edit only when this user isn't yet recorded in the doc's current
    window."""
    key = (doc_id, user_id)
    if key in _pending or _already_recorded(doc_id, user_id, _now()):
        return
    task = asyncio.ensure_future(record_edit(doc_id, user_id, display_name))
    _pending[key] = task
    task.add_done_callback(lambda _t: _pending.pop(key, None))


async def record_edit(doc_id: str, user_id: int, display_name: str) -> None:
    """Record that user_id edited doc_id now. Never raises: failing to record
    a modification must not break editing."""
    try:
        async with _doc_locks.setdefault(doc_id, asyncio.Lock()):
            now = _now()
            if _already_recorded(doc_id, user_id, now):
                return
            async with AsyncSessionLocal() as db:
                # Check the DB rather than only our cache: in Redis mode
                # another process may already have opened this window.
                latest = await db.scalar(
                    select(func.max(DocModification.window_start)).where(DocModification.doc_id == doc_id)
                )
                if latest is not None and now - _aware(latest) < WINDOW:
                    window_start = _aware(latest)
                else:
                    window_start = now
                await db.execute(
                    sqlite_insert(DocModification)
                    .values(doc_id=doc_id, window_start=window_start, user_id=user_id, display_name=display_name)
                    .on_conflict_do_nothing()
                )
                await db.commit()

            current = _current.get(doc_id)
            if current is not None and current[0] == window_start:
                current[1].add(user_id)
            else:
                _current[doc_id] = (window_start, {user_id})
    except Exception:
        logger.exception("Failed to record modification of document %s", doc_id)


async def list_recent(db: AsyncSession, trash_folder_name: str) -> list[dict]:
    """Documents modified within RECENT_LOOKBACK, most recent first, one entry
    per document. modified_at is the start of its latest window; modified_by
    is everyone who edited it in any of those windows, in the order they first
    did. Documents in the Trash folder are left out."""
    cutoff = _now() - RECENT_LOOKBACK
    rows = (
        await db.execute(
            select(DocModification)
            .where(DocModification.window_start >= cutoff)
            .order_by(DocModification.window_start, DocModification.display_name)
        )
    ).scalars()

    groups: dict[str, dict] = {}
    for row in rows:
        group = groups.setdefault(row.doc_id, {"modified_at": None, "user_ids": [], "names": {}})
        group["modified_at"] = _aware(row.window_start)  # rows ascend, so the last one wins
        if row.user_id not in group["names"]:
            group["user_ids"].append(row.user_id)
        # Keep each user's most recent display name.
        group["names"][row.user_id] = row.display_name
    if not groups:
        return []

    nodes = {node.id: node for node in (await db.execute(select(Node))).scalars()}

    def ancestor_path(node: Node) -> list[str]:
        path: list[str] = []
        parent_id = node.parent_id
        while parent_id is not None and parent_id in nodes and len(path) < len(nodes):
            parent = nodes[parent_id]
            path.insert(0, parent.name)
            parent_id = parent.parent_id
        return path

    entries: list[dict] = []
    for doc_id, group in sorted(groups.items(), key=lambda item: item[1]["modified_at"], reverse=True):
        node = nodes.get(doc_id)
        if node is None or node.kind != "document":
            continue
        path = ancestor_path(node)
        if path[:1] == [trash_folder_name]:
            continue
        entries.append(
            {
                "doc_id": doc_id,
                "doc_name": node.name,
                "doc_path": path,
                "modified_at": group["modified_at"],
                "modified_by": [group["names"][uid] for uid in group["user_ids"]],
            }
        )
        if len(entries) >= MAX_RESULTS:
            break
    return entries


def reset_caches() -> None:
    """For tests: forget cached windows (the DB is reset separately)."""
    _current.clear()
    _pending.clear()
