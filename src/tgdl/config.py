"""Static configuration from .env (secrets, bind address, allowed roots)."""

from __future__ import annotations

import functools
import logging
import os
import socket
import stat
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

log = logging.getLogger("tgdl.config")


class ConfigError(Exception):
    """Configuration problem. ``code`` is an i18n key."""

    def __init__(self, code: str, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.params = params


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        path.chmod(0o700)


def ensure_private_file(path: Path) -> bool:
    """chmod 600 if group/other have any access. Returns True if changed."""
    if path.exists() and stat.S_IMODE(path.stat().st_mode) & 0o077:
        path.chmod(0o600)
        return True
    return False


@functools.lru_cache(maxsize=1)
def local_host_names() -> tuple[str, ...]:
    """This machine's host name, e.g. "debian", plus its FQDN if different."""
    names: set[str] = set()
    try:
        short = socket.gethostname().strip().lower()
        if short:
            names.add(short)
            names.add(short.split(".")[0])
        fqdn = socket.getfqdn(short).strip().lower() if short else ""
        if fqdn and "." in fqdn and not fqdn.startswith("localhost"):
            names.add(fqdn)
    except OSError:
        pass
    return tuple(sorted(n for n in names if n and n != "localhost"))


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class AppConfig:
    home: Path
    api_id: int | None
    api_hash: str | None = field(repr=False)
    allowed_base_dirs: tuple[Path, ...]
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    cookie_secure: bool = False
    extra_hosts: tuple[str, ...] = ()
    temp_dir_override: Path | None = None

    @property
    def temp_dir(self) -> Path:
        """Where unfinished downloads (.part) are written; never inside the
        download directories unless configured so (TEMP_DIR in .env)."""
        return self.temp_dir_override or self.data_dir / "partial"

    @property
    def allowed_hosts(self) -> list[str]:
        """Host names the web UI answers to (DNS-rebinding guard). IP
        addresses are always accepted separately. The machine's own host
        name is included: an attacker cannot make a victim's browser use it
        for their own site."""
        hosts = {"localhost", "127.0.0.1", "::1", "[::1]", *self.extra_hosts, *local_host_names()}
        if self.web_host not in ("0.0.0.0", "::", ""):
            hosts.add(self.web_host.lower())
        return sorted(hosts)

    @property
    def env_path(self) -> Path:
        return self.home / ".env"

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def session_path(self) -> Path:
        # Telethon appends ".session"
        return self.data_dir / "tgdl"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tgdl.db"

    @property
    def part_roots(self) -> tuple[Path, ...]:
        """Where partial files may live: the temp directory, plus the download
        roots (partial files of older versions were written next to the
        download)."""
        return (Path(os.path.realpath(self.temp_dir)), *self.allowed_base_dirs)

    def require_api(self) -> tuple[int, str]:
        if not self.api_id or not self.api_hash:
            raise ConfigError("config.missing_api")
        return self.api_id, self.api_hash

    def prepare_dirs(self) -> None:
        ensure_private_dir(self.data_dir)
        ensure_private_dir(self.logs_dir)
        ensure_private_dir(self.temp_dir)


def load_config(home: Path | None = None) -> AppConfig:
    home = (home or Path(os.environ.get("TGDL_HOME") or Path.cwd())).resolve()
    env_file = home / ".env"
    values: dict[str, str | None] = {}
    if env_file.exists():
        if ensure_private_file(env_file):
            log.warning("Fixed permissions of .env to 600")
        values = dict(dotenv_values(env_file))
    # Real environment variables override .env
    for k in ("API_ID", "API_HASH", "ALLOWED_BASE_DIRS", "WEB_HOST", "WEB_PORT", "COOKIE_SECURE",
              "ALLOWED_HOSTS", "TEMP_DIR"):
        if os.environ.get(k):
            values[k] = os.environ[k]

    api_id_raw = (values.get("API_ID") or "").strip()
    try:
        api_id = int(api_id_raw) if api_id_raw else None
    except ValueError as exc:
        raise ConfigError("config.bad_api_id") from exc

    roots_raw = (values.get("ALLOWED_BASE_DIRS") or "").strip()
    roots: list[Path] = []
    for part in roots_raw.split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        p = Path(part).expanduser()
        if not p.is_absolute():
            raise ConfigError("config.base_dir_not_absolute", path=part)
        roots.append(Path(os.path.realpath(p)))
    if not roots:
        roots = [Path(os.path.realpath(Path.home() / "tgdl-downloads"))]

    try:
        port = int(values.get("WEB_PORT") or 8080)
    except ValueError as exc:
        raise ConfigError("config.bad_port") from exc

    temp_raw = (values.get("TEMP_DIR") or "").strip()
    temp_dir = None
    if temp_raw:
        tp = Path(temp_raw).expanduser()
        if not tp.is_absolute():
            raise ConfigError("config.temp_dir_not_absolute", path=temp_raw)
        temp_dir = Path(os.path.realpath(tp))

    return AppConfig(
        home=home,
        api_id=api_id,
        api_hash=(values.get("API_HASH") or "").strip() or None,
        allowed_base_dirs=tuple(roots),
        web_host=(values.get("WEB_HOST") or "127.0.0.1").strip(),
        web_port=port,
        cookie_secure=_bool(values.get("COOKIE_SECURE")),
        extra_hosts=tuple(h.strip().lower() for h in (values.get("ALLOWED_HOSTS") or "").split(",")
                          if h.strip()),
        temp_dir_override=temp_dir,
    )
