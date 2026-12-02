"""Queue view and manual removal of queued / failed downloads."""
import asyncio
from datetime import datetime, timezone

from fakes import make_message, wait_until
from test_web import logged_in, with_password  # noqa: F401
from tgdl.storage.repo import HistoryFilter, NewJob
from tgdl.telegram.client import ChatInfo

NOW = datetime(2026, 3, 1, tzinfo=timezone.utc)


async def submit(app, chat_id, msg_id, source="live"):
    msg = app.client.add(chat_id, make_message(msg_id, media_id=abs(chat_id) * 1000 + msg_id))
    jid, _ = await app.queue.submit(chat_id=chat_id, chat_title=f"chat{chat_id}", message=msg,
                                    source=source, monitor=app.monitors.monitors.get(chat_id))
    return jid


async def status(app, jid):
    return (await app.repo.get_job(jid))["status"]


# --------------------------------------------------------------- repository
async def test_queue_order_and_removal(app) -> None:
    await app.monitors.add(ChatInfo(-2, "hi", "channel"))
    await app.repo.update_monitor(-2, priority="high")
    await app.monitors.reload(-2)
    a = await submit(app, -1, 1)
    b = await submit(app, -1, 2, "backfill")
    c = await submit(app, -2, 3)
    running = await app.repo.claim_job()                 # c (high) starts downloading
    assert running["id"] == c
    rows, total = await app.repo.search_queue(HistoryFilter(), limit=10, offset=0)
    assert [r["id"] for r in rows] == [c, a, b] and total == 3   # running first, then claim order

    assert await app.repo.remove_pending_job(a) == ("removed", None)
    assert await app.repo.remove_pending_job(a) == ("not_queued", None)
    assert await app.repo.remove_pending_job(c) == ("running", None)
    assert await status(app, a) == "cancelled"
    # removed messages can be queued again later (e.g. by a backfill)
    assert (await submit(app, -1, 1)) is not None


async def test_bulk_removal_respects_filter_and_running(app) -> None:
    keep_running = await submit(app, -1, 1)
    await app.repo.claim_job()
    for i in range(2, 6):
        await submit(app, -1, i)
    other = await submit(app, -2, 9)
    count, parts = await app.repo.remove_pending_matching(HistoryFilter(chat_id=-1))
    assert count == 4 and parts == []
    assert await status(app, keep_running) == "running" and await status(app, other) == "pending"


async def test_failed_removal(app) -> None:
    ids = []
    for i, chat in ((1, -1), (2, -1), (3, -2)):
        jid, _ = await app.repo.enqueue(NewJob(chat, "c", i, None, f"doc:{i}", "document", "f", 1, NOW))
        await app.repo.set_job_status(jid, "failed", error="x")
        ids.append(jid)
    assert await app.repo.remove_failed_job(ids[0]) is True
    assert await app.repo.remove_failed_job(ids[0]) is False
    assert await app.repo.remove_failed_matching(HistoryFilter(chat_id=-1)) == 1
    rows, total = await app.repo.search_failed_jobs(HistoryFilter(), limit=10, offset=0)
    assert [r["id"] for r in rows] == [ids[2]] and total == 1


# ------------------------------------------------------------------- worker
async def test_remove_running_download_stops_it(app, base_dir) -> None:
    await app.settings.update({"concurrency": 1, "resume_downloads": True})
    app.client.gate.clear()                               # downloads block half-way
    first = await submit(app, -1, 1)
    second = await submit(app, -1, 2)
    app.pool.start()
    await wait_until(lambda: app.client.concurrent == 1)
    assert list(app.cfg.temp_dir.glob("*.part"))
    task = app.pool.cancel_job(first)
    assert task is not None
    await asyncio.wait({task}, timeout=5)
    assert await status(app, first) == "cancelled"
    assert not list(app.cfg.temp_dir.glob("*.part"))       # deleted even with resume on
    app.client.gate.set()
    await wait_until(lambda: _done(app, second))           # the worker went on
    assert app.pool.status()["workers"] == 1


