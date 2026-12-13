"""Bounded HTTP transport for the cwms-python session (#220).

cwms-python mounts an `HTTPAdapter` with `Retry(total=6)` and calls
`SESSION.get(...)` with no timeout. `BoundedAdapter` replaces it:

- injects the default `(connect, read)` timeout when the caller passes none;
- owns the retry policy (urllib3 retries are off): a few attempts on 429/502/503/504
  and connection errors, capped exponential backoff, `Retry-After` honored;
- clamps every attempt's timeouts and every sleep to the remaining per-call deadline
  (`core/deadline.py`), and reads the body itself so a slow drip is bounded by the
  deadline too (a read timeout only bounds inactivity).

When a retry would not fit in the remaining budget (or `Retry-After` exceeds
`MAX_RETRY_AFTER_S`), the last response is returned as-is so the caller's own status
classification reports it, with `retry_after_ms` where the server gave one.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from requests.adapters import HTTPAdapter
from requests.exceptions import ConnectionError as RequestsConnectionError
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from cwms_tools.core import deadline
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


class BoundedAdapter(HTTPAdapter):
    """`HTTPAdapter` with default timeouts, an owned retry policy, and deadline clamping."""

    def __init__(self, *, max_attempts: int = MAX_ATTEMPTS, **kwargs: Any) -> None:
        super().__init__(max_retries=0, **kwargs)
        self._max_attempts = max_attempts

    def _attempt_timeout(self, timeout: Any, left: float | None) -> tuple[float, float]:
        if timeout is None:
            connect, read = deadline.connect_timeout(), deadline.read_timeout()
        elif isinstance(timeout, tuple):
            connect, read = timeout
        else:
            connect = read = timeout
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
            if ms / 1000 > MAX_RETRY_AFTER_S:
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
        attempt = 0
        while True:
            left = deadline.remaining()
            if left is not None and left <= 0:
                raise deadline.DeadlineExceeded("per-call deadline exhausted", request=request)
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
                    self._read_body(response, request)
            except RequestsConnectionError:
                pause = self._pause(attempt, None)
                if pause is None:
                    raise
                _sleep(pause)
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

    @staticmethod
    def _check_deadline(request: PreparedRequest) -> None:
        left = deadline.remaining()
        if left is not None and left <= 0:
            raise deadline.DeadlineExceeded(
                "per-call deadline exhausted while reading the response", request=request
            )

    @staticmethod
    def _read_body(response: Response, request: PreparedRequest) -> None:
        """Buffer the body under the deadline (requests would otherwise read it unbounded)."""
        chunks: list[bytes] = []
        raw = response.raw
        try:
            # `read1` returns as soon as any bytes arrive, so the deadline is checked
            # between arrivals; `read(n)`/`iter_content(n)` block until n bytes.
            if hasattr(raw, "read1"):
                while data := raw.read1(_CHUNK, decode_content=True):
                    chunks.append(data)
                    BoundedAdapter._check_deadline(request)
            else:  # pragma: no cover - urllib3 < 2
                for data in response.iter_content(8192):
                    chunks.append(data)
                    BoundedAdapter._check_deadline(request)
        except Urllib3HTTPError as exc:
            response.close()
            raise RequestsConnectionError(exc, request=request) from exc
        except BaseException:
            response.close()
            raise
        response._content = b"".join(chunks)
        response._content_consumed = True


def mount_bounded(session: Any, *, pool_size: int, max_attempts: int = MAX_ATTEMPTS) -> None:
    """Replace the session's adapters on both schemes with a `BoundedAdapter`."""
    adapter = BoundedAdapter(
        max_attempts=max_attempts, pool_connections=pool_size, pool_maxsize=pool_size
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)


__all__ = ["BoundedAdapter", "mount_bounded"]
