"""Forwarding rules: matching -> queue -> rate-limited sending."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest
from telethon.errors import (
    ChatForwardsRestrictedError, FloodWaitError, PeerFloodError, SlowModeWaitError,
)

from fakes import make_text_message, wait_until
from tgdl.storage.forward_repo import RuleData
from tgdl.telegram import forwarder as fw_mod

SRC, SRC2, DST = -100, -200, -900


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(fw_mod, "ALBUM_DELAY", 0.01)
    monkeypatch.setattr(fw_mod, "IDLE_POLL", 0.05)


async def add_rule(app, **kw) -> dict:
    data = RuleData(name=kw.pop("name", "R"), sources=kw.pop("sources", [
        {"chat_id": SRC, "title": "Source", "chat_type": "channel"}]),
        target_chat_id=kw.pop("target", DST), target_title="Target", target_type="channel", **kw)
    rid = await app.forward_repo.create_rule(data)
    await app.forwarder.load()
    return await app.forward_repo.get_rule(rid)


async def history(app):
    rows, _ = await app.forward_repo.search(limit=100, offset=0)
    return rows


async def test_matching_message_is_queued_once(app) -> None:
    await add_rule(app, keywords=["4K"])
    m = app.client.add(SRC, make_text_message(1, "新片 4K"))
    assert len(await app.forwarder.handle_message(SRC, m)) == 1
    assert await app.forwarder.handle_message(SRC, m) == []           # dedup
    assert await app.forwarder.handle_message(SRC, make_text_message(2, "nothing")) == []
    assert await app.forwarder.handle_message(-12345, m) == []        # not a source


async def test_two_rules_same_target_forward_once(app) -> None:
    await add_rule(app, name="a", keywords=["x"])
    await add_rule(app, name="b", require_link=True)
    m = app.client.add(SRC, make_text_message(1, "x https://a.com"))
    assert len(await app.forwarder.handle_message(SRC, m)) == 1


async def test_disabled_rule_ignored(app) -> None:
    await add_rule(app, keywords=["x"], enabled=False)
    assert await app.forwarder.handle_message(SRC, make_text_message(1, "x")) == []


async def test_send_forward_and_hide_sender(app) -> None:
    await app.settings.update({"forward_min_interval": 1})
    await add_rule(app, name="plain", keywords=["a"])
    await add_rule(app, name="hidden", keywords=["b"], mode="hide_sender", target=-901)
    app.client.add(SRC, make_text_message(1, "a"))
    app.client.add(SRC, make_text_message(2, "b"))
    await app.forwarder.handle_message(SRC, app.client.messages[(SRC, 1)])
    await app.forwarder.handle_message(SRC, app.client.messages[(SRC, 2)])
    app.forwarder.start()
    await wait_until(lambda: len(app.client.forwarded) == 2, timeout=5)
    f1, f2 = app.client.forwarded
    assert f1 == {"to": DST, "ids": [1], "from": SRC, "drop_author": None}
    assert f2["to"] == -901 and f2["drop_author"] is True
    rows = await history(app)
    assert {r["status"] for r in rows} == {"done"} and all(r["output_ids"] for r in rows)


async def test_min_interval_between_forwards(app) -> None:
    await app.settings.update({"forward_min_interval": 1})
    await add_rule(app, keywords=["x"])
    for i in (1, 2):
        await app.forwarder.handle_message(SRC, app.client.add(SRC, make_text_message(i, "x")))
    t0 = asyncio.get_running_loop().time()
    app.forwarder.start()
    await wait_until(lambda: len(app.client.forwarded) == 2, timeout=5)
    assert asyncio.get_running_loop().time() - t0 >= 0.9


async def test_hourly_limit(app) -> None:
    await app.settings.update({"forward_hourly_limit": 2, "forward_min_interval": 1})
    rule = await add_rule(app, keywords=["x"])
    for i in (1, 2):
        fid = await app.forward_repo.enqueue(rule, SRC, "Source", [100 + i], "x")
        await app.forward_repo.mark_done(fid, DST, [5000 + i])
    app.forwarder._last_sent = 0
    assert await app.forwarder._rate_wait() > 3000          # wait ~1 hour
    await app.settings.update({"forward_hourly_limit": 3})
    assert await app.forwarder._rate_wait() == 0


async def test_album_forwarded_as_a_whole(app) -> None:
    await add_rule(app, keywords=["album"])
    for i, text in ((10, "album caption"), (11, ""), (12, "")):
        app.client.add(SRC, make_text_message(i, text, grouped_id=77, media=True))
    app.client.add(SRC, make_text_message(13, "other"))
    await app.forwarder.handle_message(SRC, app.client.messages[(SRC, 10)])
    await wait_until(lambda: not app.forwarder._album_tasks)
    rows = await history(app)
    assert len(rows) == 1 and rows[0]["message_ids"] == [10, 11, 12]


async def test_outputs_are_never_forwarded_again(app) -> None:
    # rule A: SRC -> DST, rule B: DST -> SRC2 (would loop through DST)
    await add_rule(app, name="A", keywords=["x"])
    await add_rule(app, name="B", keywords=["x"], sources=[{"chat_id": DST, "title": "T", "chat_type": "channel"}],
                   target=SRC2)
    await app.forwarder.handle_message(SRC, app.client.add(SRC, make_text_message(1, "x")))
    item = await app.forward_repo.claim()
    assert await app.forwarder.send(item) == "done"
    out_id = (await history(app))[0]["output_ids"][0]
    forwarded_copy = make_text_message(out_id, "x", out=True)
    assert await app.forwarder.handle_message(DST, forwarded_copy) == []
    # also while the forward is still in flight (update arrives before the result)
    app.forwarder._sending_to[DST] = time.monotonic() + 30
    assert await app.forwarder.handle_message(DST, make_text_message(99999, "x", out=True)) == []


async def test_peer_flood_pauses_everything(app) -> None:
    await add_rule(app, keywords=["x"])
    await app.forwarder.handle_message(SRC, app.client.add(SRC, make_text_message(1, "x")))
    app.client.forward_failures = [PeerFloodError(request=None)]
    item = await app.forward_repo.claim()
    assert await app.forwarder.send(item) == "paused"
    assert app.forwarder.paused == "peer_flood"
    assert (await app.forward_repo.counts()).get("pending") == 1         # kept for later
    app.forwarder.start()
    await asyncio.sleep(0.2)
    assert app.client.forwarded == []                                   # nothing while paused
    await app.forwarder.resume()
    await wait_until(lambda: len(app.client.forwarded) == 1, timeout=5)


async def test_error_classification(app) -> None:
    await add_rule(app, keywords=["x"])
    for i in (1, 2, 3):
        await app.forwarder.handle_message(SRC, app.client.add(SRC, make_text_message(i, "x")))
    app.client.forward_failures = [ChatForwardsRestrictedError(request=None)]
    assert await app.forwarder.send(await app.forward_repo.claim()) == "failed"
    app.client.forward_failures = [SlowModeWaitError(request=None, capture=30)]
    assert await app.forwarder.send(await app.forward_repo.claim()) == "retry"
    app.client.forward_failures = [FloodWaitError(request=None, capture=0)]
    assert await app.forwarder.send(await app.forward_repo.claim()) == "retry"
    assert app.forward_gate.total_triggers == 1
    app.client.forward_failures = [ConnectionError("x")]
    assert await app.forwarder.send(await app.forward_repo.claim()) == "retry"
    rows = {r["message_ids"][0]: r for r in await history(app)}
    assert rows[1]["status"] == "failed" and rows[1]["error"] == "forwards_restricted"
    assert rows[2]["status"] == "pending" and rows[2]["error"] == "slow_mode"


async def test_deleted_source_message(app) -> None:
    rule = await add_rule(app, keywords=["x"])
    await app.forward_repo.enqueue(rule, SRC, "Source", [404], "x")   # not in the fake chat
    assert await app.forwarder.send(await app.forward_repo.claim()) == "failed"
    assert (await history(app))[0]["error"] == "message_deleted"


async def test_delete_rule_drops_pending_keeps_history(app) -> None:
    rule = await add_rule(app, keywords=["x"])
    done = await app.forward_repo.enqueue(rule, SRC, "Source", [1], "x")
    await app.forward_repo.mark_done(done, DST, [5])
    await app.forward_repo.enqueue(rule, SRC, "Source", [2], "x")
    await app.forward_repo.delete_rule(rule["id"])
    rows = await history(app)
    assert [r["status"] for r in rows] == ["done"] and rows[0]["rule_name"] == "R"
