import asyncio
import datetime
from contextlib import asynccontextmanager

import httpx
import pytest_asyncio
import uvicorn
import websockets
from pycrdt import Doc, Text, YMessageType, create_sync_message, create_update_message, handle_sync_message
from sqlalchemy import func, select

from server.app import modification_service
from server.app.db import AsyncSessionLocal
from server.app.main import app
from server.app.models import DocModification
from server.app.routers.sync import TEXT_KEY
from server.app.user_service import create_user

MOD_PORT = 8771
BASE = f"http://127.0.0.1:{MOD_PORT}"
T0 = datetime.datetime(2026, 11, 1, 12, 0, tzinfo=datetime.timezone.utc)


class _Clock:
    def __init__(self, monkeypatch, start=T0):
        self.now = start
        monkeypatch.setattr(modification_service, "_now", lambda: self.now)

    def at_minute(self, minute: float) -> None:
        self.now = T0 + datetime.timedelta(minutes=minute)


async def _users(*names):
    async with AsyncSessionLocal() as db:
        return [await create_user(db, n.lower(), n, f"{n.lower()}pass123") for n in names]


async def _make_doc(client, name="doc.txt", parent_id=None) -> str:
    resp = await client.post("/api/documents", json={"name": name, "parent_id": parent_id})
    assert resp.status_code == 201
    return resp.json()["id"]


async def _row_count() -> int:
    async with AsyncSessionLocal() as db:
        return await db.scalar(select(func.count()).select_from(DocModification))


async def _recent(client) -> list[dict]:
    resp = await client.get("/api/recent-modifications")
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- Windowing and listing ---


async def test_windows_merge_into_one_entry_with_union_of_editors(user_client, monkeypatch):
    clock = _Clock(monkeypatch)
    a, b, c = await _users("A", "B", "C")
    doc_id = await _make_doc(user_client)

    clock.at_minute(1)
    await modification_service.record_edit(doc_id, a.id, a.display_name)
    clock.at_minute(11)
    await modification_service.record_edit(doc_id, b.id, b.display_name)
    clock.at_minute(21)
    await modification_service.record_edit(doc_id, a.id, a.display_name)
    await modification_service.record_edit(doc_id, c.id, c.display_name)

    clock.at_minute(22)
    entries = await _recent(user_client)
    assert len(entries) == 1
    assert entries[0]["doc_id"] == doc_id
    assert entries[0]["modified_by"] == ["A", "B", "C"]
    assert datetime.datetime.fromisoformat(entries[0]["modified_at"]).replace(
        tzinfo=datetime.timezone.utc
    ) == T0 + datetime.timedelta(minutes=21)
    # Three windows: minute 1 (A), 11 (B), 21 (A, C).
    assert await _row_count() == 4


async def test_edits_within_a_window_write_once(user_client, monkeypatch):
    clock = _Clock(monkeypatch)
    (a,) = await _users("A")
    doc_id = await _make_doc(user_client)

    for minute in (0, 2, 5, 9.9):
        clock.at_minute(minute)
        await modification_service.record_edit(doc_id, a.id, a.display_name)
    assert await _row_count() == 1

    # Windows are fixed-length from their first edit: minute 10 opens a new one.
    clock.at_minute(10)
    await modification_service.record_edit(doc_id, a.id, a.display_name)
    assert await _row_count() == 2


async def test_window_is_found_in_db_without_cache(user_client, monkeypatch):
    # e.g. another process opened the window: we must join it, not open our own.
    clock = _Clock(monkeypatch)
    a, b = await _users("A", "B")
    doc_id = await _make_doc(user_client)
    await modification_service.record_edit(doc_id, a.id, a.display_name)
    modification_service.reset_caches()
    clock.at_minute(3)
    await modification_service.record_edit(doc_id, b.id, b.display_name)
    async with AsyncSessionLocal() as db:
        windows = (await db.execute(select(DocModification.window_start).distinct())).scalars().all()
    assert len(windows) == 1


async def test_note_edit_burst_schedules_one_write(user_client):
    (a,) = await _users("A")
    doc_id = await _make_doc(user_client)
    for _ in range(50):
        modification_service.note_edit(doc_id, a.id, a.display_name)
    await asyncio.gather(*modification_service._pending.values())
    assert await _row_count() == 1
    for _ in range(50):
        modification_service.note_edit(doc_id, a.id, a.display_name)
    assert not modification_service._pending


async def test_most_recent_first_and_lookback_and_trash(user_client, monkeypatch):
    clock = _Clock(monkeypatch)
    (a,) = await _users("A")
    old = await _make_doc(user_client, "old.txt")
    older = await _make_doc(user_client, "older.txt")
    newer = await _make_doc(user_client, "newer.txt")
    trash = (await user_client.post("/api/folders", json={"name": "Trash", "parent_id": None})).json()["id"]
    trashed = await _make_doc(user_client, "trashed.txt", parent_id=trash)

    clock.now = T0 - datetime.timedelta(days=31)
    await modification_service.record_edit(old, a.id, "A")
    clock.now = T0
    await modification_service.record_edit(older, a.id, "A")
    await modification_service.record_edit(trashed, a.id, "A")
    clock.at_minute(30)
    await modification_service.record_edit(newer, a.id, "A")

    names = [e["doc_name"] for e in await _recent(user_client)]
    assert names == ["newer.txt", "older.txt"]


