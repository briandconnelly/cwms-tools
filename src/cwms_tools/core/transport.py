"""Bounded HTTP transport for the cwms-python session (#220).

cwms-python mounts an `HTTPAdapter` with `Retry(total=6)` and calls
`SESSION.get(...)` with no timeout. `BoundedAdapter` replaces it:

- injects the default `(connect, read)` timeout when the caller passes none;
- owns the retry policy (urllib3 retries are off): a few attempts on 429/502/503/504
  and connection errors, capped exponential backoff, `Retry-After` honored;
- clamps every attempt's timeouts and every sleep to the remaining per-call deadline
  (`core/deadline.py`), and reads the body itself so a slow drip is bounded by the
  deadline too (a read timeout only bounds inactivity);
- arms a per-attempt watchdog at the deadline that shuts the attempt's socket down, so
  a status/header/chunk-size line trickling in byte by byte (each byte inside the read
  timeout) cannot outlive the budget. The socket is captured by `_WatchedMixin`, a
  connection hook, so nothing here walks urllib3/http.client private attributes.

Streaming (`stream=True`) requests are returned unbuffered and so are NOT bounded
by the deadline; nothing in cwms-tools or the cwms-python read paths streams.

When a retry would not fit in the remaining budget (or `Retry-After` exceeds
`MAX_RETRY_AFTER_S`), the last response is returned as-is so the caller's own status
classification reports it, with `retry_after_ms` where the server gave one.
"""

from __future__ import annotations

import contextlib
import io
import socket
import threading
import time
from typing import TYPE_CHECKING, Any

from requests.adapters import HTTPAdapter
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout
from urllib3 import HTTPHeaderDict
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from urllib3.exceptions import ReadTimeoutError
from urllib3.response import HTTPResponse as Urllib3Response

from cwms_tools.core import concurrency, deadline
from cwms_tools.core.errors import retry_after_ms_from_response

if TYPE_CHECKING:
    from requests import PreparedRequest, Response

RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_ATTEMPTS = 4  # first try + 3 retries
BACKOFF_BASE_S = 0.5
BACKOFF_CAP_S = 8.0
#: A server asking for a longer pause than this is surfaced to the caller, not slept.
MAX_RETRY_AFTER_S = 10.0
_CHUNK = 64 * 1024


def _sleep(seconds: float) -> None:
    """Test seam."""
    time.sleep(seconds)


_local = threading.local()  # the current attempt's watchdog, for the connection hook


class _Watchdog:
    """Shuts the attempt's socket(s) down when the per-call deadline passes.

    Disarming is synchronized with firing: `_fire` kills sockets while holding the
    lock, and `disarm` takes the same lock, so once `disarm` returns the watchdog can
    no longer touch a socket (which a keep-alive pool may by then have handed to
    another call). `release()` does the same for sockets handed back to the pool
    before the attempt ends.
    """

    def __init__(self, left: float | None) -> None:
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._armed = True
        self.fired = False
        self._timer: threading.Timer | None = None
        if left is not None:
            self._timer = threading.Timer(max(left, 0.0), self._fire)
            self._timer.daemon = True
            self._timer.start()

    @staticmethod
    def _kill(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)

    def _fire(self) -> None:
        with self._lock:
            if not self._armed:
                return
            self.fired = True
            for sock in self._socks:
                self._kill(sock)

    def register(self, sock: socket.socket) -> None:
        with self._lock:
            if not self._armed:
                return
            self._socks.append(sock)
            if self.fired:
                self._kill(sock)

    def release(self) -> None:
        """Forget the sockets: the connection is going back to the pool."""
        with self._lock:
            self._socks.clear()

    @property
    def sock(self) -> socket.socket | None:
        with self._lock:
            return self._socks[-1] if self._socks else None

    def disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        with self._lock:  # waits for an in-flight `_fire`
            self._armed = False
            self._socks.clear()


class _WatchedMixin:
    """Connection hook: hand the live socket to the current attempt's watchdog.

    `getresponse` runs after the request is sent and before the status line is
    read, so it covers status/header/chunk reads, for fresh and keep-alive
    connections alike.
    """

    def getresponse(self, *args: Any, **kwargs: Any) -> Any:
        watchdog: _Watchdog | None = getattr(_local, "watchdog", None)
        sock = getattr(self, "sock", None)
        if watchdog is not None and sock is not None:
            watchdog.register(sock)
        return super().getresponse(*args, **kwargs)  # ty: ignore[unresolved-attribute]


