"""`--isolated` / `--no-cache` must ignore CWMS_TOOLS_* inputs and perform no cache I/O (#239)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import cwms
import pytest
import responses
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.core import session
from cwms_tools.core.cache import set_cache

if TYPE_CHECKING:
    from pathlib import Path

API_ROOT = "https://example.test/cwms-data/"
_OFFICES = [{"name": "NWO", "long-name": "Omaha District", "type": "DIS", "reports-to": "NWDM"}]

runner = CliRunner()


def _run_cli(*args: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CWMS_TOOLS_", "_CWMS_TOOLS_"))}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-c", "from cwms_tools.cli.app import app; app()", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_isolated_config_show_ignores_workers_and_cache_dir(tmp_path: Path) -> None:
    env = {"CWMS_TOOLS_WORKERS": "3", "CWMS_TOOLS_CACHE_DIR": str(tmp_path / "custom")}
    plain = _run_cli("--machine", "config", "show", "--resolved", env_extra=env)
    assert plain.returncode == 0, plain.stderr
    assert json.loads(plain.stdout)["workers"] == 3
    assert json.loads(plain.stdout)["cache_dir"] == str((tmp_path / "custom").resolve())

    iso = _run_cli("--machine", "--isolated", "config", "show", "--resolved", env_extra=env)
    assert iso.returncode == 0, iso.stderr
    payload = json.loads(iso.stdout)
    assert payload["workers"] == 8
    assert payload["cache_dir"] != str((tmp_path / "custom").resolve())
    assert not (tmp_path / "custom").exists()


@pytest.fixture
def cold(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    set_cache(None)
    yield
    set_cache(None)
    session._state["config"] = None


@pytest.mark.parametrize("flag", ["--isolated", "--no-cache"])
@pytest.mark.parametrize("preexisting", [False, True])
def test_bypassed_cached_command_leaves_cache_dir_untouched(
    cold: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    flag: str,
    preexisting: bool,
) -> None:
    cache_dir = tmp_path / "cache"
    if preexisting:
        cache_dir.mkdir()
    monkeypatch.setenv("CWMS_TOOLS_CACHE_DIR", str(cache_dir))
    # --isolated ignores the override; point the default location at tmp too so a
    # leak would be visible rather than touching the real user cache.
    monkeypatch.setattr("cwms_tools.core.cache.user_cache_dir", lambda *a, **k: str(cache_dir))
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(responses.GET, f"{API_ROOT}offices", json=_OFFICES, status=200)
        result = runner.invoke(app, ["--machine", flag, "offices"])
    assert result.exit_code == 0, result.stdout
    set_cache(None)
    if preexisting:
        assert list(cache_dir.iterdir()) == []
    else:
        assert not cache_dir.exists()


def test_unbypassed_cached_command_does_write(
    cold: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Positive control: the instrument above can see a write."""
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("CWMS_TOOLS_CACHE_DIR", str(cache_dir))
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(responses.GET, f"{API_ROOT}offices", json=_OFFICES, status=200)
        result = runner.invoke(app, ["--machine", "offices"])
    assert result.exit_code == 0, result.stdout
    set_cache(None)
    assert cache_dir.is_dir()
    assert any(cache_dir.iterdir())
