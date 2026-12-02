"""Forwarding by file type (category): e.g. every archive or video."""
import pytest

from fakes import make_message, make_text_message
from test_forwarding import DST, SRC, add_rule, quick  # noqa: F401
from test_web import logged_in, with_password  # noqa: F401
from tgdl.core.matching import MatchRule, matches


def media_msg(msg_id, *, kind="document", name="f.bin", mime="application/octet-stream", text=""):
    m = make_message(msg_id, kind=kind, name=name, mime=mime)
    m.message = text
    m.entities = []
    m.out = False
    return m


@pytest.mark.parametrize("category, expected", [
    ("Archives", True), ("Videos", True), ("Photos", False), (None, False)])
def test_matches_category(category, expected) -> None:
    rule = MatchRule(categories=("Archives", "Videos"))
    assert rule.has_condition and matches(rule, "", [], category) is expected


def test_category_and_keyword_both_required() -> None:
    rule = MatchRule(categories=("Videos",), keywords=("4K",))
    assert matches(rule, "4K 版本", [], "Videos")
    assert not matches(rule, "普通版", [], "Videos")
    assert not matches(rule, "4K 版本", [], "Photos")


async def test_only_archives_and_videos_forwarded(app) -> None:
    await add_rule(app, categories=["Archives", "Videos"])
    cases = {
        1: (media_msg(1, name="backup.zip", mime="application/zip"), True),
        2: (media_msg(2, name="movie.7z.001"), True),                     # split archive
        3: (media_msg(3, kind="video", name="clip.mp4", mime="video/mp4"), True),
        4: (media_msg(4, name="movie.mkv", mime="video/x-matroska"), True),  # video sent as a file
        5: (media_msg(5, kind="photo"), False),
        6: (media_msg(6, name="report.pdf", mime="application/pdf"), False),
        7: (make_text_message(7, "just text, no file"), False),
    }
    for mid, (m, expected) in cases.items():
        app.client.add(SRC, m)
        queued = await app.forwarder.handle_message(SRC, m)
        assert bool(queued) is expected, (mid, m)


async def test_uses_the_configured_category_mapping(app) -> None:
    cm = app.settings.category_map
    cm = {**cm, "extensions": {**cm["extensions"],
                               "Archives": [*cm["extensions"]["Archives"], "apk"]}}
    await app.settings.update({"category_map": cm})
    await add_rule(app, categories=["Archives"])
    m = app.client.add(SRC, media_msg(1, name="app.apk"))
    assert await app.forwarder.handle_message(SRC, m)


async def test_album_with_a_video_is_forwarded_whole(app) -> None:
    from fakes import wait_until
    await add_rule(app, categories=["Videos"])
    items = [media_msg(10, kind="photo"), media_msg(11, kind="video", name="v.mp4", mime="video/mp4"),
             media_msg(12, kind="photo")]
    for m in items:
        m.grouped_id = 55
        app.client.add(SRC, m)
    for m in items:
        await app.forwarder.handle_message(SRC, m)
    await wait_until(lambda: not app.forwarder._album_tasks)
    rows, _ = await app.forward_repo.search(limit=10, offset=0)
    assert len(rows) == 1 and rows[0]["message_ids"] == [10, 11, 12]


async def test_web_form(web, app, with_password) -> None:  # noqa: F811
    app.client.add_dialog(-100, "Src")
    app.client.add_dialog(-900, "Dst")
    token = await logged_in(web)
    data = {"csrf_token": token, "name": "壓縮檔與影片", "enabled": "1", "source": ["-100"], "target": "-900",
            "keywords": "", "keyword_mode": "any", "link_domains": "", "mode": "forward",
            "categories": ["Archives", "Videos", "Bogus"]}
    r = await web.post("/forwards/save", data=data)            # file types alone are enough
    assert r.status_code == 303
    rule = (await app.forward_repo.list_rules())[0]
    assert rule["categories"] == ["Videos", "Archives"] and rule["keywords"] == []
    await web.get("/lang/zh-TW")
    page = (await web.get("/forwards")).text
    assert "檔案類型：Videos（影片）、Archives（壓縮檔）" in page
    form = (await web.get(f"/forwards/{rule['id']}/edit")).text
    assert 'name="categories" value="Archives" checked' in form
    assert 'name="categories" value="Photos" checked' not in form
    r = await web.post("/forwards/save", data={**data, "categories": []})
    assert r.status_code == 400                                 # no condition at all


async def test_migration_v5_to_v6(tmp_path) -> None:
    from tgdl.storage.db import Database
    from tgdl.storage.forward_repo import ForwardRepository
    db = Database(tmp_path / "t.db")
    await db.connect()
    await db.execute("INSERT INTO forward_rules(name, sources, keywords, keyword_mode, require_link, "
                     "link_domains, target_chat_id, target_title, target_type, mode, created_at, updated_at) "
                     "VALUES ('old', '[]', '[\"x\"]', 'any', 0, '[]', 1, 't', 'channel', 'forward', 'x', 'x')")
    await db.conn.execute("ALTER TABLE forward_rules DROP COLUMN categories")   # as in a v5 database
    await db.execute("PRAGMA user_version = 5")
    await db.close()
    db = Database(tmp_path / "t.db")
    await db.connect()
    rule = (await ForwardRepository(db).list_rules())[0]
    assert rule["name"] == "old" and rule["categories"] == [] and rule["keywords"] == ["x"]
    await db.close()