class _WatchedHTTPConnection(_WatchedMixin, HTTPConnection):
    pass


class _WatchedHTTPSConnection(_WatchedMixin, HTTPSConnection):
    pass


class _WatchedPoolMixin:
    def _put_conn(self, conn: Any) -> None:
        """Detach the watchdog before a connection returns to the pool.

        A watchdog that already fired has shut this connection's socket down, so it is
        closed rather than pooled; otherwise the pool may reuse it for another call.
        """
        watchdog: _Watchdog | None = getattr(_local, "watchdog", None)
        if watchdog is not None:
            watchdog.release()
            if watchdog.fired and conn is not None:
                conn.close()
        super()._put_conn(conn)  # ty: ignore[unresolved-attribute]


class _WatchedHTTPPool(_WatchedPoolMixin, HTTPConnectionPool):
    ConnectionCls = _WatchedHTTPConnection  # ty: ignore[invalid-assignment]  # urllib3 types this as a Protocol


class _WatchedHTTPSPool(_WatchedPoolMixin, HTTPSConnectionPool):
    ConnectionCls = _WatchedHTTPSConnection  # ty: ignore[invalid-assignment]  # urllib3 types this as a Protocol


_POOL_CLASSES = {"http": _WatchedHTTPPool, "https": _WatchedHTTPSPool}


