"""Download rate limits: total and per download."""
import asyncio
from pathlib import Path

import pytest

from fakes import FakeTelegram, make_message, wait_until
from test_web import logged_in, with_password  # noqa: F401
from tgdl.downloader import download
from tgdl.downloader.download import download_to_file
from tgdl.downloader.ratelimit import RateLimiter


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


async def test_limiter_steady_rate() -> None:
    ft = FakeTime()
    rate = {"v": 1000}
    lim = RateLimiter(lambda: rate["v"], clock=ft.clock, sleep=ft.sleep)
    for _ in range(10):
        await lim.consume(500)                 # 5000 bytes at 1000 B/s
    assert sum(ft.slept) == pytest.approx(5.0)  # 5000 bytes at 1000 B/s, no burst


async def test_limiter_unlimited_and_live_change() -> None:
    ft = FakeTime()
    rate = {"v": 0}
    lim = RateLimiter(lambda: rate["v"], clock=ft.clock, sleep=ft.sleep)
    for _ in range(5):
        await lim.consume(10_000_000)
    assert ft.slept == []                       # 0 = unlimited
    rate["v"] = 2000                            # changed in the settings while running
    for _ in range(4):
        await lim.consume(1000)
    assert sum(ft.slept) == pytest.approx(2.0)


async def test_throttle_counts_only_downloaded_bytes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(download, "RESUME_ALIGN", 256)
    seen: list[int] = []

    async def throttle(n: int) -> None:
        seen.append(n)

    client = FakeTelegram(payload=bytes(range(256)) * 4)          # 1024 bytes
    msg = client.add(-1, make_message(1, size=1024))
    await download_to_file(client, msg, tmp_path / "a.bin", expected_size=1024, throttle=throttle)
    assert sum(seen) == 1024
    # resume: 512 bytes already on disk -> only the remaining 512 are throttled
    part = tmp_path / "b.bin.part"
    part.write_bytes(client.payload[:600])
    seen.clear()
    await download_to_file(client, msg, tmp_path / "b.bin", expected_size=1024, throttle=throttle,
                           resume_from=part)
    assert sum(seen) == 1024 - 512 and (tmp_path / "b.bin").read_bytes() == client.payload


async def _run_two(app, limits: dict) -> float:
    await app.settings.update({"concurrency": 2, **limits})
    app.client.payload = b"x" * 1000
    for i in (1, 2):
        msg = app.client.add(-1, make_message(i, size=1000))
        await app.queue.submit(chat_id=-1, chat_title="c", message=msg, source="live", monitor=None)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    app.pool.start()
    await wait_until(lambda: len(app.client.downloads) == 2, timeout=10)
    return loop.time() - t0


async def test_total_limit_is_shared(app) -> None:
    # 2 x 1000 bytes at 1000 B/s in total: ~2 s
    elapsed = await _run_two(app, {"download_limit_total": 1000})
    assert 1.8 <= elapsed < 3.2


async def test_per_download_limit_applies_to_each(app) -> None:
    # each file 1000 bytes at 400 B/s, in parallel: ~2.5 s, not 5 s
    elapsed = await _run_two(app, {"download_limit_per": 400})
    assert 2.3 <= elapsed < 3.7


async def test_settings_form_and_dashboard(web, app, with_password) -> None:  # noqa: F811
    token = await logged_in(web)
    s = app.settings.all()
    data = {"csrf_token": token, "default_dir": s["default_dir"], "concurrency": "3",
            "path_template": s["path_template"], "timezone": s["timezone"], "language": "zh-TW",
            "default_media_types": s["default_media_types"], "mime": "image/ = Photos",
            "resume_downloads": "1", "default_direction": "all",
            "forward_min_interval": "5", "forward_hourly_limit": "60",
            "download_limit_total": "2.5", "download_limit_per": ""}
    data.update({f"kind_{k}": v for k, v in s["category_map"]["kinds"].items()})
    data.update({f"ext_{c}": ", ".join(e) for c, e in s["category_map"]["extensions"].items()})
    r = await web.post("/settings", data=data)
    assert r.status_code == 303
    assert app.settings.get("download_limit_total") == int(2.5 * 1024 * 1024)
    assert app.settings.get("download_limit_per") == 0
    form = (await web.get("/settings")).text
    assert 'name="download_limit_total" value="2.5"' in form
    await web.get("/lang/zh-TW")
    dash = (await web.get("/partials/dashboard")).text
    assert "速率限制： 總計 2.5 MB/s" in dash
    r = await web.post("/settings", data={**data, "download_limit_per": "-1"})
    assert r.status_code == 400
    r = await web.post("/settings", data={**data, "download_limit_per": "abc"})
    assert r.status_code == 400



async def test_chained_limiters_do_not_exceed_the_tighter_one() -> None:
    """Regression: waiting in the total limiter looked like idle time to the
    per-file limiter, which then granted burst credit again on every chunk."""
    ft = FakeTime()
    per = RateLimiter(lambda: 500, clock=ft.clock, sleep=ft.sleep)
    total = RateLimiter(lambda: 400, clock=ft.clock, sleep=ft.sleep)
    for _ in range(20):
        await per.consume(100)
        await total.consume(100)
    assert 2000 / (ft.now - 100.0) <= 400 * 1.001   # the total (tighter) limit holds