async def test_list_is_capped(user_client, monkeypatch):
    monkeypatch.setattr(modification_service, "MAX_RESULTS", 3)
    (a,) = await _users("A")
    for i in range(5):
        doc_id = await _make_doc(user_client, f"d{i}.txt")
        await modification_service.record_edit(doc_id, a.id, "A")
    assert len(await _recent(user_client)) == 3


async def test_rest_content_write_is_recorded(user_client):
    doc_id = await _make_doc(user_client)
    assert await _recent(user_client) == []
    resp = await user_client.put(f"/api/documents/{doc_id}/content", json={"content": "hi"})
    assert resp.status_code == 200
    entries = await _recent(user_client)
    assert [(e["doc_id"], e["modified_by"]) for e in entries] == [(doc_id, ["Alice"])]


async def test_guest_cannot_list(user_client):
    doc_id = await _make_doc(user_client)
    link = (await user_client.post(f"/api/documents/{doc_id}/share-links", json={})).json()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as guest:
        assert (await guest.post(f"/api/share/{link['token']}/join", json={"display_name": "Gina"})).status_code == 200
        assert (await guest.get("/api/recent-modifications")).status_code == 403


# --- Live WebSocket: what counts as an edit ---


@pytest_asyncio.fixture
async def live_server():
    config = uvicorn.Config(app, host="127.0.0.1", port=MOD_PORT, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.ensure_future(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    yield server
    server.should_exit = True
    await task


@asynccontextmanager
async def _member():
    async with AsyncSessionLocal() as db:
        await create_user(db, "alice", "Alice", "alicepass123")
    async with httpx.AsyncClient(base_url=BASE) as client:
        resp = await client.post("/api/login", json={"username": "alice", "password": "alicepass123"})
        assert resp.status_code == 200
        yield client


async def _join(token, name) -> str:
    async with httpx.AsyncClient(base_url=BASE) as c:
        resp = await c.post(f"/api/share/{token}/join", json={"display_name": name})
        assert resp.status_code == 200
        return resp.cookies["session_token"]


async def _connect(cookie, doc_id):
    """Full handshake, including our SYNC_STEP2 reply, as the real client does on open."""
    doc = Doc()
    text = doc.get(TEXT_KEY, type=Text)
    ws = await websockets.connect(
        f"ws://127.0.0.1:{MOD_PORT}/ws/doc/{doc_id}", additional_headers={"Cookie": f"session_token={cookie}"}
    )
    server_step1 = await ws.recv()
    await ws.send(handle_sync_message(server_step1[1:], doc))
    await ws.send(create_sync_message(doc))
    for _ in range(5):
        frame = await asyncio.wait_for(ws.recv(), timeout=5)
        if frame[0] == YMessageType.SYNC and frame[1] == 1:
            handle_sync_message(frame[1:], doc)
            break
    return ws, doc, text


async def _send_edit(ws, doc, text, suffix):
    captured = []
    sub = doc.observe(lambda e: captured.append(e.update))
    with doc.transaction():
        text += suffix
    sub.drop()
    await ws.send(create_update_message(captured[0]))
    # Barrier: once the server answers this, it has handled the update.
    await ws.send(create_sync_message(doc))
    for _ in range(5):
        frame = await asyncio.wait_for(ws.recv(), timeout=5)
        if frame[0] == YMessageType.SYNC and frame[1] == 1:
            break
    await asyncio.sleep(0.2)


async def test_opening_is_not_modifying_but_editing_is(live_server):
    async with _member() as member:
        doc_id = await _make_doc(member)
        ws, doc, text = await _connect(member.cookies["session_token"], doc_id)
        await asyncio.sleep(0.3)
        assert await _recent(member) == []

        await _send_edit(ws, doc, text, "hello")
        await _send_edit(ws, doc, text, " again")
        entries = await _recent(member)
        assert [(e["doc_id"], e["modified_by"]) for e in entries] == [(doc_id, ["Alice"])]
        assert await _row_count() == 1
        await ws.close()


async def test_edit_guest_is_recorded_view_guest_is_not(live_server):
    async with _member() as member:
        doc_id = await _make_doc(member)
        edit_link = (await member.post(f"/api/documents/{doc_id}/share-links", json={})).json()
        view_link = (await member.post(f"/api/documents/{doc_id}/share-links", json={"read_only": True})).json()
        viewer_cookie = await _join(view_link["token"], "Viewer")
        editor_cookie = await _join(edit_link["token"], "Editor")

        v_ws, v_doc, v_text = await _connect(viewer_cookie, doc_id)
        await _send_edit(v_ws, v_doc, v_text, "nope")
        assert await _recent(member) == []

        e_ws, e_doc, e_text = await _connect(editor_cookie, doc_id)
        await _send_edit(e_ws, e_doc, e_text, "yes")
        entries = await _recent(member)
        assert [e["modified_by"] for e in entries] == [["Editor"]]
        for ws in (v_ws, e_ws):
            await ws.close()
