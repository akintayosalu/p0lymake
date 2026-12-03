"""RN2: logging setup. Plan: docs/plans/phase1-runner.md step RN2."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path
from uuid import UUID

import pytest

from polymake.runner import RunnerConfig, configure_logging

RUN_ID = UUID("abcdef12-0000-4000-8000-000000000000")
LINE = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z INFO polymake\.discovery run=[0-9a-f]{8} "
)
NOISY = ("httpx", "httpcore", "websockets")


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    saved = {n: logging.getLogger(n).level for n in NOISY}
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    for n, lv in saved.items():
        logging.getLogger(n).setLevel(lv)


def _file_handlers() -> list[logging.Handler]:
    return [h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)]


def _stream_handlers() -> list[logging.Handler]:
    return [
        h
        for h in logging.getLogger().handlers
        if type(h).__name__ != "LogCaptureHandler"
        and isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]


def _setup(tmp_path: Path, **kw: object) -> tuple[object, Path]:
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    cfg = RunnerConfig.model_validate(kw)
    return configure_logging(cfg, log_dir=log_dir, run_id=RUN_ID), log_dir / "polymake.log"


def test_info_record_once_in_file_and_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    teardown, path = _setup(tmp_path)
    logging.getLogger("polymake.discovery").info("hello")
    teardown()  # type: ignore[operator]
    file_lines = [ln for ln in path.read_text().splitlines() if "hello" in ln]
    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if "hello" in ln]
    assert len(file_lines) == 1
    assert len(err_lines) == 1
    assert LINE.match(file_lines[0])
    assert LINE.match(err_lines[0])
    assert "run=abcdef12 hello" in file_lines[0]


@pytest.mark.parametrize(("level", "kept"), [("INFO", False), ("DEBUG", True)])
def test_debug_filtering(tmp_path: Path, level: str, kept: bool) -> None:
    teardown, path = _setup(tmp_path, log_level=level)
    logging.getLogger("polymake.x").debug("dbg-marker")
    teardown()  # type: ignore[operator]
    assert ("dbg-marker" in path.read_text()) is kept


def test_noisy_libraries_capped_at_warning(tmp_path: Path) -> None:
    teardown, path = _setup(tmp_path)
    for name in ("httpx", "websockets"):
        logging.getLogger(name).info(f"{name}-info")
        logging.getLogger(name).warning(f"{name}-warn")
    teardown()  # type: ignore[operator]
    text = path.read_text()
    assert "httpx-info" not in text
    assert "websockets-info" not in text
    assert "httpx-warn" in text
    assert "websockets-warn" in text


def test_rotation_keeps_configured_backups(tmp_path: Path) -> None:
    teardown, path = _setup(tmp_path, log_max_bytes=1024, log_backups=2)
    log = logging.getLogger("polymake.discovery")
    for i in range(100):
        log.info("x" * 100 + str(i))  # ~10 KB total
    teardown()  # type: ignore[operator]
    names = sorted(p.name for p in path.parent.iterdir())
    assert names == ["polymake.log", "polymake.log.1", "polymake.log.2"]


def test_configure_is_idempotent(tmp_path: Path) -> None:
    teardown, _ = _setup(tmp_path)
    teardown2, _ = _setup(tmp_path)
    assert len(_file_handlers()) == 1
    assert len(_stream_handlers()) == 1
    teardown2()  # type: ignore[operator]
    teardown()  # type: ignore[operator]
    teardown3, _ = _setup(tmp_path)
    assert len(_file_handlers()) == 1
    assert len(_stream_handlers()) == 1
    teardown3()  # type: ignore[operator]


def test_teardown_closes_file(tmp_path: Path) -> None:
    teardown, path = _setup(tmp_path)
    (fh,) = _file_handlers()
    logging.getLogger("polymake.x").info("x")
    teardown()  # type: ignore[operator]
    assert _file_handlers() == []
    assert _stream_handlers() == []
    assert fh.stream is None or fh.stream.closed  # type: ignore[attr-defined]
    path.unlink()
    assert not path.exists()
