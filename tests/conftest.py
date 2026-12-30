"""Shared pytest fixtures.

The fixture matrix described in the plan lands as placeholders here so
M3-M6 milestones can fill in real recorded responses alongside each tool.
Live-CDA tests are marked `integration` and skipped unless `--run-integration`
(or `CWMS_TOOLS_RUN_INTEGRATION=1`) is given.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from collections.abc import Container, Iterator
from pathlib import Path
from typing import Any

import pytest
import responses

from cwms_tools.cli import render
from cwms_tools.core import offices
from cwms_tools.core.cache import Cache, set_cache

FIXTURES = Path(__file__).parent / "fixtures"

#: Env-var alternative to `--run-integration`, for runners that can't pass flags.
RUN_INTEGRATION_ENV = "CWMS_TOOLS_RUN_INTEGRATION"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-integration",
        action="store_true",
        default=False,
        help=f"Run `integration`-marked live-CDA tests (or set {RUN_INTEGRATION_ENV}=1).",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip `integration`-marked tests unless explicitly opted in (#138).

    They hit the live CDA, so they are slow, network-dependent, and must never
    gate an ordinary `uv run pytest`. `-m integration` alone only *selects*
    them; it does not opt in.
    """
    if config.getoption("--run-integration") or os.environ.get(RUN_INTEGRATION_ENV) == "1":
        return
    skip = pytest.mark.skip(
        reason=f"live-CDA test; pass --run-integration or set {RUN_INTEGRATION_ENV}=1"
    )
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _clear_cli_env_isolation() -> Iterator[None]:
    """Run before & after every test: scrub leaked `--isolated` / `--no-cache`
    process-env markers and reset cli.render global state. Without this,
    a single `cwms-tools --isolated` invocation in one test would leak the
    env var into every subsequent test in the run."""
    for key in ("_CWMS_TOOLS_ISOLATED", "_CWMS_TOOLS_NO_CACHE"):
        os.environ.pop(key, None)
    render._state.update(machine=False, isolated=False, no_cache=False)
    try:
        yield
    finally:
        for key in ("_CWMS_TOOLS_ISOLATED", "_CWMS_TOOLS_NO_CACHE"):
            os.environ.pop(key, None)
        render._state.update(machine=False, isolated=False, no_cache=False)


@pytest.fixture
def isolated_cache(tmp_path: Path) -> Iterator[Cache]:
    """Provide a tmp_path-rooted cache and install it as the singleton for the test."""
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    try:
        yield cache
    finally:
        cache.close()
        set_cache(None)


@pytest.fixture
def mocked_cda() -> Iterator[responses.RequestsMock]:
    """Activate `responses` for the test; mocks `cwms-python`'s `requests` traffic.

    Use `mocked_cda.add(...)` inside the test to register expected calls.
    """
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rmock:
        yield rmock


def fixture_path(name: str) -> Path:
    """Resolve a fixture file by name. Tests that need its content `read_text()` it."""
    return FIXTURES / name


@pytest.fixture(autouse=True)
def _offline_office_directory(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Office-code validation (#163) is opt-in for unit tests.

    By default the directory lookup reports the degraded fallback, so
    `require_known_office` passes codes through and no test gains a network
    dependency. Tests that exercise validation request `validating_directory`,
    which keeps the real lookup and a clean cooldown map.
    """
    offices._reset_directory_state()
    if "validating_directory" not in request.fixturenames:
        monkeypatch.setattr(offices, "directory_for_validation", lambda **_: ([], True))
    yield
    offices._reset_directory_state()


@pytest.fixture
def validating_directory() -> None:
    """Marker fixture: run this test with real office-code validation."""
    return None


def stub_retry_sleep_applies(keywords: Container[str]) -> bool:
    """Live `integration` tests keep the real retry backoff; everything else stubs it."""
    return "integration" not in keywords


@pytest.fixture(autouse=True)
def _no_retry_sleep(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mocked 5xx/429 responses must not make the retry policy really sleep (#220)."""
    from cwms_tools.core import transport

    if stub_retry_sleep_applies(request.keywords):
        monkeypatch.setattr(transport, "_sleep", lambda _s: None)


#: Non-loopback hosts that tests tried to reach since the last check.
_blocked_hosts: list[str] = []
#: True only while an `integration` test runs.
_network_allowed: list[bool] = [False]


def _is_loopback(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode()
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host)).is_loopback
    except ValueError:
        return False


@pytest.fixture(scope="session", autouse=True)
def _block_real_network() -> Iterator[None]:
    """Refuse every non-loopback name lookup in this process.

    Session-wide, so a background thread that outlives its test is still blocked.
    """
    real = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if _network_allowed[0] or _is_loopback(host):
            return real(host, *args, **kwargs)
        _blocked_hosts.append(str(host))
        raise socket.gaierror(socket.EAI_NONAME, f"tests must not reach the network: {host}")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "getaddrinfo", getaddrinfo)
        yield


@pytest.fixture(scope="session", autouse=True)
def _private_default_cache(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Start from an empty default cache, not the developer's own.

    A warm cache answers calls a test forgot to stub, so they fail only in CI.
    """
    root = tmp_path_factory.mktemp("default-cache")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("cwms_tools.core.cache.user_cache_dir", lambda app, *_: str(root / app))
        yield
    set_cache(None)


@pytest.fixture(autouse=True)
def _fail_on_real_network(
    request: pytest.FixtureRequest, _block_real_network: None
) -> Iterator[None]:
    """Fail a test that tried to reach the network, even if the app handled the error.

    An unstubbed threshold lookup used to wait on the live CDA in the background, and
    later tests with the same key joined it and failed instead.
    """
    _network_allowed[0] = "integration" in request.keywords
    try:
        yield
    finally:
        _network_allowed[0] = False
        blocked = set()
        while _blocked_hosts:  # one at a time: a background thread may still be adding
            blocked.add(_blocked_hosts.pop())
    if blocked:
        pytest.fail(f"test tried to reach the network: {', '.join(sorted(blocked))}; stub the call")
