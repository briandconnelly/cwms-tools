"""The suite must not depend on the network (see `_block_real_network` in conftest)."""

from __future__ import annotations

import socket

import pytest
import requests

from tests import conftest

pytest_plugins = ["pytester"]


def test_a_real_request_is_refused_and_recorded() -> None:
    session = requests.Session()
    session.trust_env = False  # a proxy would be the host looked up
    with pytest.raises(requests.ConnectionError):
        session.get("https://cda.invalid/", timeout=5)
    assert set(conftest._blocked_hosts) == {"cda.invalid"}
    conftest._blocked_hosts.clear()  # expected here, so not a failure at teardown


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", b"localhost", None, ""])
def test_loopback_is_allowed(host) -> None:
    assert conftest._is_loopback(host)


@pytest.mark.parametrize("host", ["example.com", b"example.com", "10.0.0.1", "0.0.0.0"])
def test_other_hosts_are_not_loopback(host) -> None:
    assert not conftest._is_loopback(host)


def test_loopback_lookups_still_work() -> None:
    assert socket.getaddrinfo("127.0.0.1", 80)


def test_a_swallowed_refusal_still_fails_its_own_test_only(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(
        "from tests.conftest import _block_real_network, _fail_on_real_network  # noqa: F401"
    )
    pytester.makepyfile(
        """
        import contextlib
        import socket

        def test_swallowed():
            with contextlib.suppress(OSError):
                socket.getaddrinfo("cda.invalid", 443)

        def test_clean():
            pass
        """
    )
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(
        ["*ERROR at teardown of test_swallowed*", "*tried to reach the network: cda.invalid*"]
    )