class BoundedAdapter(HTTPAdapter):
    """`HTTPAdapter` with default timeouts, an owned retry policy, and deadline clamping."""

    def __init__(self, *, max_attempts: int = MAX_ATTEMPTS, **kwargs: Any) -> None:
        super().__init__(max_retries=0, **kwargs)
        self._max_attempts = max_attempts

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _POOL_CLASSES  # ty: ignore[invalid-assignment]

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        """Proxy traffic uses its own managers: give them the watched connections too."""
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        manager.pool_classes_by_scheme = _POOL_CLASSES
        return manager

    @staticmethod
    def _base_timeouts(timeout: Any) -> tuple[float, float]:
        if timeout is None:
            return deadline.connect_timeout(), deadline.read_timeout()
        if isinstance(timeout, tuple):
            connect, read = timeout
            return connect, read
        return timeout, timeout

    def _attempt_timeout(self, timeout: Any, left: float | None) -> tuple[float, float]:
        connect, read = self._base_timeouts(timeout)
        if left is not None:
            connect, read = min(connect, left), min(read, left)
        return connect, read

    def _pause(self, attempt: int, response: Response | None) -> float | None:
        """Seconds to sleep before the next attempt, or None when it should not retry."""
        if attempt + 1 >= self._max_attempts:
            return None
        pause = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**attempt)
        ms = retry_after_ms_from_response(response) if response is not None else None
        if ms is not None:
            # Integer comparison: a huge `Retry-After` must not reach float division.
            if ms > MAX_RETRY_AFTER_S * 1000:
                return None
            pause = max(pause, ms / 1000)
        left = deadline.remaining()
        if left is not None and pause >= left:
            return None
        return pause

    def send(  # type: ignore[override]
        self,
        request: PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> Response:
        # Bodies are read here, so ask for an identity encoding (decoding is also
        # done by us, below, from fully buffered bytes).
        request.headers["Accept-Encoding"] = "identity"
        read_base = self._base_timeouts(timeout)[1]
        attempt = 0
        while True:
            try:
                response = self._attempt(request, stream, timeout, verify, cert, proxies, read_base)
            except RequestsConnectionError:
                pause = self._pause(attempt, None)
                if pause is None:
                    raise
                _sleep(pause)  # the permit was released with the attempt
                attempt += 1
                continue
            if response.status_code in RETRY_STATUSES:
                pause = self._pause(attempt, response)
                if pause is not None:
                    response.close()
                    _sleep(pause)
                    attempt += 1
                    continue
            return response

    def _attempt(
        self,
        request: PreparedRequest,
        stream: bool,
        timeout: Any,
        verify: Any,
        cert: Any,
        proxies: Any,
        read_base: float,
    ) -> Response:
        """One HTTP attempt under one shared upstream permit (released on every path)."""
        with concurrency.upstream_slot():
            left = deadline.remaining()
            if left is not None and left <= 0:
                raise deadline.DeadlineExceeded("per-call deadline exhausted", request=request)
            watchdog = _Watchdog(left)
            _local.watchdog = watchdog
            try:
                response = super().send(
                    request,
                    stream=True,
                    timeout=self._attempt_timeout(timeout, left),
                    verify=verify,
                    cert=cert,
                    proxies=proxies,
                )
                if not stream:
                    self._read_body(response, request, read_base, watchdog)
                if watchdog.fired:
                    response.close()
                    raise deadline.DeadlineExceeded("per-call deadline exhausted", request=request)
            except Exception as exc:
                if watchdog.fired and not isinstance(exc, deadline.DeadlineExceeded):
                    # The watchdog killed the socket; the error we see is its symptom.
                    raise deadline.DeadlineExceeded(
                        "per-call deadline exhausted", request=request
                    ) from exc
                raise
            finally:
                watchdog.disarm()
                _local.watchdog = None
        return response

    @staticmethod
    def _arm_socket(watchdog: _Watchdog, read_base: float, request: PreparedRequest) -> None:
        """Before a blocking read: raise if out of budget, else cap the socket timeout.

        The socket timeout set at connect time covers one attempt, not the time
        left in the call, so it is re-armed to `min(read timeout, remaining)`
        before every read. No socket is registered only for in-memory bodies
        (mocked transports), which have nothing to arm.
        """
        left = deadline.remaining()
        if left is not None and left <= 0:
            raise deadline.DeadlineExceeded(
                "per-call deadline exhausted while reading the response", request=request
            )
        sock = watchdog.sock
        if sock is not None:
            # A closed socket (the body ended and urllib3 released it) has nothing to arm.
            with contextlib.suppress(OSError):
                sock.settimeout(read_base if left is None else min(read_base, left))

    @staticmethod
    def _read_body(
        response: Response, request: PreparedRequest, read_base: float, watchdog: _Watchdog
    ) -> None:
        """Buffer the body under the deadline (requests would otherwise read it unbounded)."""
        chunks: list[bytes] = []
        raw = response.raw
        try:
            # `read1` returns as soon as any bytes arrive (`read(n)` blocks for n), on
            # raw bytes: decoding inside `read1` can loop on input that decodes to nothing.
            while True:
                BoundedAdapter._arm_socket(watchdog, read_base, request)
                data = raw.read1(_CHUNK, decode_content=False)
                if not data:
                    break
                chunks.append(data)
        except ReadTimeoutError as exc:
            response.close()
            raise ReadTimeout(exc, request=request) from exc
        except Urllib3HTTPError as exc:
            response.close()
            raise RequestsConnectionError(exc, request=request) from exc
        except BaseException:
            response.close()
            raise
        body = b"".join(chunks)
        if raw.headers.get("Content-Encoding"):
            body = _decode(raw, body)
        response._content = body
        response._content_consumed = True


def _decode(raw: Any, body: bytes) -> bytes:
    """Content-decode fully buffered bytes (a server may ignore `Accept-Encoding`)."""
    headers = HTTPHeaderDict(raw.headers)
    for name in ("Content-Length", "Transfer-Encoding"):
        headers.discard(name)
    try:
        return Urllib3Response(
            body=io.BytesIO(body), headers=headers, status=raw.status, preload_content=False
        ).read(decode_content=True)
    except Urllib3HTTPError as exc:
        raise RequestsConnectionError(f"undecodable response body ({type(exc).__name__})") from exc


def mount_bounded(session: Any, *, pool_size: int, max_attempts: int = MAX_ATTEMPTS) -> None:
    """Replace the session's adapters on both schemes with a `BoundedAdapter`."""
    adapter = BoundedAdapter(
        max_attempts=max_attempts, pool_connections=pool_size, pool_maxsize=pool_size
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)


__all__ = ["BoundedAdapter", "mount_bounded"]
