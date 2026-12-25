"""#278/#279: a history read is bounded, complete or refused, and pages never split a tie.

`FakeCda` answers `/timeseries` the way the public CDA does (checked live 2026-12-24): an
inclusive window whose bounds lose their fraction of a second, `total` on
every page, and `next-page` when rows remain.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

import cwms
import pytest
import responses

from cwms_tools.core import session, timeseries, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from tests.surface_harness import (
    API_ROOT,
    PLACE,
    SPEC,
    cli,
    mcp,
    read_history,
    series_body,
    stub_catalog,
)

DETAILS = pytest.mark.parametrize("detail", ["summary", "full"])
ROLLUPS = pytest.mark.parametrize("rollup", ["raw", "hourly", "daily"])
T0 = datetime(2026, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    set_cache(Cache(directory=tmp_path / "cache"))
    yield
    set_cache(None)
    session._state["config"] = None


def iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


class FakeCda:
    def __init__(self, times: list[datetime], **extra: Any) -> None:
        # The value is the row's position, so a lost or repeated row is identifiable.
        self.rows = [[round(t.timestamp() * 1000), float(i), 0] for i, t in enumerate(times)]
        self.extra = extra
        self.requests: list[dict[str, str]] = []

    def __call__(self, request) -> tuple[int, dict[str, str], str]:
        query = {k: v[0] for k, v in parse_qs(urlsplit(request.url).query).items()}
        self.requests.append(query)
        low, high = (
            datetime.fromisoformat(query[k]).replace(microsecond=0).timestamp() * 1000
            for k in ("begin", "end")
        )
        window = [r for r in self.rows if low <= r[0] <= high]
        page = window[: int(query["page-size"])]
        body = series_body(page, total=len(window))
        if len(page) < len(window):
            body["next-page"] = "cursor"
        body.update(self.extra)
        body = {k: v for k, v in body.items() if v != "absent"}
        return 200, {"Content-Type": "application/json"}, json.dumps(body)

    def __enter__(self) -> FakeCda:
        self._mock = responses.RequestsMock(assert_all_requests_are_fired=False)
        mocked = self._mock.__enter__()
        stub_catalog(mocked)
        mocked.add_callback(
            responses.GET, re.compile(rf"{re.escape(API_ROOT)}timeseries\?.*"), callback=self
        )
        return self

    def __exit__(self, *exc: Any) -> None:
        self._mock.__exit__(*exc)


def _limits(monkeypatch, *, points: int | None = None, buckets: int | None = None, raw=None):
    for name, limit in (
        ("MAX_HISTORY_POINTS", points),
        ("MAX_HISTORY_BUCKETS", buckets),
        ("MAX_RAW_HISTORY_POINTS", raw),
    ):
        if limit is not None:
            monkeypatch.setattr(values, name, limit)


# -- #278: the row budget ------------------------------------------------------------


@DETAILS
@ROLLUPS
def test_a_window_at_the_row_budget_is_read_whole(monkeypatch, detail, rollup) -> None:
    _limits(monkeypatch, points=10)
    with FakeCda([T0 + i * MINUTE for i in range(10)]) as cda:
        out = read_history(detail, iso(T0), iso(T0 + timedelta(hours=1)), rollup)
    assert out["value_count"] == out["summary"]["count"] == 10
    assert {q["page-size"] for q in cda.requests} == {"10"}


@DETAILS
@ROLLUPS
def test_a_window_over_the_row_budget_is_refused_after_one_bounded_page(
    monkeypatch, detail, rollup
) -> None:
    _limits(monkeypatch, points=10)
    normalized = []
    monkeypatch.setattr(timeseries, "_values_from_payload", normalized.append)
    with FakeCda([T0 + i * MINUTE for i in range(20)]) as cda:
        out = read_history(detail, iso(T0), iso(T0 + timedelta(days=4)), rollup)
    error = out["error"]
    assert (error["code"], error["temporary"]) == ("usage_error", False)
    assert "20 points" in error["message"]
    assert "at most 10" in error["message"]
    # Actionable: half the density-equal window fits, and a rollup is not a way out.
    assert "about 2 days" in error["details"]["reason"]
    assert "a rollup does not help" in error["details"]["reason"]
    assert "repair" not in error
    assert normalized == []  # refused before any row was processed
    assert len(cda.requests) == 2  # one page for each surface, no cursor followed


def test_the_shipped_budget_is_sent_as_the_page_size() -> None:
    with FakeCda([T0]) as cda:
        read_history("summary", iso(T0), iso(T0 + timedelta(days=1)))
    assert {q["page-size"] for q in cda.requests} == {"400000"}
    assert {q["trim"] for q in cda.requests} == {"True"}


def test_an_empty_window_is_an_empty_success() -> None:
    with FakeCda([]):
        out = read_history("summary", iso(T0), iso(T0 + timedelta(days=1)))
    assert (out["value_count"], out["values"], out["summary"]) == (0, [], None)


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({"total": 50}, "upstream_error"),  # fewer rows than promised, no cursor
        ({"total": 1}, "upstream_error"),
        ({"total": 5, "next-page": "c"}, "upstream_error"),  # a clamped page
        ({"total": "5"}, "upstream_error"),
        ({"total": None}, "upstream_error"),
        ({"total": True}, "upstream_error"),
        ({"total": -1}, "upstream_error"),
        ({"total": "absent", "next-page": "c"}, "upstream_error"),  # size unknown
        ({"total": 101}, "usage_error"),
        ({"total": "absent"}, None),  # a mirror without `total`
    ],
)
@ROLLUPS
def test_an_incomplete_page_is_never_summarized_as_complete(
    monkeypatch, rollup, extra, code
) -> None:
    _limits(monkeypatch, points=100)
    with FakeCda([T0 + i * MINUTE for i in range(5)], **extra):
        out = read_history("summary", iso(T0), iso(T0 + timedelta(hours=1)), rollup)
    if code is None:
        assert out["summary"]["count"] == 5
    else:
        assert out["error"]["code"] == code
        assert out["error"]["temporary"] is (code == "upstream_error")
        assert "window" in out["error"]["details"]["reason"]  # says what to change


def test_rows_beyond_the_requested_page_size_are_refused(monkeypatch) -> None:
    """A server that ignores `page-size` must not slip an oversized window through."""
    _limits(monkeypatch, points=3)
    rows = [[round((T0 + i * MINUTE).timestamp() * 1000), 1.0, 0] for i in range(5)]
    with FakeCda([], values=rows, total="absent"):
        out = read_history("summary", iso(T0), iso(T0 + timedelta(hours=1)))
    assert out["error"]["code"] == "usage_error"


# -- #278: the bucket cap ------------------------------------------------------------


@DETAILS
@pytest.mark.parametrize(("rollup", "step"), [("hourly", 1), ("daily", 24)])
def test_buckets_at_the_cap_are_returned(monkeypatch, detail, rollup, step) -> None:
    _limits(monkeypatch, buckets=5)
    with FakeCda([T0 + timedelta(hours=step * i) for i in range(5)]):
        out = read_history(detail, iso(T0), iso(T0 + timedelta(days=30)), rollup)
    assert len(out["buckets"]) == 5
    assert out["truncated"] is False


@DETAILS
def test_too_many_hourly_buckets_offers_a_daily_retry_that_works(monkeypatch, detail) -> None:
    _limits(monkeypatch, buckets=5)
    begin, end = iso(T0), iso(T0 + timedelta(hours=20))
    argv = ["value", "history", SPEC, "--begin", begin, "--end", end]
    args = {**PLACE, "begin_iso": begin, "end_iso": end, "detail": detail}
    with FakeCda([T0 + timedelta(hours=i) for i in range(6)]):
        read_history(detail, begin, end, "hourly")  # the surfaces agree on the error
        cli_error = cli([*argv, "--rollup", "hourly", "--detail", detail])["error"]
        mcp_error = mcp("cwms_get_history", {**args, "rollup": "hourly"})["error"]
        for error in (cli_error, mcp_error):
            assert error["code"] == "usage_error"
            assert error["details"]["field"] == "rollup"
            assert error["repair"]["next_step"] == "aggregate_by_day"
            assert error["repair"]["arguments"]["rollup"] == "daily"
        # Replay each surface's own repair, as sent.
        repaired = mcp(mcp_error["repair"]["tool"], mcp_error["repair"]["arguments"])
        fixed = dict(cli_error["repair"]["arguments"])
        spec = fixed.pop("id_spec")
        flags = [part for k, v in fixed.items() for part in (f"--{k}", str(v))]
        command = cli_error["repair"]["tool"].split()[1:]
        assert cli([*command, spec, *flags]) == repaired
    assert [b["count"] for b in repaired["buckets"]] == [6]


@DETAILS
@pytest.mark.parametrize(
    ("rollup", "step", "days"), [("daily", 24, 30), ("hourly", 1, 30)], ids=["daily", "hourly"]
)
def test_no_daily_retry_is_offered_when_it_could_fail_too(
    monkeypatch, detail, rollup, step, days
) -> None:
    _limits(monkeypatch, buckets=5)
    with FakeCda([T0 + timedelta(hours=step * i) for i in range(6)]):
        out = read_history(detail, iso(T0), iso(T0 + timedelta(days=days)), rollup)
    assert out["error"]["code"] == "usage_error"
    assert "repair" not in out["error"]
    assert "Split the window" in out["error"]["details"]["reason"]


def test_a_sparse_series_may_cover_more_hours_than_the_cap(monkeypatch) -> None:
    _limits(monkeypatch, buckets=5)
    with FakeCda([T0 + timedelta(days=30 * i) for i in range(5)]):
        out = read_history("summary", iso(T0), iso(T0 + timedelta(days=365)), "hourly")
    assert len(out["buckets"]) == 5


# -- #279: ties and continuations ----------------------------------------------------


def _follow(detail: str, begin: str, end: str) -> tuple[list[float], list[dict[str, Any]]]:
    """Every value reached by following `next_begin`, and the pages."""
    seen: list[float] = []
    pages: list[dict[str, Any]] = []
    while True:
        page = read_history(detail, begin, end)
        pages.append(page)
        if "error" in page:
            return seen, pages
        seen += [p["value"] for p in page["values"]]
        if not page["truncated"]:
            assert "next_begin" not in page
            return seen, pages
        advanced = datetime.fromisoformat(page["next_begin"]) > datetime.fromisoformat(begin)
        assert advanced, "a continuation must advance"
        begin = page["next_begin"]


@DETAILS
def test_a_tie_across_rows_5000_and_5001_is_not_lost(detail) -> None:
    times = [T0 + i * MINUTE for i in range(5_000)]
    times += [times[-1], times[-1] + MINUTE]  # rows 5,000 and 5,001 share an instant
    end = iso(times[-1] + timedelta(hours=1))
    with FakeCda(times):
        seen, pages = _follow(detail, iso(T0), end)
    assert seen == [float(i) for i in range(5_002)]
    assert [len(p["values"]) for p in pages] == [4_999, 3]
    # Counts and the summary cover the whole requested window, ties included.
    assert pages[0]["value_count"] == pages[0]["summary"]["count"] == 5_002
    assert pages[0]["next_begin"] == iso(times[4_999])
    assert "4,999" in pages[0]["truncation_hint"]


@DETAILS
@pytest.mark.parametrize("count", [9, 10, 11, 20, 21, 35])
def test_distinct_timestamps_are_recovered_exactly_once(monkeypatch, detail, count) -> None:
    _limits(monkeypatch, raw=10)
    times = [T0 + i * MINUTE for i in range(count)]
    with FakeCda(times):
        seen, pages = _follow(detail, iso(T0), iso(times[-1]))
    assert seen == [float(i) for i in range(count)]
    assert all(len(p["values"]) <= 10 for p in pages)


@DETAILS
def test_a_point_left_exactly_at_the_window_end_is_reached(monkeypatch, detail) -> None:
    """`next_begin == end` would be refused as an empty window."""
    _limits(monkeypatch, raw=10)
    times = [T0 + timedelta(milliseconds=i) for i in range(11)]
    with FakeCda(times):
        seen, pages = _follow(detail, iso(T0), iso(times[-1]))
    assert seen == [float(i) for i in range(11)]
    assert [len(p["values"]) for p in pages] == [9, 2]


@DETAILS
@pytest.mark.parametrize("lead", [0, 4])
def test_a_tie_larger_than_a_page_is_an_explicit_error(monkeypatch, detail, lead) -> None:
    _limits(monkeypatch, raw=10)
    tie = T0 + timedelta(hours=1)
    end = iso(T0 + timedelta(hours=2))
    with FakeCda([T0 + i * MINUTE for i in range(lead)] + [tie] * 11):
        seen, pages = _follow(detail, iso(T0), end)
        daily = read_history(detail, iso(T0), end, "daily")
    assert seen == [float(i) for i in range(lead)]  # whole pages before the tie still arrive
    error = pages[-1]["error"]
    assert error["code"] == "usage_error"
    assert error["repair"]["arguments"]["rollup"] == "daily"
    assert sum(b["count"] for b in daily["buckets"]) == lead + 11  # the repair works


@DETAILS
def test_a_tie_that_exactly_fills_a_page_is_returned(monkeypatch, detail) -> None:
    _limits(monkeypatch, raw=10)
    with FakeCda([T0] * 10 + [T0 + MINUTE]):
        seen, pages = _follow(detail, iso(T0), iso(T0 + timedelta(hours=1)))
    assert len(pages) == 2
    assert seen == [float(i) for i in range(11)]


@DETAILS
@ROLLUPS
@pytest.mark.parametrize("stamp", ["bad", None, float("inf"), True, 1767225600000.75])
def test_a_row_with_an_unusable_timestamp_is_an_error(detail, rollup, stamp) -> None:
    """Dropping it would leave a summary that silently misses a sample."""
    rows = [[round(T0.timestamp() * 1000), 1.0, 0], [stamp, 9.0, 0]]
    with FakeCda([], values=rows, total=2):
        out = read_history(detail, iso(T0), iso(T0 + timedelta(hours=1)), rollup)
    assert out["error"]["code"] == "upstream_error"


@DETAILS
def test_a_continuation_never_moves_backward(monkeypatch, detail) -> None:
    """Rows from before the window would otherwise yield a `next_begin` before `begin`."""
    _limits(monkeypatch, raw=2)
    rows = [[round((T0 - i * MINUTE).timestamp() * 1000), 1.0, 0] for i in range(4, 0, -1)]
    with FakeCda([], values=rows, total=4):
        out = read_history(detail, iso(T0), iso(T0 + timedelta(hours=1)))
    assert out["error"]["code"] == "upstream_error"


@DETAILS
@ROLLUPS
@pytest.mark.parametrize("minutes", [-1, 3])
def test_points_outside_the_window_are_never_summarized(detail, rollup, minutes) -> None:
    rows = [[round((T0 + m * MINUTE).timestamp() * 1000), 1.0, 0] for m in sorted([1, minutes])]
    with FakeCda([], values=rows, total=2):
        out = read_history(detail, iso(T0), iso(T0 + 2 * MINUTE), rollup)
    assert out["error"]["code"] == "upstream_error"


@DETAILS
@ROLLUPS
def test_fractional_bounds_are_exact_although_cda_drops_the_fraction(detail, rollup) -> None:
    times = [T0 + timedelta(milliseconds=ms) for ms in (0, 500, 1000, 1500, 2000)]
    with FakeCda(times):
        out = read_history(detail, iso(times[1]), iso(times[3]), rollup)
    summary = out["summary"]
    assert (out["value_count"], summary["first"], summary["last"]) == (3, 1.0, 3.0)


@DETAILS
def test_following_a_fractional_continuation_repeats_nothing(monkeypatch, detail) -> None:
    """The next page asks for the whole second again; delivered points must not return."""
    _limits(monkeypatch, raw=3)
    times = [T0 + timedelta(milliseconds=100 * i) for i in range(10)]
    with FakeCda(times):
        seen, pages = _follow(detail, iso(T0), iso(T0 + MINUTE))
    assert seen == [float(i) for i in range(10)]
    assert len(pages) == 4


def test_no_daily_retry_for_an_offset_a_rollup_rejects(monkeypatch) -> None:
    _limits(monkeypatch, raw=2)
    begin = T0.astimezone(timezone(timedelta(hours=1, seconds=30)))
    points = [{"timestamp": iso(T0), "value": 1.0}] * 3
    with pytest.raises(CwmsToolsError) as exc:
        values._cap_raw_points(points, begin=begin, end=T0 + timedelta(days=1))
    assert exc.value.repair_intent is None


def test_ties_count_in_summary_and_buckets_with_the_last_listed_as_last() -> None:
    with FakeCda([T0, T0 + MINUTE, T0 + MINUTE]):
        out = read_history("summary", iso(T0), iso(T0 + timedelta(hours=1)), "hourly")
    assert (out["value_count"], out["summary"]["count"], out["summary"]["last"]) == (3, 3, 2.0)
    assert out["buckets"][0]["count"] == 3


def test_core_reports_an_unpageable_tie_without_a_daily_retry_that_could_fail(monkeypatch) -> None:
    _limits(monkeypatch, raw=2, buckets=3)
    points = [{"timestamp": iso(T0), "value": 1.0}] * 3
    with pytest.raises(CwmsToolsError) as exc:
        values._cap_raw_points(points, begin=T0, end=T0 + timedelta(days=30))
    assert exc.value.envelope.code is ErrorCode.USAGE_ERROR
    assert exc.value.repair_intent is None
