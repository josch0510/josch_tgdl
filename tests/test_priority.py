"""Per-chat download priority."""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fakes import make_message, wait_until
from test_web import logged_in, with_password  # noqa: F401
from tgdl.core.priority import job_priority, priority_sql
from tgdl.storage.db import SCHEMA_VERSION, Database
from tgdl.storage.repo import NewJob
from tgdl.telegram.client import ChatInfo

NOW = datetime(2026, 3, 1, tzinfo=timezone.utc)


def test_order_of_levels() -> None:
    order = sorted([("low", "live"), ("normal", "backfill"), ("high", "backfill"), ("normal", "live"),
                    ("high", "live"), ("low", "backfill"), (None, "live")],
                   key=lambda x: job_priority(*x))
    assert order[:2] == [("high", "live"), ("high", "backfill")]
    assert order[-2:] == [("low", "live"), ("low", "backfill")]
    assert job_priority(None, "retry") == job_priority("normal", "live") == 100
    assert job_priority("bogus", "live") == 100


@pytest.mark.parametrize("level", ["high", "normal", "low", None])
@pytest.mark.parametrize("source", ["live", "backfill", "retry", "redownload"])
def test_sql_matches_python(level, source) -> None:
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE monitors(chat_id INTEGER, priority TEXT);"
                      "CREATE TABLE jobs(chat_id INTEGER, source TEXT);")
    con.execute("INSERT INTO monitors VALUES (1, ?)", (level,))
    con.execute("INSERT INTO jobs VALUES (1, ?)", (source,))
    assert con.execute(f"SELECT {priority_sql()} FROM jobs").fetchone()[0] == job_priority(level, source)


async def add_monitor(app, chat_id, priority=None):
    await app.monitors.add(ChatInfo(chat_id, f"chat{chat_id}", "channel"))
    if priority:
        await app.repo.update_monitor(chat_id, priority=priority)
        await app.monitors.reload(chat_id)


async def submit(app, chat_id, msg_id, source="live"):
    msg = app.client.add(chat_id, make_message(msg_id, media_id=chat_id * -1000 + msg_id))
    jid, _ = await app.queue.submit(chat_id=chat_id, chat_title="c", message=msg, source=source,
                                    monitor=app.monitors.monitors.get(chat_id))
    return jid


async def test_claim_order(app) -> None:
    await add_monitor(app, -1, "low")
    await add_monitor(app, -2)              # normal
    await add_monitor(app, -3, "high")
    low = await submit(app, -1, 1)
    normal_live = await submit(app, -2, 2)
    normal_bf = await submit(app, -2, 3, "backfill")
    high_bf = await submit(app, -3, 4, "backfill")
    high_live = await submit(app, -3, 5)
    claimed = [(await app.repo.claim_job())["id"] for _ in range(5)]
    assert claimed == [high_live, high_bf, normal_live, normal_bf, low]


async def test_changing_priority_reorders_queue(web, app, with_password) -> None:  # noqa: F811
    await add_monitor(app, -1)
    await add_monitor(app, -2)
    first = await submit(app, -1, 1)
    second = await submit(app, -2, 2)
    token = await logged_in(web)
    r = await web.post("/monitors/-2/settings", data={"csrf_token": token, "use_default_types": "1",
                                                      "use_default_prefix": "1", "priority": "high"})
    assert r.status_code == 303 and app.monitors.monitors[-2]["priority"] == "high"
    assert (await app.repo.claim_job())["id"] == second      # jumped ahead
    assert (await app.repo.claim_job())["id"] == first
    await web.get("/lang/zh-TW")
    page = (await web.get("/monitors")).text
    assert '<span class="prio prio-high">高</span>' in page
    form = (await web.get("/monitors/-2/settings")).text
    assert 'name="priority" value="high" checked' in form
    r = await web.post("/monitors/-2/settings", data={"csrf_token": token, "use_default_types": "1",
                                                      "use_default_prefix": "1", "priority": "urgent"})
    assert r.status_code == 400
    r = await web.post("/monitors/-2/settings", data={"csrf_token": token, "use_default_types": "1",
                                                      "use_default_prefix": "1", "priority": "normal"})
    assert app.monitors.monitors[-2]["priority"] is None     # normal stored as default


async def test_retry_and_redownload_follow_chat_priority(app, base_dir) -> None:
    await add_monitor(app, -3, "high")
    jid, _ = await app.repo.enqueue(NewJob(-3, "c", 1, None, "doc:x", "document", "a", 1, NOW))
    await app.repo.set_job_status(jid, "failed", error="x")
    assert await app.repo.retry_job(jid) == "queued"
    assert (await app.repo.get_job(jid))["priority"] == job_priority("high", "retry")

    jid2, _ = await app.repo.enqueue(NewJob(-3, "c", 2, None, "doc:y", "document", "b", 1, NOW))
    job = await app.repo.get_job(jid2)
    await app.repo.record_download(job, category="Others", file_name="b", file_size=1,
                                   saved_path=str(base_dir / "gone"))
    did = (await app.repo.db.fetchone("SELECT id FROM downloads WHERE message_id = 2"))[0]
    new = await app.repo.requeue_download(did)
    assert (await app.repo.get_job(new))["priority"] == job_priority("high", "redownload")


async def test_workers_download_high_priority_first(app) -> None:
    await add_monitor(app, -1)
    await add_monitor(app, -2, "high")
    for i in range(1, 4):
        await submit(app, -1, i)
    await submit(app, -2, 10)          # queued last, but high priority
    await app.settings.update({"concurrency": 1})   # one worker, started now
    app.pool.start()
    await wait_until(lambda: len(app.client.downloads) == 4)
    assert app.client.downloads[0] == 10


async def test_migration_v4_to_v5_shifts_queued_jobs(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    await db.connect()
    await db.execute("INSERT INTO jobs(chat_id, message_id, media_unique_id, media_kind, message_date, "
                     "source, status, priority, created_at, updated_at) VALUES "
                     "(1, 1, 'a', 'document', 'x', 'live', 'pending', 0, 'x', 'x'),"
                     "(1, 2, 'b', 'document', 'x', 'backfill', 'pending', 10, 'x', 'x'),"
                     "(1, 3, 'c', 'document', 'x', 'live', 'done', 0, 'x', 'x')")
    await db.execute("PRAGMA user_version = 4")
    await db.conn.execute("ALTER TABLE monitors DROP COLUMN priority")   # as in a v4 database
    await db.close()
    db = Database(tmp_path / "t.db")
    await db.connect()
    rows = await db.fetchall("SELECT message_id, priority FROM jobs ORDER BY message_id")
    assert [tuple(r) for r in rows] == [(1, 100), (2, 110), (3, 0)]       # done jobs untouched
    assert (await db.fetchone("PRAGMA user_version"))[0] == SCHEMA_VERSION
    assert "priority" in {r[1] for r in await db.fetchall("PRAGMA table_info(monitors)")}
    await db.close()