async def _done(app, jid):
    return await status(app, jid) == "done"


async def test_shutdown_still_requeues(app) -> None:
    app.client.gate.clear()
    jid = await submit(app, -1, 1)
    app.pool.start()
    await wait_until(lambda: app.client.concurrent == 1)
    await app.pool.stop()
    assert await status(app, jid) == "pending"            # not "cancelled"


# ---------------------------------------------------------------------- web
async def test_dashboard_queue_and_actions(web, app, with_password) -> None:  # noqa: F811
    await app.settings.update({"concurrency": 1})
    app.client.gate.clear()
    running = await submit(app, -1, 1)
    waiting = [await submit(app, -1, i) for i in (2, 3)]
    other = await submit(app, -2, 4)
    app.pool.start()
    await wait_until(lambda: app.client.concurrent == 1)
    token = await logged_in(web)
    await web.get("/lang/zh-TW")
    html = (await web.get("/")).text
    queue = html.split('id="queue-list"', 1)[1].split('id="live-chats"', 1)[0]
    assert "3 個檔案等待中" in queue                               # waiting only
    assert f'/history/remove/{running}"' not in queue           # running is under active downloads
    active = html.split('id="live-top"', 1)[1].split('id="queue-list"', 1)[0]
    assert f'/history/remove/{running}"' in active and 'data-confirm="「file.bin」正在下載中' in active
    assert queue.index(f'/history/remove/{waiting[0]}"') < queue.index(f'/history/remove/{other}"')
    assert "佇列中" not in (await web.get("/history")).text.split("<main", 1)[1].split("</nav>", 1)[0]

    # filter by chat; the live region and the remove forms keep the filter
    html = (await web.get("/", params={"chat": "-1"})).text
    assert 'data-live-url="/partials/queue?chat=-1"' in html and 'name="back" value="/?chat=-1"' in html
    part = (await web.get("/partials/queue", params={"chat": "-1"})).text
    assert "2 個檔案等待中" in part and 'name="back" value="/?chat=-1"' in part

    r = await web.post(f"/history/remove/{waiting[0]}", data={"csrf_token": token, "back": "/?chat=-1"})
    assert r.headers["location"].startswith("/?chat=-1&ok=job_removed")
    r = await web.post("/history/remove-queued", data={"csrf_token": token, "back": "/?chat=-1"})
    assert "n=1" in r.headers["location"]
    assert await status(app, waiting[1]) == "cancelled" and await status(app, other) == "pending"
    # stop the running download from the active-downloads table
    r = await web.post(f"/history/remove/{running}", data={"csrf_token": token, "back": "/"})
    assert r.headers["location"].startswith("/?ok=job_removed") and await status(app, running) == "cancelled"
    r = await web.post(f"/history/remove/{other}", data={"csrf_token": token, "back": "https://evil.example"})
    assert r.headers["location"].startswith("/history?")
    app.client.gate.set()


async def test_failed_tab_remove_buttons(web, app, with_password) -> None:  # noqa: F811
    ids = []
    for i in (1, 2):
        jid, _ = await app.repo.enqueue(NewJob(-1, "c", i, None, f"doc:{i}", "document", "f", 1, NOW))
        await app.repo.set_job_status(jid, "failed", error="ConnectionError")
        ids.append(jid)
    token = await logged_in(web)
    html = (await web.get("/history", params={"tab": "failed"})).text
    assert f'/history/remove-failed/{ids[0]}"' in html and "/history/remove-failed-all" in html
    await web.post(f"/history/remove-failed/{ids[0]}", data={"csrf_token": token})
    r = await web.post("/history/remove-failed-all", data={"csrf_token": token, "back": "/history?tab=failed"})
    assert "n=1" in r.headers["location"]
    assert (await app.repo.job_counts()).get("failed", 0) == 0
