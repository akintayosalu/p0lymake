"""Helpers shared by the top-level commands (``runner``, ``wallets_cli``, ``signals_cli``).

Process plumbing only: wall clock, lock file, stderr logging, signal handling and TOML config
loading. Nothing here reads the environment.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import signal
import sys
import time
import tomllib
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

__all__ = [
    "FORCED_EXIT",
    "ConfigError",
    "SystemClock",
    "configure_stderr_logging",
    "load_model",
    "release_lock",
    "run_until_signalled",
    "take_lock",
    "validation_problems",
]

FORCED_EXIT = 130
_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_NOISY_LOGGERS = ("httpx", "httpcore")
_CONFIG_VERSION = 1
_M = TypeVar("_M", bound=BaseModel)


class ConfigError(ValueError):
    """A config could not be loaded. The message names the file and the field."""


class SystemClock:
    """Wall-clock UTC. Safe from any thread (the store reads it on its worker thread)."""

    def now(self) -> datetime:
        return datetime.now(UTC)


def validation_problems(e: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or '<root>'}: {err['msg']}"
        for err in e.errors()
    )


def load_model(path: Path, model: type[_M]) -> _M:
    """Load a TOML file into ``model``. ``config_version`` is optional; if set it must be int 1.
    Every problem raises ``ConfigError`` naming the file and the field."""
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"{path}: cannot read config: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML: {e}") from e
    version = data.pop("config_version", _CONFIG_VERSION)
    if type(version) is not int or version != _CONFIG_VERSION:
        raise ConfigError(f"{path}: config_version must be {_CONFIG_VERSION}, got {version!r}")
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"{path}: {validation_problems(e)}") from e


def take_lock(path: Path, log: logging.Logger) -> int | None:
    """``flock`` the lock file and write our pid into it; None (fd closed) on any failure."""
    fd = -1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.read(fd, 32).decode("ascii", "replace").strip() or "unknown"
            log.error("refusing to start: %s is held by pid %s", path, holder)
        else:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            return fd
    except OSError as e:
        log.error("refusing to start: cannot take the lock %s: %s", path, e)
    if fd >= 0:
        os.close(fd)
    return None


def release_lock(fd: int) -> None:
    """Empty the lock file (no stale pid), unlock and close."""
    try:
        os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def configure_stderr_logging(level: int = logging.INFO) -> Callable[[], None]:
    """``level`` and up to stderr, UTC timestamps; returns the teardown."""
    handler = logging.StreamHandler(sys.stderr)
    formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(name)s: %(message)s")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(level)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    def teardown() -> None:
        root.removeHandler(handler)
        root.setLevel(old_level)

    return teardown


async def run_until_signalled(
    work: Callable[[asyncio.Event], Coroutine[Any, Any, int]], log: logging.Logger
) -> int:
    """Run ``work(stop)`` under SIGINT/SIGTERM handlers.

    The first signal sets ``stop``; a second cancels the work (its ``finally`` blocks still
    run) and gives ``FORCED_EXIT``. The previous handlers are restored afterwards.
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    task = asyncio.create_task(work(stop), name="session")
    forced = False

    def on_signal(sig: signal.Signals) -> None:
        nonlocal forced
        if not stop.is_set():
            log.warning("%s: stopping (send it again to force the exit)", sig.name)
            stop.set()
        elif not forced:
            log.warning("%s again: forcing the exit; the store is still closed", sig.name)
            forced = True
            task.cancel()

    previous = {s: signal.getsignal(s) for s in _SIGNALS}
    for s in _SIGNALS:
        loop.add_signal_handler(s, on_signal, s)
    try:
        await asyncio.wait({task})
    finally:
        for s, handler in previous.items():
            loop.remove_signal_handler(s)
            if handler is not None:
                signal.signal(s, handler)
    return FORCED_EXIT if forced else task.result()
