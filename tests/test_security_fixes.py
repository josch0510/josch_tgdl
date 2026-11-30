"""Regression tests for the security review findings."""
import logging
import os
import stat
from pathlib import Path

import pytest

from fakes import FakeClient, make_message
from tgdl.downloader.download import download_to_file
from tgdl.downloader.pipeline import Pipeline
from tgdl.logging_setup import escape_controls, log_event, setup_logging
from tgdl.logreader import read_log
from tgdl.web import security
from tgdl.web.security import LoginLimiter


# 1. log forging (CWE-117) ------------------------------------------------
@pytest.mark.parametrize("raw, escaped", [
    ("a\nb", "a\\nb"), ("a\r\nb", "a\\r\\nb"), ("t\tx", "t\\tx"), ("\x1b[31m", "\\x1b[31m"),
    ("x y", "x\\u2028y"), ("y\x85", "y\\x85"), ("中文 ok", "中文 ok"),
])
def test_escape_controls(raw, escaped) -> None:
    assert escape_controls(raw) == escaped


FORGED = ("report.pdf\n2026-11-29 03:00:00,000 | INFO | chat=- | msg_id=- | "
          "action=login_success | reason=- | forged")


async def test_telegram_filename_cannot_forge_log_lines(cfg, repo, settings) -> None:
    setup_logging(cfg.logs_dir, console=False)
    await Pipeline(cfg, repo, settings).consider(chat_id=-1, chat_title="G", source="live", monitor=None,
                                                 message=make_message(1, name=FORGED))
    entries = read_log(cfg.logs_dir / "tgdl.log", lines=100)
    assert len(entries) == 1 and "\\n2026-11-29" in entries[0].text
    assert not any(e.text.startswith("2026-11-29 03:00") for e in entries)


def test_structured_fields_and_audit_escaped(tmp_path) -> None:
    setup_logging(tmp_path, console=False)
    log_event(logging.getLogger("tgdl.t"), logging.WARNING, "x", "m", reason="bad\nINFO | forged")
    from tgdl.logging_setup import audit
    audit("login_failed", "", user="evil\nuser", ip="1.2.3.4")
    for name in ("tgdl", "tgdl_audit"):
        for h in logging.getLogger(name).handlers:
            h.flush()
    app_log = (tmp_path / "tgdl.log").read_text().splitlines()
    audit_log = (tmp_path / "audit.log").read_text().splitlines()
    assert len(app_log) == 1 and "reason=bad\\nINFO | forged" in app_log[0]
    assert len(audit_log) == 1 and "user=evil\\nuser" in audit_log[0]


def test_tracebacks_keep_line_breaks(tmp_path) -> None:
    setup_logging(tmp_path, console=False)
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("tgdl.t").exception("failed")
    for h in logging.getLogger("tgdl").handlers:
        h.flush()
    text = (tmp_path / "tgdl.log").read_text()
    assert "Traceback (most recent call last):\n" in text and "ValueError: boom" in text


# 2. private file modes ----------------------------------------------------
async def test_download_modes(tmp_path) -> None:
    old = os.umask(0o022)
    try:
        root = tmp_path / "root"
        root.mkdir(mode=0o755)
        final, _ = await download_to_file(FakeClient(), make_message(1), root / "王小明" / "Photos" / "a.jpg",
                                          expected_size=1000)
    finally:
        os.umask(old)
    mode = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
    assert mode(root / "王小明") == 0o750 and mode(root / "王小明" / "Photos") == 0o750
    assert mode(final) == 0o640
    assert mode(root) == 0o755                      # existing directories are not changed


async def test_stricter_umask_is_respected(tmp_path) -> None:
    old = os.umask(0o077)
    try:
        final, _ = await download_to_file(FakeClient(), make_message(1), tmp_path / "x" / "a.jpg",
                                          expected_size=1000)
    finally:
        os.umask(old)
    assert stat.S_IMODE(final.stat().st_mode) == 0o600


# 3. global lockout cannot lock out the SSH tunnel ---------------------------
async def test_lan_attacker_cannot_lock_out_loopback(repo, monkeypatch) -> None:
    limiter = LoginLimiter(repo)
    for i in range(security.GLOBAL_MAX_FAILURES):
        await limiter.record_failure(f"192.168.1.{i % 4 + 10}")   # several LAN IPs
    assert await limiter.locked_until("192.168.1.99") is not None   # other LAN IPs: globally locked
    assert await limiter.locked_until("127.0.0.1") is None          # tunnel: still usable
    assert await limiter.locked_until("::1") is None


async def test_loopback_has_its_own_limit(repo) -> None:
    limiter = LoginLimiter(repo)
    for _ in range(security.IP_MAX_FAILURES):
        await limiter.record_failure("127.0.0.1")
    assert await limiter.locked_until("127.0.0.1") is not None
    assert await repo.get_login_failure("global") is None           # loopback never counts globally
