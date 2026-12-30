"""The suite must not depend on the network (see `_block_real_network` in conftest)."""

from __future__ import annotations

import socket

import pytest
import requests

from tests import conftest


def test_a_real_request_is_refused_and_recorded() -> None:
    session = requests.Session()
    session.trust_env = False  # a proxy would be the host looked up
    with pytest.raises(requests.ConnectionError):
        session.get("https://cwms-data.usace.army.mil/", timeout=5)
    assert set(conftest._blocked_hosts) == {"cwms-data.usace.army.mil"}
    conftest._blocked_hosts.clear()  # expected here, so not a failure at teardown


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", b"localhost", None, ""])
def test_loopback_is_allowed(host) -> None:
    assert conftest._is_loopback(host)


@pytest.mark.parametrize("host", ["example.com", b"example.com", "10.0.0.1", "0.0.0.0"])
def test_other_hosts_are_not_loopback(host) -> None:
    assert not conftest._is_loopback(host)


def test_loopback_lookups_still_work() -> None:
    assert socket.getaddrinfo("127.0.0.1", 80)
