import re

from fakes import make_text_message
from test_web import logged_in, with_password  # noqa: F401


def setup_dialogs(app) -> None:
    app.client.add_dialog(-100, "News <b>channel</b>")
    app.client.add_dialog(-200, "Tech group", group=True)
    app.client.add_dialog(-900, "My archive")
    app.client.add_user_dialog(11, "王小明")
    app.client.add_user_dialog(99, "Me", is_self=True)


def form(token, **kw):
    data = {"csrf_token": token, "name": "影片轉發", "enabled": "1", "source": ["-100", "-200"],
            "target": "-900", "keywords": "4K\n藍光", "keyword_mode": "any", "link_domains": "",
            "mode": "forward"}
    data.update(kw)
    return data


async def test_create_edit_toggle_delete(web, app, with_password) -> None:  # noqa: F811
    setup_dialogs(app)
    token = await logged_in(web)
    await web.get("/lang/zh-TW")
    r = await web.post("/forwards/save", data=form(token, link_domains="https://www.youtube.com/x"))
    assert r.status_code == 303 and "ok=forward_saved" in r.headers["location"]
    rule = (await app.forward_repo.list_rules())[0]
    assert rule["keywords"] == ["4K", "藍光"] and rule["link_domains"] == ["youtube.com"]
    assert rule["require_link"] is True                      # domains imply a link
    assert [s["chat_id"] for s in rule["sources"]] == [-100, -200] and rule["target_chat_id"] == -900
    assert -100 in app.forwarder.by_source                    # engine reloaded

    page = (await web.get("/forwards")).text
    assert "影片轉發" in page and "News &lt;b&gt;channel&lt;/b&gt;" in page and "youtube.com" in page

    edit = (await web.get(f"/forwards/{rule['id']}/edit")).text
    assert 'name="rule_id" value="%d"' % rule["id"] in edit and 'value="-200"' in edit
    r = await web.post("/forwards/save", data=form(token, rule_id=str(rule["id"]), name="改名",
                                                   source=["-100"], mode="hide_sender"))
    assert r.status_code == 303
    rule = await app.forward_repo.get_rule(rule["id"])
    assert rule["name"] == "改名" and rule["mode"] == "hide_sender" and len(rule["sources"]) == 1

    await web.post(f"/forwards/{rule['id']}/toggle", data={"csrf_token": token})
    assert not (await app.forward_repo.get_rule(rule["id"]))["enabled"] and app.forwarder.by_source == {}
    await web.post(f"/forwards/{rule['id']}/delete", data={"csrf_token": token})
    assert await app.forward_repo.list_rules() == []


async def test_validation(web, app, with_password) -> None:  # noqa: F811
    setup_dialogs(app)
    token = await logged_in(web)
    cases = [
        (dict(name=""), "forward.err_name"),
        (dict(source=[]), "forward.err_no_source"),
        (dict(source=["-555"]), "forward.err_chat_unknown"),          # not in the user's dialogs
        (dict(target=""), "forward.err_no_target"),
        (dict(target="11"), "forward.err_target_type"),               # private chat as target
        (dict(target="-100"), "forward.err_target_in_sources"),
        (dict(keywords="", link_domains=""), "forward.err_no_condition"),
        (dict(link_domains="bad_domain!"), "forward.err_bad_domain"),
        (dict(keywords="x" * 101), "forward.err_keyword_too_long"),
        (dict(mode="teleport"), "settings.invalid"),
    ]
    from tgdl.i18n import get_translator
    await web.get("/lang/en")
    for override, code in cases:
        r = await web.post("/forwards/save", data=form(token, **override))
        assert r.status_code == 400, override
        assert get_translator().t(code, "en").replace('"', "&#34;") in r.text, (override, code)
    assert await app.forward_repo.list_rules() == []
    # Saved Messages is an allowed target
    r = await web.post("/forwards/save", data=form(token, target="99"))
    assert r.status_code == 303


async def test_chat_picker(web, app, with_password) -> None:  # noqa: F811
    setup_dialogs(app)
    await logged_in(web)
    html = (await web.get("/forwards/chats", params={"role": "target"})).text
    assert 'data-pick="target"' in html and "王小明" not in html          # private chats not targets
    assert 'data-chat-title="News &lt;b&gt;channel&lt;/b&gt;"' in html   # attribute escaped
    html = (await web.get("/forwards/chats", params={"role": "source", "q": "小明"})).text
    assert 'data-pick="source" data-chat-id="11"' in html


async def test_history_pause_resume_retry(web, app, with_password) -> None:  # noqa: F811
    setup_dialogs(app)
    token = await logged_in(web)
    await web.post("/forwards/save", data=form(token))
    rule = (await app.forward_repo.list_rules())[0]
    fid = await app.forward_repo.enqueue(rule, -100, "News", [1], "4K <script>alert(1)</script>")
    await app.forward_repo.mark_failed(fid, "forwards_restricted")
    await web.get("/lang/zh-TW")
    page = (await web.get("/forwards", params={"tab": "history"})).text
    assert "來源限制轉發" in page and "&lt;script&gt;" in page and "<script>alert" not in page
    r = await web.post(f"/forwards/history/{fid}/retry", data={"csrf_token": token})
    assert "ok=job_requeued" in r.headers["location"]
    assert (await app.forward_repo.counts()).get("pending") == 1

    await web.post("/forwards/pause", data={"csrf_token": token})
    assert app.forwarder.paused == "manual"
    assert "轉發已暫停" in (await web.get("/")).text                  # banner on other pages
    await web.post("/forwards/resume", data={"csrf_token": token})
    assert app.forwarder.paused == ""
    assert (await web.post("/forwards/pause")).status_code == 403    # CSRF


async def test_end_to_end_message_forwarded(web, app, with_password) -> None:  # noqa: F811
    setup_dialogs(app)
    token = await logged_in(web)
    await web.post("/forwards/save", data=form(token, keywords="", link_domains="github.com"))
    await app.settings.update({"forward_min_interval": 1})
    app.forwarder.start()
    from telethon.tl.types import MessageEntityTextUrl
    msg = app.client.add(-200, make_text_message(5, "看這個專案", entities=[
        MessageEntityTextUrl(offset=0, length=3, url="https://github.com/josch/x")]))
    await app.forwarder.handle_message(-200, msg)
    from fakes import wait_until
    await wait_until(lambda: len(app.client.forwarded) == 1, timeout=5)
    assert app.client.forwarded[0]["to"] == -900 and app.client.forwarded[0]["from"] == -200
    html = (await web.get("/forwards", params={"tab": "history", "q": "專案"})).text
    assert "已轉發" in html and re.search(r"Tech group\s*→\s*My archive", html)
