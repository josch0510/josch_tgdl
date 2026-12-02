"""Unfinished downloads live in a separate temp directory."""
import errno
import os
import stat
from pathlib import Path

import pytest

from fakes import FakeClient, make_message, wait_until
from tgdl import systemd
from tgdl.config import ConfigError, load_config
from tgdl.downloader import download
from tgdl.downloader.download import download_to_file


async def submit(app, msg_id):
    msg = app.client.add(-1, make_message(msg_id))
    jid, _ = await app.queue.submit(chat_id=-1, chat_title="Chan", message=msg, source="live", monitor=None)
    return jid


async def test_nothing_in_download_dir_while_downloading(app, base_dir) -> None:
    app.client.gate.clear()
    jid = await submit(app, 1)
    app.pool.start()
    await wait_until(lambda: app.client.concurrent == 1)
    assert [p.name for p in app.cfg.temp_dir.iterdir()] == [f"job-{jid}.part"]
    assert not [p for p in base_dir.rglob("*") if p.is_file()]      # no temp file next to downloads
    assert not app.cfg.temp_dir.is_relative_to(base_dir)
    app.client.gate.set()
    await wait_until(lambda: _done(app, jid))
    files = [p for p in base_dir.rglob("*") if p.is_file()]
    assert [p.name for p in files] == ["1_file.bin"] and not list(app.cfg.temp_dir.iterdir())


async def _done(app, jid):
    return (await app.repo.get_job(jid))["status"] == "done"


async def test_cross_filesystem_move(tmp_path: Path, monkeypatch) -> None:
    """Temp dir on another disk: os.replace fails with EXDEV -> copy + atomic rename."""
    real_replace = os.replace
    calls = []

    def replace(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        if str(src).endswith(".part"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(download.os, "replace", replace)
    temp = tmp_path / "temp"
    old = os.umask(0o022)
    try:
        final, size = await download_to_file(FakeClient(), make_message(1), tmp_path / "dl" / "a.bin",
                                             expected_size=1000, part=temp / "job-1.part")
    finally:
        os.umask(old)
    assert final == tmp_path / "dl" / "a.bin" and final.read_bytes() == b"x" * 1000
    assert calls[-1] == (".a.bin.tgdl-copy", "a.bin")                   # atomic publish
    assert not (temp / "job-1.part").exists()
    assert [p.name for p in (tmp_path / "dl").iterdir()] == ["a.bin"]   # no hidden copy left
    assert stat.S_IMODE(final.stat().st_mode) == 0o640


async def test_failed_copy_leaves_no_hidden_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(download.os, "replace",
                        lambda s, d: (_ for _ in ()).throw(OSError(errno.EXDEV, "x")))
    monkeypatch.setattr(download.shutil, "copyfileobj",
                        lambda *a, **k: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")))
    with pytest.raises(OSError):
        await download_to_file(FakeClient(), make_message(1), tmp_path / "dl" / "a.bin",
                               expected_size=1000, part=tmp_path / "t" / "job-1.part")
    assert not [p for p in (tmp_path / "dl").iterdir()]


async def test_startup_sweep_keeps_parts_of_queued_jobs(app) -> None:
    from tgdl.app import sweep_temp_dir
    assert await sweep_temp_dir(app.cfg, app.repo) == 0          # missing directory is fine
    app.cfg.temp_dir.mkdir(parents=True)
    jid = await submit(app, 1)
    keep = app.cfg.temp_dir / f"job-{jid}.part"
    keep.write_bytes(b"x")
    await app.repo.set_part_path(jid, str(keep))
    orphan = app.cfg.temp_dir / "job-999.part"
    orphan.write_bytes(b"x")
    other = app.cfg.temp_dir / "notes.txt"            # not ours: untouched
    other.write_text("x")
    assert await sweep_temp_dir(app.cfg, app.repo) == 1
    assert keep.exists() and not orphan.exists() and other.exists()


def test_config_temp_dir(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"ALLOWED_BASE_DIRS={tmp_path}/dl\n")
    cfg = load_config(tmp_path)
    assert cfg.temp_dir == tmp_path.resolve() / "data" / "partial"
    (tmp_path / ".env").write_text(f"ALLOWED_BASE_DIRS={tmp_path}/dl\nTEMP_DIR={tmp_path}/ssd/tmp\n")
    cfg = load_config(tmp_path)
    assert cfg.temp_dir == tmp_path.resolve() / "ssd" / "tmp"
    cfg.prepare_dirs()
    assert stat.S_IMODE(cfg.temp_dir.stat().st_mode) == 0o700
    unit = systemd.render_unit(cfg, system=True, user="u", lang="en", exe=Path("/x/tgdl"))
    assert str(cfg.temp_dir) in [l for l in unit.splitlines() if l.startswith("ReadWritePaths=")][0]
    (tmp_path / ".env").write_text("TEMP_DIR=relative/tmp\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path)
