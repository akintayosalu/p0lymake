"""RN5 criteria 1-5: the CLI entry point (plan docs/plans/phase1-runner.md).

Assumed interface (``polymake.runner``): ``main(argv=None) -> int`` that calls the module-level
``run_session(cfg, deps)`` (looked up at call time, so monkeypatching works), builds
``HttpGammaClient`` (async context manager) and ``WebsocketsTransport`` by those module names,
and installs SIGINT/SIGTERM via ``loop.add_signal_handler``.

Offline: HOME points at ``tmp_path`` so ``~/polymake-data`` is never created, socket connects
raise, and the fake ``run_session`` never touches a store file or the network. Real time is only
a hang guard.
"""

from __future__ import annotations

import asyncio
import json
import signal
import socket
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

import polymake.runner as runner

REPO_CONFIG = Path(__file__).resolve().parents[2] / "config" / "phase1.toml"
GUARD = 20.0


class _NoNetwork(Exception):
    pass


def _deny(*_a: Any, **_k: Any) -> Any:
    raise _NoNetwork("network access in an offline test")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    return home


class _FakeGamma:
    async def __aenter__(self) -> _FakeGamma:
        return self

    async def __aexit__(self, *_a: object) -> None:
        return None


def _fake_gamma(*_a: object, **_k: object) -> _FakeGamma:
    return _FakeGamma()


def _fake_ws(*_a: object, **_k: object) -> object:
    return object()


def _patch_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "HttpGammaClient", _fake_gamma, raising=False)
    monkeypatch.setattr(runner, "WebsocketsTransport", _fake_ws, raising=False)


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "cfg.toml"
    path.write_text(
        f'config_version = 1\ndata_dir = "{tmp_path / "data"}"\nmin_free_disk_gb = "0"\n'
    )
    return path


def test_missing_config_returns_2(
    tmp_path: Path,
    offline: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.main(["--config", "nope.toml"]) == 2
    assert "nope.toml" in capsys.readouterr().err
    assert list(offline.iterdir()) == []
    assert not (tmp_path / "data").exists()


def test_check_config_prints_json_and_creates_nothing(
    offline: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert runner.main(["--check-config", "--config", str(REPO_CONFIG)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["config_version"] == 1
    assert str(out["data_dir"]).endswith("polymake-data")
    assert list(offline.iterdir()) == []


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_stops_main_with_0_and_restores_handlers(
    sig: signal.Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deps(monkeypatch)
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))

    async def fake_session(cfg: Any, deps: Any) -> int:
        signal.raise_signal(sig)
        await asyncio.wait_for(deps.stop.wait(), GUARD)
        return 0

    monkeypatch.setattr(runner, "run_session", fake_session)
    assert runner.main(["--config", str(_config(tmp_path))]) == 0
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


def test_second_sigint_during_shutdown_returns_130_and_closes_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deps(monkeypatch)
    closed: list[bool] = []

    class FakeStore:
        async def close(self) -> None:
            closed.append(True)

    async def fake_session(cfg: Any, deps: Any) -> int:
        store = FakeStore()
        try:
            signal.raise_signal(signal.SIGINT)
            await asyncio.wait_for(deps.stop.wait(), GUARD)
            signal.raise_signal(signal.SIGINT)  # during the (blocked) shutdown
            await asyncio.sleep(GUARD)  # a shutdown that never finishes; cancelled by main
            return 0
        finally:
            await store.close()

    monkeypatch.setattr(runner, "run_session", fake_session)
    assert runner.main(["--config", str(_config(tmp_path))]) == 130
    assert closed == [True]


def test_console_script_entry_point() -> None:
    eps = [e for e in entry_points(group="console_scripts") if e.name == "polymake"]
    assert [e.value for e in eps] == ["polymake.runner:main"]
