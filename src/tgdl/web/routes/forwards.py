"""Forwarding rules (keywords / links -> another chat) and forward history."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from ...core.categories import CATEGORIES
from ...core.matching import (
    KEYWORD_MODES, MAX_DOMAINS, MAX_KEYWORD_LEN, MAX_KEYWORDS, parse_domains, parse_keywords,
)
from ...downloader.flood import FLOOD_ERRORS
from ...storage.forward_repo import FORWARD_MODES, RuleData
from ...telegram.client import DialogCache
from ..common import audit_web, core, current_url, redirect, render, require_csrf, require_session
from ..pagination import get_pager
from ..security import Session

router = APIRouter()

TARGET_TYPES = ("channel", "group", "saved")
MAX_SOURCES = 50
MAX_NAME = 100
STATUSES = ("pending", "running", "done", "failed")


def _back(value: Any) -> str:
    target = str(value or "/forwards")
    return target if target.startswith("/forwards") and not target.startswith("//") else "/forwards"


# --------------------------------------------------------------- list
@router.get("/forwards")
async def forwards_page(request: Request, _s: Session = Depends(require_session)) -> Response:
    app = core(request)
    tab = request.query_params.get("tab", "rules")
    tab = tab if tab in ("rules", "history") else "rules"
    ctx: dict[str, Any] = {"tab": tab, "back": current_url(request),
                           "counts": await app.forward_repo.counts(),
                           "paused": app.forwarder.paused, "rules_all": app.forwarder.rules}
    if tab == "rules":
        pager = get_pager(request, "forward_rules", "r_")
        ctx.update(rules=pager.slice(await app.forward_repo.list_rules()), pager=pager)
    else:
        qp = request.query_params
        status = qp.get("status", "") if qp.get("status", "") in STATUSES else ""
        try:
            rule_id = int(qp["rule"]) if qp.get("rule") else None
        except ValueError:
            rule_id = None
        query = qp.get("q", "")[:200].strip()
        pager = get_pager(request, "forward_history", "f_")
        rows, total = await app.forward_repo.search(status=status, rule_id=rule_id, query=query,
                                                    limit=pager.per_page, offset=pager.offset)
        pager.set_total(total)
        if not rows and total:
            rows, _ = await app.forward_repo.search(status=status, rule_id=rule_id, query=query,
                                                    limit=pager.per_page, offset=pager.offset)
        ctx.update(history=rows, pager=pager,
                   filters={"status": status, "rule": rule_id, "q": query}, statuses=STATUSES)
    return render(request, "forwards.html", **ctx)


# ---------------------------------------------------------- chat picker
@router.get("/forwards/chats")
async def chat_picker(request: Request, q: str = "", role: str = "source",
                      _s: Session = Depends(require_session)) -> Response:
    app = core(request)
    role = role if role in ("source", "target") else "source"
    error = None
    items: list = []
    try:
        items = DialogCache.search(await app.dialogs.get(), q[:100])
    except FLOOD_ERRORS:
        error = "monitors.dialogs_flood"
    except Exception:  # noqa: BLE001
        error = "monitors.dialogs_failed"
    if role == "target":
        items = [c for c in items if c.chat_type in TARGET_TYPES]
    pager = get_pager(request, "forward_picker")
    return render(request, "partials/chat_picker.html", items=pager.slice(items), pager=pager,
                  role=role, error=error, query={"q": q, "role": role})


# ---------------------------------------------------------------- form
def _empty_values() -> dict[str, Any]:
    return {"id": None, "name": "", "enabled": True, "sources": [], "target": None,
            "keywords": "", "keyword_mode": "any", "require_link": False, "link_domains": "",
            "mode": "forward", "categories": []}


def _values_from_rule(r: dict[str, Any]) -> dict[str, Any]:
    return {"id": r["id"], "name": r["name"], "enabled": r["enabled"], "sources": r["sources"],
            "target": {"chat_id": r["target_chat_id"], "title": r["target_title"],
                       "chat_type": r["target_type"]},
            "keywords": "\n".join(r["keywords"]), "keyword_mode": r["keyword_mode"],
            "require_link": r["require_link"], "link_domains": "\n".join(r["link_domains"]),
            "mode": r["mode"], "categories": r.get("categories") or []}


def _form(request: Request, values: dict[str, Any], back: str, error: str | None = None,
          detail: str = "", status_code: int = 200) -> Response:
    return render(request, "forward_form.html", status_code=status_code, v=values, back=back,
                  error=error, error_detail=detail, modes=FORWARD_MODES, keyword_modes=KEYWORD_MODES,
                  categories=CATEGORIES)


@router.get("/forwards/new")
async def new_rule(request: Request, _s: Session = Depends(require_session)) -> Response:
    return _form(request, _empty_values(), _back(request.query_params.get("back")))


@router.get("/forwards/{rule_id}/edit")
async def edit_rule(request: Request, rule_id: int, _s: Session = Depends(require_session)) -> Response:
    rule = await core(request).forward_repo.get_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404)
    return _form(request, _values_from_rule(rule), _back(request.query_params.get("back")))


async def _parse(request: Request, form: Any) -> tuple[dict[str, Any], RuleData | None, str | None, str]:
    """Validate the rule form. Returns (values for re-render, data, error, detail)."""
    app = core(request)
    try:
        await app.dialogs.get()
    except Exception:  # noqa: BLE001 - use whatever is cached
        pass

    def chat(raw: Any) -> dict[str, Any] | None:
        try:
            c = app.dialogs.find(int(str(raw)))
        except ValueError:
            return None
        return {"chat_id": c.chat_id, "title": c.title, "chat_type": c.chat_type} if c else None

    raw_sources = [str(x) for x in form.getlist("source")]
    sources: list[dict[str, Any]] = []
    unknown = False
    for raw in dict.fromkeys(raw_sources):
        c = chat(raw)
        if c is None:
            unknown = True
        else:
            sources.append(c)
    target = chat(form.get("target")) if form.get("target") else None
    keywords = parse_keywords(str(form.get("keywords", "")))
    domains, bad_domains = parse_domains(str(form.get("link_domains", "")))
    values = {
        "id": form.get("rule_id") or None,
        "name": str(form.get("name", "")).strip(),
        "enabled": form.get("enabled") == "1",
        "sources": sources, "target": target,
        "keywords": str(form.get("keywords", "")), "keyword_mode": str(form.get("keyword_mode", "any")),
        "require_link": form.get("require_link") == "1" or bool(domains),
        "link_domains": str(form.get("link_domains", "")), "mode": str(form.get("mode", "forward")),
        "categories": [c for c in CATEGORIES if c in form.getlist("categories")],
    }

    def fail(code: str, detail: str = "") -> tuple[dict[str, Any], None, str, str]:
        return values, None, code, detail

    if not values["name"] or len(values["name"]) > MAX_NAME:
        return fail("forward.err_name")
    if unknown:
        return fail("forward.err_chat_unknown")
    if not sources:
        return fail("forward.err_no_source")
    if len(sources) > MAX_SOURCES:
        return fail("forward.err_too_many_sources")
    if target is None:
        return fail("forward.err_no_target" if not form.get("target") else "forward.err_chat_unknown")
    if target["chat_type"] not in TARGET_TYPES:
        return fail("forward.err_target_type")
    if any(s["chat_id"] == target["chat_id"] for s in sources):
        return fail("forward.err_target_in_sources")
    if len(keywords) > MAX_KEYWORDS:
        return fail("forward.err_too_many_keywords")
    if any(len(k) > MAX_KEYWORD_LEN for k in keywords):
        return fail("forward.err_keyword_too_long")
    if bad_domains:
        return fail("forward.err_bad_domain", ", ".join(bad_domains[:5]))
    if len(domains) > MAX_DOMAINS:
        return fail("forward.err_too_many_domains")
    if values["keyword_mode"] not in KEYWORD_MODES or values["mode"] not in FORWARD_MODES:
        return fail("settings.invalid")
    if not keywords and not values["require_link"] and not values["categories"]:
        return fail("forward.err_no_condition")
    data = RuleData(name=values["name"], sources=sources, target_chat_id=target["chat_id"],
                    target_title=target["title"], target_type=target["chat_type"], keywords=keywords,
                    keyword_mode=values["keyword_mode"], require_link=values["require_link"],
                    link_domains=domains, mode=values["mode"], enabled=values["enabled"],
                    categories=values["categories"])
    return values, data, None, ""


@router.post("/forwards/save")
async def save_rule(request: Request, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    form = await request.form()
    back = _back(form.get("back"))
    rule_id = None
    if form.get("rule_id"):
        try:
            rule_id = int(str(form.get("rule_id")))
        except ValueError:
            raise HTTPException(status_code=400) from None
        if await app.forward_repo.get_rule(rule_id) is None:
            raise HTTPException(status_code=404)
    values, data, error, detail = await _parse(request, form)
    if data is None:
        return _form(request, values, back, error, detail, status_code=400)
    if rule_id is None:
        rule_id = await app.forward_repo.create_rule(data)
        action = "forward_rule_add"
    else:
        await app.forward_repo.update_rule(rule_id, data)
        action = "forward_rule_edit"
    await app.forwarder.load()
    audit_web(request, action,
              f"rule={rule_id} name={data.name!r} sources={[s['chat_id'] for s in data.sources]} "
              f"target={data.target_chat_id} mode={data.mode} keywords={len(data.keywords)} "
              f"link={data.require_link} domains={data.link_domains} categories={data.categories} "
              f"enabled={data.enabled}")
    return redirect(back, ok="forward_saved")


@router.post("/forwards/{rule_id}/toggle")
async def toggle_rule(request: Request, rule_id: int, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    rule = await app.forward_repo.get_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404)
    await app.forward_repo.set_rule_enabled(rule_id, not rule["enabled"])
    await app.forwarder.load()
    audit_web(request, "forward_rule_enable" if not rule["enabled"] else "forward_rule_disable",
              f"rule={rule_id}")
    return redirect(_back((await request.form()).get("back")),
                    ok="forward_enabled" if not rule["enabled"] else "forward_disabled")


@router.post("/forwards/{rule_id}/delete")
async def delete_rule(request: Request, rule_id: int, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    if await app.forward_repo.get_rule(rule_id) is None:
        raise HTTPException(status_code=404)
    await app.forward_repo.delete_rule(rule_id)
    await app.forwarder.load()
    audit_web(request, "forward_rule_remove", f"rule={rule_id}")
    return redirect(_back((await request.form()).get("back")), ok="forward_removed")


@router.post("/forwards/pause")
async def pause_all(request: Request, _s: Session = Depends(require_csrf)) -> Response:
    await core(request).forwarder.pause("manual")
    audit_web(request, "forward_pause")
    return redirect(_back((await request.form()).get("back")), ok="forward_paused")


@router.post("/forwards/resume")
async def resume_all(request: Request, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    previous = app.forwarder.paused
    await app.forwarder.resume()
    audit_web(request, "forward_resume", f"was={previous or '-'}")
    return redirect(_back((await request.form()).get("back")), ok="forward_resumed")


@router.post("/forwards/history/{forward_id}/retry")
async def retry_forward(request: Request, forward_id: int, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    back = _back((await request.form()).get("back"))
    if not await app.forward_repo.retry_failed(forward_id):
        return redirect(back, err="job_not_failed")
    app.forwarder.wake()
    audit_web(request, "forward_retry", f"forward={forward_id}")
    return redirect(back, ok="job_requeued")
