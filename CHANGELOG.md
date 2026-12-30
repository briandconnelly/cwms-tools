# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Package the repository as a portable [Agent Plugin](https://agent-plugins.org/specification)
  (spec 1.1.0) via root `plugin.json` and `mcp.json`, generated from `pyproject.toml` by
  `scripts/gen_plugin.py` and validated against the 1.1.0 JSON Schemas in tests.

## [0.13.0] - 2026-12-28

### Changed

- Refresh locked dependencies (including `fastmcp` 4.2.11, `mcp` 2.4.1, `typer` 0.30.2,
  `diskcache` 5.6.4, `starlette` 1.11.2, `uvicorn` 0.58.0, `ruff` 0.17.8, and `ty` 1.5.0)
  and update the verified FastMCP baseline to `4.2.11` (which updates the capability
  `fingerprint`).

- The error for a rejected MCP call names at most five of the problems, then counts the rest,
  so a wholly malformed batch gets a short answer (#300).
- A threshold lookup that finds 4 others running now waits for a place, within the same 8
  seconds, instead of giving up at once. If none comes free, `level_lookup_status` is the new
  value `busy`, not `timed_out` (#300).
- **Breaking:** search and browse rows carry `co_located_count` at the default
  `detail=summary` instead of the `co_located` list, which could make one page about 3 MB.
  Ask for `detail=full` to get the ids; `cwms-tools region browse` has a new `--detail`
  for that. `data_at` is unchanged (#296).
- **Breaking:** `status_class` is `nominal` only when at least one watch, action or flood
  level was evaluated. A ladder of floors or unrecognized names alone is now `unknown` (#294).
- **Behaviour change:** `cwms_search_places` and `place search` rank an exact catalog id,
  then an exact public name, ahead of partial matches with more parameters. Records with
  no data still sort last. A search cursor from an earlier version may return
  `invalid_cursor`; restart without it (#297).
- Output schemas are shorter: text repeated on every tool, or already said by the field it
  describes, was cut. Fields and validation are unchanged (#306).
- Seasonal levels are read through cwms-python's `get_level_as_timeseries` again.
  The workaround for cwms-python #286 made an equivalent request, so values do not
  change when the observation has a unit. `source_workaround: "issue-286"` no longer appears on thresholds, and
  `active_workarounds` in `cwms://capabilities` is now empty.
- **Breaking:** `cwms_get_history` and `cwms-tools value history` refuse a window with more
  than 400,000 points, or a rollup with more than 5,000 buckets, with `usage_error`. They
  used to process any size. Split the window, or go from hourly to daily buckets (#278).
- `level_lookup_status` has a new value, `unresolved`: thresholds exist, but none could be
  compared because a unit is missing or different (#277).
- **Breaking:** `limit` on `cwms_search_places`, `cwms_browse_region`, `place search` and
  `region browse` must be 1 to 200. `0` no longer means unlimited: on a large office that
  returned up to 40 MB. Integers out of range are `invalid_field` (negative
  ones were `usage_error`), with a ready-to-run retry. Follow `next_cursor` for the
  remaining rows; a search that skipped offices still needs its `repair_hint` (#232).
- **Breaking:** missing, unknown, wrong-type and out-of-enum arguments to an MCP tool now
  return the `invalid_field` error envelope, naming the argument and any allowed values.
  They used to return plain Pydantic text with no `code` (#285).
- **Breaking:** error envelopes on both surfaces no longer repeat text that failed parsing,
  such as a timestamp, cursor or malformed CLI id: `details.value` is omitted and the text is kept out
  of `message`. `value get` with several ids says which one is malformed ("Id 2 of 3",
  `details.field` `id_specs[1]`); `value history` and `value profile` report `id_spec`. All
  three used to report `id`.
  Numbers, and ids or codes that were not found, are still repeated. The CLI's plain-text
  usage errors for a bad option type or choice are unchanged (#285).
- `retry_after_ms` is now present on every error, and null when no delay is known or
  `temporary` is false (#285).
- `cwms_get_overview_section` and `cwms_list_offices` now return `ok: true` like the other
  tools, and every output schema lists `ok` as required (#285).
- Server instructions, `cwms://capabilities`, tool descriptions and CLI help no longer
  imply that every value is an observation. The tools do not read CDA's forecast
  endpoints, but a series they select may hold computed or forecast values (#281).
- Server instructions are laid out as short rules and routing (1,347 characters), and
  name their final line near the top so an agent can tell whether its copy was cut off
  (#286, #316). The references section moved to `issues_url` and `issue_reporting` on
  `cwms://capabilities`, which `cwms_get_overview_section` with
  `section_id='capabilities'` and `detail='full'` also returns.
- `cwms_get_overview_section` omits `body` and `next_chunk_id` when they do not apply,
  instead of sending null (#286).
- Rewrote the README as a short introduction for new users, with a worked example,
  Claude Code plugin install steps, and a `uvx` MCP config that works outside a
  checkout. CLI and MCP contract details moved to `docs/reference.md`.

### Added

- `cwms_get_values`: the latest value at up to 25 places in one call, optionally compared with
  each place's levels. Every item has its own value, status or error, and crossed, not crossed
  and unresolved levels are listed apart. The CLI's `value get` already takes several ids (#300).
- A search for several words that matches no name suggests a shorter query in `query_hint`,
  in the same scope. The `query` description now says that the words must appear together (#302).
- `cwms_get_value` has a `note` when the window holds no value, and `cwms_get_profile` counts
  the sensors without one. Both suggest a larger `window_hours`, or history at the maximum.
  `cwms_browse_region` lists `kinds_available` when the office has no row of the `kind` asked
  for (#303).
- `cwms_get_overview_section` with `section_id='capabilities'` returns `cwms://capabilities` for
  clients without resource support: the main keys, or everything at `detail=full` (#307).
- Search, publisher and profile calls send MCP progress notifications when the client asks for
  them. The descriptions of slow tools mention the call deadline (#308).
- `ts_id` on `cwms_get_value` and `cwms_get_history` (`--ts-id` on `value get` and
  `value history`) reads exactly that series. One that does not match the place and
  parameter, or is not published there, is an error; no other series is substituted.
  When the series is selected automatically, `ts_id_alternatives_count` says how many
  others matched (#295).
- `status_unknown` explains a `status_class` of `unknown` when every level was read: a
  `reason`, and the crossed `levels` whose names are not recognized (#301).
- The history `summary` has `first_timestamp` and `last_timestamp`, the span that `delta`
  covers. In a sparse window that is shorter than the window requested (#298).
- A search that found data in cached offices reports how many other curated offices it did
  not search, in `offices_not_searched_count`, with an optional `repair_hint` to search
  them (#297).
- `cwms_publishers_for_parameter` suggests similar published codes in
  `parameter_suggestions` when nothing matched, and says that codes are case-sensitive (#299).
- `cwms-tools mcp serve --allowed-host HOST` (repeatable) for the streamable-http
  transport. Since 0.12.0 raised the FastMCP floor to 4.2.9, a server on the default
  loopback bind answers `421 Misdirected Request` when a reverse proxy or tunnel
  forwards a different `Host` header. Pass the public hostname with `--allowed-host`,
  or set `FASTMCP_HTTP_ALLOWED_HOSTS`. stdio is unaffected (#267).
- `cwms://capabilities` states the verified protocol revisions and transports, what
  `fingerprint` covers, that read-only tools may write the local cache, the default
  60-second deadline per call, and how cursors behave (#286).
- The `window_hours` input schemas of `cwms_get_value` and `cwms_get_profile` publish
  their bounds, 1 to 8784 (#286).

### Fixed

- Output descriptions said `project`, `data_at` and `last_data_timestamp` are null when
  they are in fact left out of the response. They now say omitted. `data_at` is described
  by the condition the code uses (`ts_ids` is empty, not `parameter_count` is 0), and
  `partial_reasons` lists `data_at_lookup_failed`. `response_shape` on
  `cwms://capabilities` now names every null that is sent: it had left out history's
  `summary` and nulls inside upstream records, and read as if `cwms_get_values` items
  carried a null `value` (#317).
- A latest-value or profile read that receives fewer rows than CDA reports, or a malformed row
  total, is now a temporary `upstream_error`, as on history. It could pass for an empty
  window (#303).
- `cwms_get_overview_section` no longer repeats a `chunk_id` sent without `section_id` in its
  error, since it was never looked up (#307).
- `last_data_timestamp` is always the time of an observation. It could be the time CWMS last
  wrote the series, or the wrong one of two times with different UTC offsets. It is now
  absent when the catalog has no observation time, and its description says that it can lag by
  months (#309).
- At `detail=full`, `_observed_publishers_by_office` listed every publisher under every
  office. Each office now lists its own (#304).
- A search with both `office` and `state` and a bad `limit` offered a retry that could only
  fail. The conflict is now reported first, without a retry (#305).
- `cwms_describe_place` and `cwms-tools place describe` no longer cache a rate-limited (429)
  or timed-out (408) project lookup, which left `project` out for 6 hours. The response still
  has the location, and `partial_reasons` now says `project_lookup_temporary` instead of
  `project_lookup_4xx`: wait, then retry. Entries cached by earlier versions are ignored (#291).
- Reading one chunk of an overview section returns the section's title and summary, and
  `next_chunk_id` while more chunks remain, from both `cwms_get_overview_section` and the
  chunk resource. The tool returned empty strings and a null id (#286).
- `cwms://capabilities` includes `data_provenance`, which its other fields refer to, and
  lists `upstream_error` for `cwms_publishers_for_parameter`, which can return it when
  the server is busy (#286).
- `cwms_get_value` with `with_status` no longer compares numbers in different or unknown
  units. A 20 ft reading was reported as 10 above a 10 m flood level. Such thresholds are
  now in `thresholds_unresolved` with reason `unit_mismatch`, and with their value and
  unit when the reading itself has a unit (#277).
- Following `next_begin` no longer loses points that share a timestamp at the 5,000-point
  boundary. `next_begin` is now the first instant left out instead of one millisecond
  after the last point returned (#279).
- NaN, infinite and non-numeric upstream values no longer cause an unstructured error or
  enter a calculation. History returns them as null with `malformed: true` and a
  `malformed_count`. A malformed latest value is an `upstream_error`, and a malformed
  threshold is unresolved (#280).
- A `/timeseries` row that is malformed or has an unreadable timestamp is an `upstream_error` instead of a
  silently dropped point (#280). So is a history response that holds fewer rows than it
  reports, or points from outside the requested window (#278).
- The `window_hours` error names a history command that exists, with its real arguments,
  on both surfaces (#282).
- A seasonal threshold is reported as unresolved when CDA omits the observation's
  unit. CDA answers `unit=EN` for seasonal levels with metric values, so the
  threshold could be compared in the wrong unit.
- Large office catalogs are now complete. CDA's catalog page cursors skip rows and
  return rows from other offices, so offices with more than 5000 locations or
  timeseries (NWDM, NWDP and SWT) could miss places or list ones they do not own.
  Each catalog is now read in one page, and a catalog too large for that fails with
  `upstream_error` instead of returning partial data. Cached catalogs are refetched
  once after upgrading.
- Reads of 300,000 or more points are no longer mistaken for truncated ones.
  `cwms_get_history` and `cwms-tools value history` reported `truncated: true`
  with a `next_begin` on complete rollups, and `cwms_get_value` with a long
  look-back could re-read the data or fail with `upstream_error`. `truncated` on
  a history response now means only that the 5,000-point raw cap applied, and
  rollups never set it.
- `cwms_get_history` and `cwms-tools value history` with `rollup` `hourly` or
  `daily` now align buckets to the UTC offset of the window begin instead of UTC
  (#266). A `-08:00` begin yields calendar days in Pacific Standard Time. Bucket timestamps
  are written in that offset. The new `bucket_offset`
  field (`Z` or `±HH:MM`) names it. The offset stays fixed for the whole window
  and does not follow DST. UTC requests return the same buckets as before. A
  rollup whose begin offset is not a whole number of minutes is rejected with
  `invalid_field`.

## [0.12.0] - 2026-12-13

0.11.0 was prepared (#249) but never tagged or published; its changes ship in this release.

### Added

- Tests that both MCP protocol eras (`2026-07-28` and `2025-11-25`) serve the same
  tools, resources, instructions, results and error shapes, in memory and through
  `cwms-tools mcp serve` over stdio and streamable HTTP, and that the opt-out does
  not reach other FastMCP servers in the process.

### Changed

- `cwms_search_places` / `cwms-tools place search` with `office` omitted no longer returns an
  empty first response on a cold cache (#231). When no curated office's locations catalog is
  cached and the query is not blank, the call searches the first budgeted batch of the curated
  discovery list itself (NWDM, NWDP, SWT, MVS with the default 8 workers). Scope, upstream
  requests and continuation match the explicit curated-list retry the old `no_offices_in_scope`
  hint named: `offices_searched` lists the batch, the rest are in `offices_skipped_for_budget`,
  and `repair_hint` continues over them (`match_found_offices_skipped`, optional, once a match
  has data). `office` is still echoed as omitted. This saves one tool call per cold bare search
  and moves that batch's upstream latency into the first call. Unchanged: a blank query still
  returns the empty `no_offices_in_scope` result and hint, `office=[]` still searches nothing,
  and a cache holding any curated office still searches only the cached ones first.
- `cwms_get_profile` / `cwms-tools value profile` now read a string's depth sensors
  concurrently instead of one after another (refs #237). The profile keeps its
  shallow-to-deep order, the top-level `unit` still comes from the first successful sensor in
  depth order, and failed sensors, `partial` and `partial_reasons` are unchanged; a sensor not
  started when the per-call deadline runs out gets the same temporary `upstream_error` row a
  failed read gets. Reads use the shared `concurrency.map_bounded` (bounded, serial with
  `CWMS_TOOLS_WORKERS=1`). One precedence change: the deadline is checked before each sensor's
  read starts, so a sensor whose turn begins after the budget is spent reports the temporary
  `upstream_error` even where the serial read would have answered from cache without HTTP
  (e.g. a permanent `not_found`); a retry returns the cached answer. An unexpected error on
  one sensor still stops the remaining reads from starting, and a ghost sensor read no longer
  triggers the office-wide timeseries catalog fetch (the profile row keeps only the error code).


- `cwms_search_places` / `cwms-tools search` now fetch the budgeted offices of one call
  concurrently instead of one after another (refs #231, part a). Results, partial reasons,
  skipped offices and repair hints keep their serial order and content. The new shared
  `concurrency.map_bounded` primitive runs on the existing bounded executor with a
  caller-runs drain, so it cannot starve the pool (including with `CWMS_TOOLS_WORKERS=1`,
  where it is serial) and upstream requests stay bounded by the shared permit. The first
  bare search still reads only the cache (part b is unchanged).



- Cache presence probes (`location_catalog_cached`, `ts_catalog_cached`) no longer
  deserialize the cached catalog (#234). A new `Cache.contains` answers membership from
  diskcache's index (honoring TTL, delete/clear and the `--no-cache`/`--isolated` bypass
  like `get`) without unpickling the value or refilling L1. On a cold L1 with 30 warm
  office catalogs (18 MB on disk) the probe across the curated offices drops from about
  83 ms to about 6 ms. A later real read of the same catalog still pays the load once, so
  a bare search that goes on to read every cached office is unchanged overall.

- **Behaviour change:** browse cursors minted before this release (no `order`) are now
  rejected with `invalid_cursor`; restart the browse without `cursor`. Search cursors
  are unaffected (no cursor-version bump).
- Refresh locked dependencies (including cwms-python 1.1.4, pandas 3.1, cryptography 51
  on non-Intel-Mac platforms); the dev type checker floor is now ty 1.4.
- Require FastMCP 4.2.9 (`fastmcp>=4.2.9,<4.3`, MCP SDK 2.3.0), up from 4.0.11. Tool
  schemas, results, and error envelopes are unchanged; the serialized `tools/list` is
  byte-identical.
- The capability `fingerprint` changes: it hashes the verified FastMCP baseline, now
  4.2.9, and two newly recorded verified capabilities (`protocol_eras`,
  `subscriptions_listen_disabled`). Re-pin any cached fingerprint.
- On `2026-07-28` connections the server keeps advertising no `listChanged` or
  `resources.subscribe` and answers `subscriptions/listen` with `-32601`, as it did on
  4.0.11. FastMCP 4.2.5+ serves listen streams by default; this server's catalog is
  static, so `build_server()` removes the listen handler from its own server; the
  process-global FastMCP setting and other servers in the process are untouched.

### Fixed

- Make the two-tier cache safe under concurrent use (#225). The in-process L1 is now
  locked (no `KeyError` when a key is evicted between lookup and recency bump, and an
  expiry can no longer discard a concurrent replacement); writes commit L2 then L1 under
  a per-key stripe lock so tiers never disagree about which write won; an L2 read can no
  longer refill L1 over a newer `set`, `delete` or `clear` (cold reads now take the key's
  stripe lock, so they cannot see a torn file-backed replacement); a non-positive TTL is
  never published to L1; the clock never runs under a lock; and `get_cache`/`set_cache`
  are synchronized so concurrent first callers share one instance.

- Office-code validation now fetches the `/offices` directory single-flight per API root
  (#227): concurrent cold callers share one leader's fetch instead of each starting their
  own, and during an outage only the leader records the 60 s cooldown, timed from the
  failed fetch. Followers wait at most the directory timeout (and no longer than their own
  call deadline), then take the existing degraded path without touching the cooldown. The
  shared preflight session's initialization and header refresh are now lock-protected.
  Single-caller behavior and response fields are unchanged.

- The levels listing now follows CDA's `next-page` cursor (up to 10 pages, with
  repeated-cursor detection and the per-call deadline checked between pages) instead
  of reading only the first 100 rows (#226). A listing that cannot be completed (a
  failed later page, a repeated cursor, an exhausted page budget, or fewer rows than
  CDA's `total`) is never cached and is reported as `level_lookup_status:
  lookup_failed`, never as a `computed` classification. A caller whose wait expires
  before pagination finishes still gets `timed_out`; the lookup keeps running and
  caches the listing only on complete success. Malformed or changing `total` and
  malformed cursors are rejected; they are temporary, a page-budget exhaustion is not. The levels cache key is
  revised, so first-page listings cached by earlier versions are not served as
  complete.

- `cwms_search_places` no longer hides a failed whole-office sibling lookup (#224). The
  failure is reported once per office in `partial_reasons` as
  `<office>: sibling_lookup_failed (<code>)` (unexpected errors as
  `internal_error: <ExcType>`, never the message text) with `partial: true`, on both the
  `parameter` path and the `data_at` discovery path. Barren rows whose lookup was unresolved are
  no longer counted in `nearby_non_matching_count`. The `scope_note`, CLI/MCP parameter
  help, and `nearby_non_matching_count` description now say this (the capability
  fingerprint may change if it hashes tool descriptions).

- `cwms_browse_region` / `region browse` now validate `state` before any upstream call:
  an unknown code is `invalid_field` (as in search), and a lowercase code is normalized
  once and used for the filter, the cursor request hash, and the `state` echo (#229).
- Browse cursors now pin the ordered row identities (as search cursors do), so a
  result that reorders at the same row count between pages is rejected with
  `invalid_cursor` instead of silently skipping or repeating rows (#229).
- **Behaviour change:** an empty or whitespace-only browse `state` now returns
  `invalid_field`; it used to mean no filter. Omit `state` to disable filtering.

- `cwms-tools value get` now checks the shape of every id before fetching any of them, so a
  malformed id anywhere in the list exits 2 with the usage error and no upstream calls.
  Previously the ids before it were fetched and their results discarded.

- CLI data commands and MCP tools now report unexpected internal failures as
  structured `wrapper_bug` errors without including exception details. A failed
  item in `value get` does not prevent the remaining items from running.

## [0.11.0] - 2026-12-13

### Changed

- **Breaking (response contract):** `level_lookup_status` no longer has `unavailable`; it
  was three outcomes in one (#221). Migrate `unavailable` to `no_levels` (the listing
  succeeded, nothing resolved and no read failed upstream; retrying will not change it)
  or `lookup_failed` (the listing failed, or nothing resolved and at least one level
  read failed, even beside non-numeric levels). `level_lookup_temporary` and, on each
  `fetch_failed` entry, `temporary` report the upstream error's flag: a retry may help
  only when it is true (a 404 is permanent). New value
  `partial`: some applicable levels did not resolve. New field `thresholds_unresolved`
  (`[{level_id, reason[, temporary]}]`, reason `fetch_failed`, `malformed_row` or `no_numeric_value`)
  on `cwms_get_value` / `value get`, in both detail modes. Existing values
  (`skipped`, `computed`, `timed_out`) are unchanged.

### Fixed

- `window_hours` is now validated on `cwms_get_value`, `cwms_get_profile`, `value get` and
  `value profile`: an integer from 1 to 8784 (366 days). Zero, negative and
  oversized values (previously a null `ok: true` result or an `OverflowError` traceback)
  return a structured `invalid_field` naming `window_hours`, before any upstream call (#223).
  Wrong-typed input (`1.5`, `abc`) is still rejected by the CLI/MCP framework before the
  tool runs, as for every other argument. The range is in the `schema` output
  (`minimum`/`maximum`). Direct core callers must pass a whole number of hours.
  `cwms_get_profile` previously reported `window_hours <= 0` as `usage_error`; it is now
  `invalid_field` like `get_value`.
- A latest-value read that hit the upstream page cap (300 000 points) no longer reports the last
  point before the cut as the latest value, and never classifies it. The newest period is
  re-read as a short tail anchored at the original end (about three sample intervals, at
  least 1 h, then a twelfth of that); if no complete tail holds a value the call returns a
  temporary `upstream_error` (per-sensor `error` in `cwms_get_profile`) (#240).
- `with_status` no longer reports a reassuring class when a threshold failed to resolve
  (#221). If a level read fails (or a level has no numeric value) while others
  resolve, the result is `status_class: unknown` with `level_lookup_status: partial`,
  the resolved thresholds still carry their relations and deltas, and
  `thresholds_unresolved` names the rest. Previously a failed flood-pool read beside a
  passing lower threshold could yield `nominal` + `computed`.

- `with_status` threshold lookups are now single-flight and run under the worker ceiling
  (#238, completing #220). Repeated or concurrent calls for the same
  `(office, location, parameter, unit, instant)` share one raw lookup instead of
  starting one thread each (each caller still classifies its own observation); all
  upstream requests, including those background lookups, share the
  `CWMS_TOOLS_WORKERS` permit pool; at most 4 distinct lookups run at once (more
  return `timed_out` immediately); and a shared lookup runs under its own deadline.
- History summary and latest-point selection now order points by parsed instant instead of
  comparing timestamp strings (#230), so mixed-precision (`...:00Z` vs `...:00.500Z`) or
  mixed-offset timestamps no longer misorder `first`/`last`/`delta` or the latest value.
  Points with unparseable timestamps are never chosen; of identical instants the
  last-listed wins.
- Upstream requests are now bounded (#220, transport part): default connect (5 s) and
  read (30 s) timeouts, a retry policy owned by cwms-tools (up to 3 retries on
  429/502/503/504 and connection errors, capped backoff, `Retry-After` honored
  but never slept past the budget), and a 60 s per-tool-call deadline that also
  bounds slow-drip bodies and executor queue time. Exhaustion returns a
  temporary `upstream_error` with `retry_after_ms`. Override with
  `CWMS_TOOLS_CONNECT_TIMEOUT`, `CWMS_TOOLS_READ_TIMEOUT` and `CWMS_TOOLS_DEADLINE`
  (ignored under `--isolated`; shown by `config show --resolved`). A 5xx
  `upstream_error` now carries `retry_after_ms` when the server sent `Retry-After`.
  A watchdog also cuts off slowly trickled status/header/chunk lines at the deadline. `Retry-After` values are capped at one day when parsed. The `with_status` threshold
  wait honors the overall deadline.

- `--isolated` now ignores `CWMS_TOOLS_WORKERS` and `CWMS_TOOLS_CACHE_DIR` as
  documented (worker count is resolved lazily, after flags are parsed). `--isolated`
  and `--no-cache` also no longer create the cache directory or write cache
  entries (#239).
- A blank optional bundle setting no longer reaches the API as a literal
  placeholder. Claude Desktop passes an unset `operator_email` through as
  `${user_config.operator_email}`, which was sent as the `From:` header. A blank
  or unexpanded `CWMS_TOOLS_OPERATOR_EMAIL` or `CWMS_TOOLS_API_ROOT` now counts
  as unset.

## [0.10.0] - 2026-10-13

### Added

- `cwms_search_places` / `place search` add `parameter_suggestions` when a
  `parameter` filter drops every match and no office catalog the search read
  publishes that code: up to five similar published codes, so a typo such as
  `Stro` or `elev` points at `Stor` or `Elev` instead of an empty result (#97).
  Treat them as alternatives, not corrections: a close string can be a
  different quantity (`Temp-Water` → `Temp-Air`). A code published anywhere in
  an office the search read gets no suggestions. `repair_hint`, `scope_note`
  and `partial` are unchanged, because the code may still be published in an
  office a later hop searches. No extra CDA calls. The capability fingerprint
  changes.
- `cwms_search_places` / `place search` take an optional `state` (`--state`):
  a two-letter code such as `CA` or `PR` that searches the districts covering
  that state, so a caller who knows only the state need not guess the office
  (#188). `state: "CA"` searches SPK, SPL and SPN; NW districts resolve to
  their rollup (`WA` → NWDP). It only picks offices, so results can still lie
  outside the state. It can't be combined with `office` (`usage_error`), and an
  unknown code is `invalid_field`; `usage_error` is now in the tool's
  advertised error codes. Budget `repair_hint`s list only the state's
  remaining offices, and a search that has covered every one of them ends with
  `scope_note`.
- `cwms://offices` / `cwms-tools offices` add `guidance.coverage`, a static
  table listing the states and major basins of every USACE district. It is
  geography only: whether an office publishes data still comes from CDA. PR and
  VI belong to the Caribbean District (SAA), which is not a CDA office, so they
  appear under SAJ as `proxy_states` (`proxy_for: "SAA"`), separate from SAJ's
  own `states`: SAJ's catalog holds the PR projects.
- `cwms_search_places` / `place search` carry `scope_note` when no match has
  data and no `repair_hint` remains. It says only `offices_searched` were
  covered, so this is not proof the place is absent from CWMS, and points to
  `cwms_list_offices` / `cwms://offices`. It is informational, not a
  continuation, and does not set `partial`.
- `region_hints` gain SPK examples (Folsom Lake, Del Valle) and new SAM
  (Allatoona) and NAE (HKD, BMD) entries, each verified as data-bearing.

### Changed

- `tools/list` is about 6% smaller (68,934 → 64,763 characters). Output schemas
  are re-expressed more compactly without dropping anything (#181): an `anyOf`
  of plain types becomes a `type` list, and `type` is dropped beside a
  `const`/`enum` that implies it. Every field, constraint, description and
  `default` is kept, and responses are unchanged. The error branch's `details`
  description now notes that `reason` may explain recovery, with or without
  `repair`. The capability fingerprint changes.
- **Breaking:** `cwms_search_places` / `place search`'s `repair_hint` now
  uses the same shape as an error envelope's `repair` (#177). `reason` is
  renamed `next_step` (same four values) and `args` is renamed `arguments`;
  `message` and `tool` are unchanged. An agent can now follow a success-side
  hint and an error repair with one code path: call `tool` with `arguments`.
  `cwms_publishers_for_parameter`'s `repair` already had this shape; its
  output schema now declares it instead of an untyped object. The shared
  repair shape gains an optional `message`, so the error branch of every
  tool's output schema lists it too, and the schemas now mark `arguments`
  required (it was always sent, if only as `{}`). Clients that read `repair_hint.args` or
  `repair_hint.reason` must switch to the new names; the old keys are not
  sent alongside them.
- `cwms_search_places` / `place search` now tells an agent it may stop once it
  has a match with data (#191). Before, a name-first search from a cold cache
  returned a `repair_hint` on every hop until all 30 curated offices were
  searched, even after it found the place (Folsom Lake turned up on hop 2, then
  6 more hops followed). When offices are skipped for the fan-out budget after
  a match with data, the hint's `next_step` is now `match_found_offices_skipped`
  instead of `offices_skipped_for_budget`. It keeps the same `arguments`, so
  following it still searches the skipped offices for same-named places
  elsewhere, but following it is optional. With no usable match, the hint stays
  `offices_skipped_for_budget` and should still be followed (#161).

### Fixed

- Name-first `cwms_search_places` / `place search` (no `office`) can now reach
  the South Pacific, South Atlantic and North Atlantic districts. Before this,
  following `repair_hint` to the end for a place like Folsom Lake or Del Valle
  (both SPK) ended with no results, which read as "not in CWMS" (#187). The
  curated discovery list grows from 19 to 30 offices (SPK, SAM, NAE, SPL, NAB,
  SPA, SAW, SAJ, SAS, NAP, NAO), chosen by a 2026-10-12 survey. It also feeds
  `cwms_publishers_for_parameter`, so with `offices` omitted that tool reports
  `complete: true` only once all 30 are indexed.
- An implicit search whose cached matches are all barren records (no
  parameters and no `data_at`) now keeps widening, instead of stopping before
  the office that holds the data.
- `cwms_search_places` / `place search` no longer fails when it matches many
  locations, as SAM's ~60 `Carters*` records did (#190). CDA answers a
  timeseries-catalog `like` pattern over 512 bytes with a 500 (Oracle's
  `REGEXP_LIKE` limit, measured live); the old 2,048-byte cap, which also
  counted URL-encoded bytes, let these through, and the search failed with a
  `temporary` `upstream_error` that no retry could clear. Enrichment now packs
  names into patterns of at most 512 bytes, up to 8 per office per search. A
  failed or skipped lookup leaves only its own rows unchecked: they come back
  with `enrichment_incomplete` (`upstream_error`, `batch_limit`, or
  `pattern_too_long`) and the response sets `partial` with a per-office
  `partial_reasons` entry that says whether to search again or narrow the
  query. A rate limit stops the remaining batches, and the reason gives the
  upstream `retry_after_ms` wait. Unchecked rows are not ghosts. The `parameter` filter keeps them,
  `nearby_non_matching_count` does not count them, and `scope_note` is not
  emitted while any match is unchecked. Before this, rows over the old cap came
  back looking like ghosts with no `partial` signal.
- `cwms_get_profile` / `value profile` reports depth sensors whose catalog
  lookup failed as `partial` / `partial_reasons`. It no longer leaves them out
  without saying so, or answers "no depth-tagged sensors" or `not_found` when
  every sensor is unchecked. A sensor whose read fails keeps its row with an
  `error` code and also sets `partial`, with one `partial_reasons` entry per
  error code. Only a temporary failure is advised as a retry.
- A `cwms_search_places` cursor now fails with `invalid_cursor` if the result
  order changed since it was issued, even when the total is unchanged. Before,
  a page could repeat or skip rows. Cursors issued before this release also
  fail, so restart the search without `cursor`.

## [0.9.0] - 2026-10-12

### Added

- `cwms_describe_place` / `place describe` carry `data_at` (co-located records
  that publish) when the described location is a ghost, matching search and
  browse (#170). The sibling lookup needs the office location catalog; if it
  fails the describe still succeeds, with `data_at` null, `partial: true` and a
  `data_at_lookup_failed: <code>` reason.
- `cwms://offices` and `cwms-tools offices` carry `region_hints` (region ->
  office, with example catalog ids verified as data-bearing, e.g. FTPK, BON,
  FOSS); the static office guidance is now a fingerprint input (#171).

### Fixed

- Office codes are validated once per top-level producer against the CDA office
  directory (#163): an unknown code (`XYZ`) is `invalid_field` with a pointer at
  `cwms://offices` instead of an `ok:true` ghost-looking result, and a
  wrong-case code (`swt`) is normalized to `SWT` and echoed canonically. NW
  district stubs keep `ghost_office` precedence (case-insensitive, even offline).
  The directory is fetched in a single attempt with no retries, and a failed
  fetch starts a 60 s cooldown during which calls skip validation, so a degraded
  directory never stalls a tool. In a multi-office search or publisher index an
  invalid office becomes a partial reason or lands in `offices_error_skipped`;
  the single-survivor re-raise keys on the number of offices requested (not the
  number left after validation), and an explicit list whose offices are all
  invalid raises `invalid_field` instead of returning an empty success (search
  and `cwms_publishers_for_parameter` / `publisher for-parameter` alike).
  `invalid_field` is now advertised for the place, region, value and publisher
  tools on both surfaces.
- `cwms_search_places` / `place search`: a cold-cache name-first search is now
  followable to exhaustion. Whenever offices are skipped by the fan-out budget
  the response sets `partial: true` and carries a `repair_hint` whose
  `args.office` is the skipped offices (followed, when `office` was omitted, by
  the curated offices not yet searched); keep following `repair_hint` while one
  is present, the chain ends when a response carries none. The curated office list is now a
  priority order (NWDM, NWDP, SWT, MVS, ...) so the first follow-up reaches the
  data-rich offices. The `no_offices_in_scope` reason no longer tells the
  caller to omit a field they omitted. A partly-warm cache (some curated offices
  cached, no match) now also carries a continuation hint, and offices that failed
  with a temporary upstream error are reported in `partial_reasons` as
  `temporary_errors_not_retried` so the caller can retry them explicitly (#161).
- `cwms_publishers_for_parameter` / `publisher for-parameter`:
  `coverage.complete` is false when no office was indexed, and a cold cache with
  `offices` omitted returns a `repair` naming the curated offices. A latent
  cache-key mismatch meant previously indexed offices were never recognised as
  cached; fixed. With `offices` omitted, `coverage.complete` is true only when
  every curated office was indexed (#164).
- A location id that differs from the catalog id only by case (`Foss` for
  `FOSS`) now returns `not_found{field: "name"}` with a `retry_with_catalog_id`
  repair on `cwms_describe_place`, `cwms_list_parameters`, `cwms_get_value` and
  `cwms_get_history` (and the CLI equivalents). CDA resolves
  `/locations/{name}` case-insensitively, which previously produced a
  ghost-looking success with `ts_count: 0`. A 404 on describe converts to
  `not_found` only when the catalog agrees the record is absent; otherwise the
  original upstream error is kept (#163).
- `cwms_get_profile` / `value profile` on a parent id the catalog lacks
  (`gwlw_s1` for `GWLW_S1`) returns `not_found` with the `retry_with_catalog_id`
  repair instead of an `ok` profile with `sensor_count: 0`. If the catalog read
  itself fails, the empty profile is kept (#163).
- CLI repairs name runnable commands: a repair built against an MCP tool is
  rewritten to its CLI command (`place search`, `place parameters`,
  `offices`), and the depth-string `repair.alternative` names
  `value profile OFFICE/NAME/PARAMETER` (#96).
- Catalog-built `not_found` and `ghost_location` errors list the endpoints they
  hit in `source.endpoints_called` (previously empty).
- A ghost `value get` / `value history` reads the office catalogs once: the
  co-located sibling lookup no longer repeats the office-wide enrichment (#96).
- A `cwms_browse_region` cursor minted while the office directory was
  unavailable (`swt` passed through) now validates once the directory recovers
  and the office arrives as `SWT`.
- `cwms_search_places`, `cwms_browse_region`,
  `cwms_list_parameters`, `cwms_get_profile` (and the CLI twins) no longer spend
  minutes on large offices: co-located siblings are now found with a one-pass
  spatial index instead of a pairwise O(N²) scan. Measured on NWDM (10,527
  locations) a warm search dropped from 160 s to under 2 s; the cold cost is the
  catalog download itself (≈8 s) (#169).
- `cwms_get_value` / `value get --with-status`: `status_class` no longer reads
  `watch` for a pool inside its conservation zone. The class is now the most
  severe recognized zone among crossed levels (flood > action > watch >
  nominal; floor-type levels such as Top of Inactive or Streambed count as
  nominal; conservation ceilings and flood-pool bases such as Base of Flood
  Control as watch; `unknown` when an unrecognized level above the highest
  crossed floor is also crossed), never the alphabetically-last
  name. Each `thresholds_active` row carries its `zone` (omitted for an
  unrecognized name). With no levels
  defined the class is `unknown` with `level_lookup_status: unavailable`
  (was `nominal`). Duplicate rows are gone: one applicable revision per
  level id (CDA lists every historical revision). Seasonal levels are now
  evaluated at the observation timestamp instead of at their revision date
  (#162). Fingerprint moves (schema descriptions, new `zone` field).
- `cwms_get_history` / `value history`: an inverted or empty window
  (`end <= begin`) is now `usage_error` naming both fields instead of an empty
  `ok: true`; a timezone-less timestamp (previously accepted as a naive local time) is
  rejected as `invalid_field` with the
  fix spelled out, matching the error text (#167). `usage_error` is advertised
  on `cwms_get_history`.
- `cwms_publishers_for_parameter` / `publisher for-parameter`: an explicit
  office list of only NW district stubs (e.g. `["NWO"]`) is now `ghost_office`
  with a same-tool rollup repair (`offices: ["NWDM"]`; CLI `--office NWDM`)
  instead of an empty `ok: true` with no repair, matching `cwms_search_places`.
  When nothing valid survives a list, a stub's `ghost_office` wins over an
  unknown code's `invalid_field`; a list with any valid office still returns the
  partial result. `ghost_office` is advertised on the tool (#183).
- Removed eight zero-byte placeholder fixtures that no test loaded; they failed
  the `check-json` pre-commit hook on every run (#182).

### Changed

- `ghost_location` is now a live error code (it was reserved):
  `cwms_get_value` / `cwms_get_history` (and `value get` / `value history`,
  exit code 12 instead of 3) return it for a catalog record that exists but
  publishes no timeseries. The envelope names the data-bearing co-located
  records and repairs to the same tool on the best one. A depth-tagged sibling
  repairs to a same-tool retry on the shallowest child, with `cwms_get_profile`
  named as `repair.alternative`, so `get_history` never repairs into
  `get_profile` (#96).
- Repairs now retry the same operation with the caller's options preserved
  (window, unit, rollup, detail, with_status); the CLI rebuilds its
  `OFFICE/NAME/PARAMETER` positional (#96, #163).
- A location name absent from the catalog returns `not_found{field: "name"}`
  with a case-insensitive or fuzzy suggestion ("did you mean FOSS") instead of
  a ghost-looking `ts_count: 0` (#163).
- `not_found` for a parameter lists the parameters the location does publish
  and suggests the closest code (#96).
- Argument descriptions: `office` is case-insensitive and normalized; `name` is
  a case-sensitive catalog id (get it from `cwms_search_places`), with the
  `retry_with_catalog_id` repair on a mismatch.
- Capability fingerprint moves (error codes, argument descriptions, the
  `data_at` field on describe).
- `rollup` descriptions steer windows longer than about two days to
  `hourly`/`daily` and state the raw cap and typical size (#168). Fingerprint
  moves.
- Passthrough upstream DTOs (`location`, `project`, `locks`, `raw`) are
  documented as keeping upstream kebab-case keys (`location`/`project`/`raw`
  retain all upstream fields and kebab-case keys at detail=full (wire float
  normalization still applies); `locks` normalized; summary detail prunes); envelope
  fields stay snake_case
  (#172).
- `cwms://offices` resource description no longer mentions internal executor
  details (#172).
- `cwms://overview` index summaries for the reference and sources sections are
  now the first prose sentences, or `Reference section: <title>.` for sections
  with no prose, instead of "---" and a link list; summaries are a
  fingerprint input (#172).
- Unifying the success-side `repair_hint` shape with the error `repair` shape is
  deferred to a later release as a breaking change (#177).
- Server `instructions` and `cwms://capabilities` (`first_call`) state the
  first-call contract: office code + case-sensitive catalog name for the
  place-specific tools (`first_call.applies_to`), the looser discovery
  prerequisites (`cwms_search_places` needs only `query`), case-sensitive
  parameter codes, the typical tool chain, the one-shot path, and that there are
  no forecasts (#171). The README and `place` CLI help no longer call the
  catalog last-data hint "freshness" (#166).
- `with_status` / `--with-status` describe the measured cost (one /levels
  listing plus one read per level; ~1.5 s observed on SWT/FOSS, big offices
  often hit the cap) and the timeout behavior (8 s budget; the value is still returned with
  `level_lookup_status: 'timed_out'` and no thresholds) instead of "often times
  out" (#165). The capabilities `error_handling.timed_out_retry` note says a
  long-lived MCP server keeps the lookup running and caches the levels listing
  ~24 h, so a later `with_status` call often classifies; a one-shot CLI does not.
- `last_data_timestamp` is described as the CDA catalog extent (`latest-time`,
  else `last-update`), which can lag live data by weeks or be null; `cwms_get_value` is the
  freshness source. Field name unchanged (#166).
- Capability fingerprint moves (prose and the new `region_hints` field).

## [0.8.0] - 2026-10-12

### Added

- `cwms://capabilities` carries `issues_url`, where a defect in cwms-tools
  itself is reported, and `issue_reporting`, which says what counts as one (a
  malformed envelope, a repair hint that cannot be followed, a response that
  contradicts its outputSchema) and what does not (ghost records, NW stubs, a
  CDA failure correctly reported as `upstream_error`, a cwms-python bug already
  in `active_workarounds`). The guidance asks an agent to offer the link to the
  user with the symbolic error code, `request_id`, `fingerprint`, and
  `version` rather than filing unasked, and notes the tracker is public. The
  server `instructions` close with the same pointer, and `cwms-tools schema`
  emits `issues_url` for CLI parity. Until now the tracker was named only in
  `pyproject.toml`, `manifest.json`, and the README, which no agent reads
  mid-failure. The new contract prose changes the capability fingerprint
  (#155).
- `cwms_browse_region` and `cwms-tools region browse` accept an optional
  location `kind` filter (`--kind` on the CLI), e.g. `PROJECT`, `LOCK`,
  `SITE`, or `STREAM`, matched case-insensitively against each catalog row's
  `location_kind`. The normalized kind is echoed as `kind` in the response
  when set, and is part of the pagination cursor, so a cursor from a browse
  with a different kind is rejected as `invalid_cursor`. Cursors from browses
  without a kind keep working. `PROJECT` follows the catalog's classification,
  not `/projects`. The new tool parameter changes the capability
  fingerprint (#133).
- `cwms_describe_place` / `place describe` take an opt-in `include_locks` /
  `--include-locks` (#134). For a PROJECT location it lists the project's
  navigation locks; for a LOCK location it reads that lock. Each lock carries
  chamber width, length, normal and maximum lift, volume per lockage, minimum
  draft, and their units (e.g. SWT/WEBB: 110 × 600 ft, 30 ft lift, 9 ft
  draft); `detail=full` adds the nested location and pool-level links. CDA's
  -9999 m "unset" sentinel (it arrives converted, e.g. -32805 ft) is returned
  as `null` and named in the lock's `invalid_fields`. `lock_lookup_status`
  reports `ok`, `partial`, `failed`, or `not_applicable`; a failed lock call
  marks the response `partial` (`lock_lookup_failed`) with
  `lock_upstream_status` instead of failing the describe. One extra upstream
  list call plus one call per lock for a PROJECT (one call for a LOCK),
  and only when requested. The capability fingerprint changes.

### Changed

- The `cwms_describe_place` `lock_lookup_status` field description now says
  that `ok` with an empty `locks` list means CDA listed no locks for the
  project, not that none exist (CDA returns `[]` for some lock-and-dam
  projects, e.g. NWDP/BON). The output schema, and so the capability
  fingerprint, changes (#158).
- A CLI tool command whose producer payload fails its response model now
  writes the structured `{ok: false, error: {code: "wrapper_bug", ...}}`
  envelope to stderr and exits 11, instead of a Python traceback; `value get`
  reports it per item in the batch envelope. The message names the model and
  an error count, never the payload. `cwms-tools offices` now serializes
  through the `cwms_list_offices` response model too. `cwms-tools schema`
  lists `wrapper_bug` for every command with a response model, which changes the CLI contract and the capability
  fingerprint; `cwms://capabilities` now says `error_codes_reserved` are codes
  with no MCP emission path, since the CLI can emit `wrapper_bug` (#158).
- Require cwms-python 1.1.2 or newer, up from 1.0.9 (#130). Failed upstream
  calls no longer print an unstructured `CDA Error: ...` line to stderr next to
  the structured error envelope: cwms-python 1.1 stopped logging failures to
  the root logger, so cwms-tools drops the log filter it used to suppress them.
  A CDA response with an unparseable JSON body now surfaces as an
  `upstream_error` envelope instead of failing later. The capability
  fingerprint changes because it includes the cwms-python version.
- Require FastMCP 4.0.11 or newer (still below 4.1), up from 4.0.3. FastMCP
  4.0.4–4.0.11 include security fixes, among them Host/Origin protection on
  the SSE transport and bounded schema handling in the client. The verified
  FastMCP baseline in `cwms://capabilities` (`fastmcp.verified_against`) is
  now 4.0.11, so the capability fingerprint changes.
- The `cwms://overview` orientation doc records cwms-python 1.1.x findings
  (#132): NWDP's PROJECT-kind parent records for the Pacific NW mainstem
  hydropower projects (Bonneville, Grand Coulee, The Dalles, and others),
  which publish `CBT-*` timeseries, resolving an open question; the
  `get_projects` list call's 406 on cwms-python 1.0.9 and earlier; how the
  catalog's PROJECT kind compares to `/projects`; the new `cwms.locks`
  module and its observed quirks; and other 1.1.x behavior changes.
  The document hash changes.

### Fixed

- `cwms_describe_place` with `include_locks` no longer crashes when CDA lists
  a lock with a blank name (#158). The blank name was cached and then handed
  to cwms-python's `get_lock`, whose argument guard raised a bare `ValueError`
  that escaped the error envelope on both surfaces. A blank name is now a
  malformed response: the lock lookup degrades to `lock_lookup_status:
  failed` (`partial`, `lock_lookup_failed`) and nothing is cached.
- Level lookups classify upstream failures like other CDA calls (#153).
  Listing levels, reading a level, and the seasonal-level bypass for
  cwms-python issue #286 used to report every failure, including our own
  bugs, as a non-retryable `upstream_error` (or `wrapper_bug` on the bypass).
  Now a 404 is `not_found`, a 429 is `rate_limited`, a 5xx or connection
  failure is a temporary `upstream_error`, and a programming error is no
  longer reported as an upstream failure. Failures on the seasonal bypass
  carry `source.workaround: "issue-286"`, and `wrapper_bug` has no MCP emission
  path (it was already listed as reserved there). `value get` with thresholds
  degrades as before: a failed levels listing is still
  `level_lookup_status: unavailable`, and a level whose value cannot be read
  is still left out of the classification.
- A location or project lookup that comes back with an empty body is now
  reported instead of passed off as a record (#137). cwms-python 1.1.2+ turns
  an empty 200/204 body into `{}`. A location lookup then fails with a
  temporary `upstream_error` naming the place, instead of caching `{}` as the
  Location. A project lookup degrades to `partial: true` with the new
  `project_lookup_empty` reason and the location fallback, instead of
  reporting `project: {}` as a complete project. Neither result is cached, so
  the next call asks upstream again. The `cwms_describe_place` `project` field
  description now says it is also null when the project lookup failed, and
  `partial_reasons` is now described, naming each reason and which are
  transient, so the capability fingerprint changes.
- An empty body from the location or timeseries catalog, the levels listing,
  a single level, the seasonal-level workaround, or a timeseries window is now
  reported instead of read as "no results" (#152). Real empty results from
  these endpoints still carry their collection key (`{"entries": []}`,
  `{"levels": []}`, `values: []`) and are unaffected. The `{}` that
  cwms-python 1.1.2+ returns for an empty 200/204 body now fails with a
  temporary `upstream_error` and is not cached. Before this, `{}` could poison
  an office's search, browse, and parameter listings for 6 h, become a bogus
  level row for 24 h, or look like an empty observation window. An empty body
  on a later page of a paginated catalog or timeseries fetch also surfaces as a
  temporary `upstream_error` instead of an unstructured `KeyError`. The cache
  schema version is bumped so entries cached before this fix are discarded.
  The `cwms://overview` gotcha row on cwms-python response parsing now dates
  each change to the release that introduced it: 1.1.2 for the `{}` empty
  body, which the release notes don't mention, and 1.1.1 for interval-based
  chunking. It also says a bare `{}` from a list endpoint is a failed read.
  The document hash changes.
- `cwms-tools place describe` errors for a failed location lookup (`not_found`,
  or the new empty-body `upstream_error`) now name `spec` in `details.field`,
  the command's real argument, instead of `name`, which only exists on the
  MCP tool.
- Error messages from failed location, project, and location-level lookups no
  longer include the upstream exception text, which carried the full request
  URL and response body (#136). They now name the operation, the endpoint or
  place, and the HTTP status (or the exception class for a transport
  failure), matching the catalog and timeseries paths. Error codes and
  `temporary` flags are unchanged.
- Upstream failures that used to escape the structured error envelope now
  return `{ok: false, error: {...}}` with `code: upstream_error` (#131). A CDA
  500 on a value, history, or profile fetch, a dropped connection or timeout,
  and a `RetryError` all reached agents as a raw exception with no `temporary`
  flag. They are now classified (404 `not_found`, 429 `rate_limited`, 5xx and
  transport failures temporary `upstream_error`). `value profile` /
  `cwms_get_profile` degrade only the failing sensor, and
  `cwms_publishers_for_parameter` records a failing office in its coverage
  instead of failing the whole call. Catalog error messages now name the
  operation, e.g. `locations catalog: upstream returned 500 for
  /catalog/LOCATIONS.`
- Cached results now expire inside a long-running MCP server (#135). The
  in-memory cache tier ignored TTLs, so a location catalog, office list, or
  other cached lookup could be served stale for the life of the process. The
  documented namespace TTLs (e.g. 6 h for the location catalog) were enforced
  only after a restart. In-memory entries now carry the same expiry as the
  on-disk cache.
- CLI tool output now matches its MCP counterpart field for field (#143).
  `region browse`, `place search`, `place describe`, `place parameters`,
  `value get`, `value history`, `value profile`, and `publisher
  for-parameter` printed `null` for unset fields, such as `bbox`, `state`,
  and `next_cursor`, and per-row `public_name`, `depth`, and
  `last_data_timestamp`, where the MCP tools omit them. They also left out
  fields that MCP fills with a default, such as an empty `data_at` list. The
  CLI now serializes through the same response models as MCP, so it drops
  the same fields, fills the same defaults, and prints numbers with the same
  declared types (e.g. a float-typed `20` prints as `20.0`). Nulls that carry meaning are
  kept on both surfaces, such as a missing reading's `value`/`timestamp` and
  history's `summary`. So are nulls inside upstream records passed through
  verbatim (`location`, `project`, `raw`).

## [0.7.0] - 2026-09-15

### Fixed

- Installing on an Intel (x86_64) Mac no longer requires building
  `cryptography` from source, which needs a Rust toolchain. cryptography 49+
  ships only arm64 macOS wheels, and it arrives transitively through FastMCP's
  auth dependencies. cwms-tools now declares `cryptography<49` for Intel Macs
  (including x86_64 Python under Rosetta), so `uvx` installs and the `.mcpb`
  bundle there use a prebuilt 48.x wheel. Every other platform requires
  `cryptography>=50`, which includes the fix for CVE-2026-69247. `uv.lock`
  carries both versions, one per platform.
- The MCP server failed at startup with `ImportError: cannot import name
  'McpError' from 'mcp'` whenever it was installed fresh (e.g. the Claude
  Code/Codex plugin's `uvx cwms-tools==0.6.0 mcp serve`). 0.6.0 declared
  `fastmcp>=3.4.2` with no upper bound, so new installs resolved FastMCP 4.0
  and MCP SDK v2, which renamed `McpError` to `MCPError`.
- `place describe` / `cwms_describe_place` now return project metadata.
  With cwms-python 1.0.8 and earlier, every project lookup failed upstream
  with a 406 (`No Format for this content-type and data-type`), not just
  NWDM/FTPK, so `project` was always `null` and the response was
  `partial: true` with `get_project_format_error`. cwms-python 1.0.9 requests
  the v1 JSON format that CDA can serve.

### Changed

- Now requires `cwms-python>=1.0.9`.
- Now requires `cryptography>=50` on every platform except Intel Macs, which
  are capped at `cryptography<49` (see Fixed).
- `describe` summary mode prunes `project` to `project-owner` and
  `authorizing-law`. `--detail full` / `detail="full"` returns the upstream
  project verbatim, including its nested `location` — whose
  `latitude`/`longitude` CDA reports as 0.0 where the Location record has no
  coordinates, so use the top-level `location` instead.
- Retired the `project_format_error_fallback` workaround and the
  `get_project_format_error` partial reason. A 406 from `/projects` now
  degrades like any other 4xx (`project_lookup_4xx`). The capability
  fingerprint moves because the active-workaround list changed.
- Now requires FastMCP 4 (`fastmcp>=4.0.3,<4.1`, built on MCP SDK v2).
  FastMCP allows breaking changes in minor releases, so the bound admits only
  4.0.x patch releases; later minors are adopted deliberately after
  re-verification instead of reaching fresh installs unannounced.
  Resource-miss errors are now constructed the SDK v2 way, and the contract
  introspection reads the snake_case protocol fields.
- **Breaking (wire):** a `resources/read` for a missing overview section or
  chunk now returns JSON-RPC error code `-32602` (`INVALID_PARAMS`, per
  SEP-2164) instead of `-32002`. This matches the code FastMCP 4 itself
  returns for an unknown resource URI, so the server reports "not found" with
  a single code. The `error.data` envelope (`machine_code: "not_found"`,
  `repair`, ...) is still the documented discriminator; it gains a `uri`
  field naming the missing resource exactly as requested (query string
  included), which SEP-2164 recommends.
- The capability fingerprint moves: it folds in the FastMCP baseline this
  server was verified against, which is now 4.0.3.

## [0.6.0] - 2026-07-04

### Changed

- **Breaking:** migrated the shared `ErrorEnvelope` (tool `structuredContent`,
  resource JSON-RPC `error.data`, and CLI stderr — all three carriers) to the
  field shape this repo's own `agent-friendly-mcp` skill checklist mandates,
  deliberately deferred out of #64/PR #77: `retryable` is now `temporary`;
  `field`/`offending_value`/`hint` collapse into a single `details: {field,
  value, reason}` object, present only when at least one member is
  meaningful; `repair: {tool, args}` is now `repair: {next_step, tool,
  arguments, alternative}`; and a new optional `rate_limit_remaining` field
  is reserved for a future upstream signal — omitted from responses (not a
  fabricated `null`) until one backs it. No compatibility shim — this is a
  single breaking migration (pre-1.0, no external SDK consumers to preserve compat for),
  matching the precedent set by #77's resource error-code rename. The
  capability fingerprint moves accordingly since it hashes live output
  schemas and capability prose. Closes #76.
- Trimmed the serialized `tools/list` payload every preloading MCP client
  pays before its first call: ~81.4k chars (~20.4k tokens) down to ~54.1k
  chars (~13.5k tokens), a 34% reduction. The `ErrorEnvelope` schema — full
  and identical in every tool's outputSchema because FastMCP can't flatten
  the `SomeResponse | ErrorRef` return-type Union — is now a single shared
  compact shape (`mcp/output_schema.iserror_output_schema()`, still
  enumerating every `ErrorCode` and the `repair`/`source` nested field
  shapes so resource-blind clients keep the full branch-key set and repair
  contract inline), and tool docstrings, param descriptions, and
  response-field descriptions were tightened throughout to cut duplicated
  prose (the "discover office codes" sentence, repair-hint restatements,
  etc.) without dropping any selection/repair content. A new CI test
  (`test_tools_list_budget.py`) guards the total against regression.
  Closes #67.
- CLI and MCP response `detail` shaping is now defined once in
  `core/shaping.py` and imported by both surfaces, replacing the two drifted
  copies (`mcp/tools.py` `_shape_*` and the inline pruning in each CLI command)
  that caused #45 and #55. Behavior is unchanged; a new CLI↔MCP parity test
  asserts the two surfaces agree field-for-field in both `summary` and `full`
  modes for every tool, so they cannot silently diverge again. Closes #56.

### Fixed

- CLI `place search` and `region browse` ghost-office repair hints named the
  MCP tools (`cwms_search_places` / `cwms_browse_region`) instead of the
  runnable CLI commands, so an agent following the mechanical retry contract
  (#69) invoked a non-existent command and got "no such command" — the exact
  loop #69 was meant to make work. They now name `cwms-tools place search` /
  `cwms-tools region browse`, matching the sibling describe/parameters/value
  commands. The two CLI tests that had locked in the buggy tool names are
  corrected.
- `cwms_get_history` / `cwms-tools value history` raw-point cap
  (`_cap_raw_points`) sorted points by lexicographic comparison of the raw
  timestamp string, not chronologically — so mixed fractional-second
  precision (`…:00Z` vs `…:00.500Z`, where `'.' < 'Z'`) or mixed zone offsets
  could cap on the wrong boundary and derive a `next_begin` that skips or
  duplicates points on continuation. Sorting now keys on the parsed epoch (via
  a shared `_parse_point_timestamp` helper also used by `_next_begin_from_points`).
- The `ghost_office` error envelope was built byte-for-byte identically in
  `core.locations` and `core.catalog`; both now build it from a single shared
  `core.offices.ghost_office_error`, so the guidance text can't drift between
  the single-location-read path and the catalog path (matching how #69 already
  consolidated `NW_STUBS`/`ghost_office_repair`).
- The cold-cache fan-out budget was duplicated verbatim in
  `core.places._fanout_budget` and `core.publishers_index._budget`; both now
  delegate to a single `core.concurrency.fanout_budget`, so tuning the ratio
  can't leave `search_places` and `publishers_for_parameter` enforcing
  different per-call caps.
- The `ErrorEnvelope` carried endpoint provenance twice — a flat top-level
  `endpoints_called` and `source.endpoints_called`, populated identically — so
  every error emitted the same list on the wire twice. Dropped the flat
  top-level field (and its output-schema entry); provenance now lives solely
  under `source`, matching #70's success-side decision to keep it nested.
- Removed a dead `_threading = threading` alias in `core.values` whose comment
  claimed it kept the import live, though `threading` is used directly.

- `cwms-tools schema` (the agent-facing machine contract) was missing a
  `cwms-tools value profile` entry entirely, and `cwms-tools value history`'s
  entry was missing its `--rollup` option, even though both are real, tested
  Typer commands — so a schema-driven agent couldn't discover them. A new
  regression test walks the actual Typer command tree and asserts every
  command has a schema entry whose option list matches the real options
  exactly, so this class of drift can't reoccur silently. Closes #84.
- Removed `source.endpoints_called`/`source.cached` from successful tool
  responses — they were never populated (`mcp.tools._source()` had no path
  to set them) and always reported `[]`/`false`, even on network-hitting or
  cache-served calls, so agents could be misled into treating fabricated
  negative values as real signal. A single tool call can span multiple
  independently cached-or-not sub-calls against different upstream
  endpoints, so a flat list/bool is either silently incomplete or ambiguous
  once real — worse than not advertising it. Error-envelope provenance
  (`error.source.endpoints_called`, which records the one endpoint that
  actually failed) is unaffected — that one has no such ambiguity and was
  already populated correctly. Also fixed `cwms_get_overview_section`,
  the one tool whose success responses carried no `source` at all despite
  the module's own "every successful tool response carries
  `source.fingerprint`" contract — all three of its success branches
  (index, section, chunk) now carry it. Closes #70.
- The capability fingerprint now moves when agent-visible selection prose
  changes, not just when a schema does. Previously a tool `description`
  rewrite, its latency class, a resource's `name`/`title`/`description`, the
  FastMCP server `instructions` string, or the capability-summary prose in
  `capabilities_payload()` (what the server does/does not do, error-handling
  and response-shape guidance, deprecation policy) could all change without
  moving the fingerprint, leaving cached agents unaware their selection
  criteria were stale. `mcp.contract.tool_definitions()` now carries each
  tool's live `description`/`title`; a new `mcp.contract.resource_definitions()`
  live-introspects resource/template `name`/`title`/`description` from the
  real FastMCP registration (merging in `error_codes` from the existing
  hand-maintained inventory, since FastMCP has no introspection point for
  those, plus a new test pinning that inventory's URI set against the live
  one so the two can't silently diverge); a new
  `mcp.resources.capability_contract_payload()` factors out the static,
  non-circular subset of the capability summary (including `tool_latency`) as
  its own fingerprint input; and the server's `instructions` string is now
  read from the live built server via `mcp.contract.server_instructions()`
  rather than a separately-referenced constant. Deliberately excluded as
  runtime-volatile rather than source-controlled prose: `prerequisites.api_root`/
  `user_agent`, the `fastmcp` installed-version/drift diagnostics, and
  `active_workarounds` (all already covered, where relevant, by the existing
  version/runtime-baseline fingerprint inputs). Closes #71.
- `cwms_search_places` pagination cursors are unkeyed base64url(JSON), and the
  `req` field is an unkeyed hash of the query/parameter — anyone can
  construct a valid-looking cursor without ever having called the tool.
  Previously the continuation path trusted a forged cursor's embedded office
  list (up to 200 offices) directly, bypassing the per-call uncached-office
  fan-out budget the fresh-request path enforces — a hand-crafted cursor
  could drive up to 200 real upstream calls in one continuation instead of
  the small per-call cap. The cursor's office list is now re-run through the
  same budget check (`_run_fanout`) on every continuation, not just the
  first call: a legitimate multi-page search pays no extra cost (the locked
  offices are normally still cache-hot moments later), while a forged cursor
  naming many never-cached offices — or, rarely, a legitimate cursor whose
  locked offices fell out of cache between pages — is rejected outright as
  `invalid_cursor` (no upstream calls spent) rather than silently searching
  a smaller office set than the cursor promised. Closes #72.
- Task-response models (`SearchPlacesResponse`, `DescribePlaceResponse`,
  `ValueWithContextResponse`, and the rest of the success-branch tier in
  `core/models.py`) now forbid extra fields (`extra="forbid"`), so every
  outputSchema's success branch advertises `additionalProperties: false`
  instead of `true`. Previously an undeclared producer field silently passed
  through unvalidated and unfingerprinted (combined with #71's since-closed
  fingerprint gap, a field could appear or drift with no signal at all).
  Closing the models surfaced fields that were only ever tolerated via the
  old `extra="allow"` hatch and needed to become real, declared fields:
  `ActiveThreshold.level_id`/`.source_workaround` (detail=full only),
  `ValueWithContextResponse.level_lookup_status` (a new `LevelLookupStatus`
  enum; always present, per `core.values.get_value`'s own docstring), and
  `PublishersForParameterResponse`'s `_observed_publishers_by_office`
  diagnostic (detail=full only; needs `alias`+`serialize_by_alias=True`
  since pydantic forbids a literal underscore-prefixed field name). It also
  surfaced a real bug: `cwms_describe_place`'s producer emitted top-level
  `source_workaround`/`upstream_status` keys purely to feed `source.workaround`/
  `source.upstream_status` — never popped, so every response (both MCP and
  CLI) leaked a redundant, undocumented duplicate of that same information;
  now popped on both surfaces. Also completed a previously half-wired
  feature: `cwms_search_places` results now carry the raw upstream location
  DTO under `raw` at `detail=full` (dropped in `summary`) — the shaping
  layer already had this exact stripping logic, but the producer never
  actually included the field, so it was dead code; `cwms_browse_region`
  deliberately still omits it (an existing, unchanged design decision — an
  agent browsing a region doesn't need every per-row DTO). DTO facades
  (`CdaLocation`, `CdaProject`) are a different, currently-unwired tier and
  keep `extra="allow"` by design. Closes #74.
- Removed `idempotentHint: true` from every tool annotation (all 10 tools
  across `mcp/tools.py` and `mcp/server.py`). The MCP spec only assigns
  `idempotentHint`/`destructiveHint` meaning when `readOnlyHint` is false —
  every tool here is read-only, so asserting `idempotentHint: true` claimed
  protocol semantics that don't apply in this branch rather than omitting a
  hint the spec doesn't define here. Closes #75.
- `ghost_office` errors no longer discard the agent's original call intent.
  Previously every ghost-office repair pointed at `cwms_browse_region`
  regardless of which tool actually failed — e.g. `cwms_get_value(office=NWO,
  name=FTPK, parameter=Elev)` told the agent to call
  `cwms_browse_region(office=NWDM)` instead, dropping `name`/`parameter` and
  forcing re-orchestration (browse, re-find the place, re-call `get_value`).
  The repair now retries the SAME failing tool/CLI command with the SAME
  original arguments, only `office` swapped to the NW rollup target
  (`core.offices.ghost_office_repair`, wired at each MCP tool handler and
  CLI command). CLI commands with no `--office` flag (`place
  describe`/`parameters`, `value get`/`history`/`profile` — these take a
  combined `OFFICE/NAME[/PARAMETER]` positional instead) get a repair
  naming the actual CLI invocation (e.g. `cwms-tools value history`) with
  CLI-native argument names (e.g. `begin`/`end`, not the MCP tool's
  `begin_iso`/`end_iso`), not the MCP tool name — a repair combining an
  MCP tool name with CLI-only argument names would be callable on neither
  surface. Consolidated the NW-stub/rollup map, previously triplicated
  across `core.catalog`, `core.locations`, and `mcp.resources`, into a
  single canonical `core.offices` home. Core no longer builds this repair
  itself (it doesn't know which tool/command is calling); a core-level
  `ghost_office` error now carries `repair: null`, unaffected by this
  change. Closes #69.
- Error envelope `field` now names a real, retryable tool parameter or CLI
  flag instead of a producer-internal or synthetic name. `ghost_office`
  errors reported `field: "office_id"` (the CDA-facing name `core.catalog`/
  `core.locations` use internally), but every MCP tool's actual parameter
  is `office`; an agent applying mechanical field-level repair would retry
  with a rejected argument name. Bounding-box validation errors reported
  `field: "bbox"`, which isn't a real argument on any surface — the four
  corners are separate params/flags. `field` is now translated at every
  output boundary (`mcp.tools.stamp_envelope`, `cli.render.emit_error`, and
  the `value get` bulk per-item path) via a small internal→surface name
  map (`core.errors.surface_field_name`); bbox errors now name the first
  missing corner in canonical south/west/north/east order. `place
  describe`/`parameters` and `value get`/`history`/`profile` have no
  `--office` flag (they take a combined `OFFICE/NAME[/PARAMETER]`
  positional instead), so those five commands redirect the same
  `office_id` producer field to their own actual positional argument
  (`spec` for `place describe`/`parameters`; `id_specs`/`id_spec` for
  `value get`/`history`/`profile`) instead of the (nonexistent, for them)
  `office`. Scoped to the `ghost_office`/bbox mismatches this issue
  reported: `value.py`'s pre-existing `_parse_id` malformed-spec-shape
  error (a separate site, shared across all three `value` commands) still
  emits its own established `field: "id"` convention unchanged. Core-level
  tests still assert the internal producer name unaffected. Closes #68.
- `cwms_search_places`/`cwms_browse_region` (and their CLI equivalents) no
  longer set `truncated: true` when a `limit` cap is hit. `truncated` is
  meant for genuinely unrecoverable caps (as `cwms_get_history` already
  handles correctly); search/browse results are always fully pageable via
  `has_more`/`next_cursor`, so reporting `truncated: true` there could
  cause an agent to give up or over-narrow its query instead of paging.
  `truncated` now always reports `false` for these two tools. Documented
  that this is orthogonal to `cwms_search_places`'s pre-existing
  `offices_skipped_for_budget` (a separate signal for scope — as opposed
  to row — incompleteness), so `truncated: false` never implies every
  requested office was searched. Closes #73.
- `cwms_get_history`/`cwms-tools value history` now cap raw points returned
  under the default `rollup='raw'` at `MAX_RAW_HISTORY_POINTS` (5,000). The
  only prior bound was the upstream 300,000-point page cap, so a naive
  default call over a long window on a high-frequency series (e.g. 90 days
  of 15-minute data) could return tens of thousands of rows — a context
  bomb the tool's own docs warned about without preventing it. Points are
  sorted by timestamp before capping (defensive against an out-of-order
  upstream response) so the kept prefix and derived `next_begin` can't skip
  a point. Capped responses set `truncated: true` and a `truncation_hint`
  that either points at `next_begin` (to continue) and `rollup='hourly'/
  'daily'` (for a compact summary of the full window in one call), or, when
  the upstream page cap *also* fired before reaching the requested window
  end, clarifies that `summary`/`buckets` only cover the fetched prefix —
  switching `rollup` does not recover full-window coverage in that case.
  `summary` and `value_count` are otherwise unaffected by the local cap —
  both still reflect the full fetched window, not just the capped `values`.
  Also reworded the upstream-page-cap `truncation_hint` to name the actual
  callable parameter (`begin_iso`) instead of the opaque `next_begin`/
  `--begin`/`--end` phrasing. Closes #66.
- `cwms_get_profile` now sets protocol `isError: true` on failure like every
  other tool — it was the only tool missing the `@iserror_aware` decorator, so
  its `{ok: false, error: {...}}` envelope previously came back as a plain
  (non-error) tool result. Closes #64.
- Every tool's error response now matches its own published `outputSchema`:
  `_error_tool_result` was constructing `structuredContent` directly and
  bypassing FastMCP's automatic `{"result": ...}` wrap that every tool's Union
  return type (`SomeResponse | ErrorRef`) requires, so error payloads didn't
  conform to the schema success payloads do. Closes #64.
- The `cwms://overview/{section_id}` and `.../chunk/{chunk_id}` resource
  read failures now carry the *same* `ErrorEnvelope` shape tool failures use
  in `error.data`, with only the two renames the JSON-RPC carrier requires
  (`code`→`machine_code`, `message`→`human_message`). This is a breaking
  change to that JSON-RPC `error.data` shape: the bespoke `recoverable` flag is
  gone, and `machine_code` is now the generic `not_found` (matching the code
  `cwms_get_overview_section` already returns for the identical failure)
  instead of the resource-only `section_not_found`/`chunk_not_found` strings.
  Agents branching on those specific strings need to switch to `not_found` +
  the `field` value (`section_id` or `chunk_id`). Each `cwms://` resource's
  possible error codes are now also listed alongside its entry in
  `RESOURCE_INVENTORY`/the `cwms://capabilities` `resources` list (mirroring
  `tool_error_codes`) and are part of the capability fingerprint, so this
  change (and any future resource error-contract change) moves the
  fingerprint. Closes #64. The deeper envelope field-shape migration
  (`temporary`, `details`, `repair.next_step`) this repo's own
  `agent-friendly-mcp` skill now mandates is deliberately out of scope here —
  tracked separately in #76.
- `cwms-tools publisher for-parameter` no longer leaks the internal
  `_observed_publishers_by_office` diagnostic field in its default output. The
  CLI now matches the `cwms_publishers_for_parameter` MCP tool: summary mode
  (the default) strips the field, and a new `--detail full` toggle preserves it
  for debugging. Closes #55.
- Numeric values in tool and CLI responses are now rounded to 6 significant
  figures at the serialization boundary, removing the IEEE-754 noise that unit
  conversion injected (e.g. a water temperature surfaced as
  `68.55000000000001 °F` / `20.305555555555557 °C`). CWMS exposes no
  sensor-precision metadata, so consumers could not strip this themselves;
  6 sig figs sits well below any plausible sensor resolution, so no real signal
  is lost. Rounding is significant-figures (not fixed-decimals) so it holds
  across the huge magnitude range of CWMS parameters (temps ~20, flows in
  thousands of cfs, volts ~12). Coordinates (`latitude`/`longitude`, bbox
  bounds) and cost fields are carved out to preserve citation-grade precision.
  Applies uniformly to the MCP and CLI surfaces. Closes #45.
- `cwms_get_overview_section` no longer requires `section_id` — omitted, it
  now returns the same index as the `cwms://overview` resource, so
  resource-blind clients have a real discovery path instead of hitting a
  tool that required a slug only the resource could teach them. Added
  `cwms_list_offices`, the matching tool fallback for `cwms://offices`
  office-code discovery. The `not_found` repair hint on a missing overview
  section is now an actually-callable `{}` args set (was a non-callable
  placeholder string) and the error message enumerates the real section
  slugs — fixed on both the tool and the `cwms://overview/{section_id}`
  resource. The capability summary no longer claims a
  `$defs/ErrorEnvelope` schema path that deployed schemas don't have (they
  inline all definitions). Closes #65.
- `core.offices.list_offices()` (backing the `cwms://offices` resource, the
  CLI `offices` command, and the new `cwms_list_offices` tool) now treats
  cache init/read/write failures as best-effort instead of letting them
  escape as unstructured errors — a broken cache directory or corrupted
  store previously bypassed the documented "degrades to a fallback slice"
  behavior that only guarded the upstream fetch. Closes #78.

## [0.5.0] - 2026-06-16

### Added

- `cwms_search_places` now returns a structured `repair_hint` when a bare-name
  search resolves to no office in scope (the common "I know the place but not
  the USACE office" case). Instead of an empty result with only the generic
  `no_offices_in_scope` reason, the response names a concrete, copy-paste
  retryable office list (the curated data-bearing set: NWDM/NWDP regional
  rollups plus the district-publishing offices) under
  `repair_hint.args.office`, echoing the caller's `query`/`parameter`. The
  bare-name path is no longer a dead end resolved only by guessing office
  codes. (Adds a `repair_hint` field to the response schema, bumping the
  capability fingerprint.) Closes #24.

- `cwms_get_history` now supports server-side time aggregation, cutting the
  token cost of the most common "how has X changed over N days?" question:
  - A `summary` block (first, last, min, max, mean, delta, count over the
    window's non-null observations) — the key is always present (null only when
    the window has no numeric observations) — so agents no longer pull every
    hourly point and hand-compute deltas (a token cost and a correctness risk).
  - A new `rollup` parameter (`raw` (default) | `hourly` | `daily`; CLI:
    `--rollup`) downsamples server-side. `hourly`/`daily` return per-bucket
    `{timestamp, min, max, mean, count}` rows in a new `buckets` field (with an
    empty `values`), bucketed on UTC hour/day boundaries — a handful of rows
    instead of hundreds.
  (Adds `rollup`/`summary`/`buckets` to the response schema and a `--rollup`
  CLI option, bumping the capability fingerprint.) Closes #25.

- `cwms_get_profile` MCP tool + `cwms-tools value profile` CLI command: read an
  entire depth-tagged sensor string in one call instead of one `cwms_get_value`
  per depth. Given a parent string (e.g. `GWLW_S1`) and a parameter, it finds
  the co-located depth sensors that publish it, fetches each one's latest value,
  and returns them sorted shallow→deep with structured `depth: {value, unit}`.
  A single dead sensor degrades to `value: null` + an `error` code rather than
  failing the whole profile; when no sensors match, `note` explains recovery.
  Closes #26.
- Structured sensor depth on search/browse results: `cwms_search_places` and
  `cwms_browse_region` rows now carry a `depth: {value, unit}` field when the
  location id is a depth-tagged WQ sensor (e.g. `GWLW_S1-D3,0ft` →
  `{value: 3.0, unit: "ft"}`, `BECR-D042,5m` → `{value: 42.5, unit: "m"}`),
  removing the guesswork that the comma is a decimal point and that the
  trailing `,0ft` does not mean "0 ft". Closes #27.
  (Adds a tool, a CLI command, and the `depth` response field — bumps the
  capability fingerprint.)
- CLI help parity (docs only, no behavior change): `place search`'s `--office`
  help and docstring now advertise that omitting `--office` on an empty scope
  returns a top-level `repair_hint` (Closes #33), and the `place search` /
  `region browse` docstrings now note that depth-tagged sensor rows carry a
  structured `depth: {value, unit}` (Closes #34). Both fields were already
  emitted; only the CLI help lagged the MCP wording.

### Changed

- Tool failures now set the protocol-level `isError: true` flag in addition to
  carrying the structured `{ok: false, error: {...}}` envelope in
  `structuredContent`. The envelope remains the stable, branchable contract —
  agents should still discriminate on the `ok` field — and `isError` is an
  additive signal for MCP clients that key on it. Implemented by returning
  `ToolResult(is_error=True, structured_content=<envelope>)` from every tool's
  error path. The FastMCP runtime baseline records this under
  `VERIFIED["tool_error_iserror"]` (moved from `FALLBACKS`), which bumps the
  capability fingerprint. Closes #19.

## [0.4.0] - 2026-06-10

### Added

- `cwms://offices` MCP resource: the USACE office directory (name, long name,
  type, reporting parent for all ~68 offices) so agents can discover valid
  `office` parameter values without out-of-band knowledge. Carries the NW
  regional-rollup guidance (query NWDM/NWDP, not the NWO/NWK/NWS/NWP/NWW
  district stubs) and degrades to a documented fallback slice with
  `partial: true` when upstream is unreachable on a cold start. Cached 7 days.
  Every tool's `office` parameter description, the server instructions, and the
  `ghost_office` repair hints now point at it. (Adding the resource bumps the
  capability fingerprint.) Closes #21.

- `cwms-tools offices` CLI command: the CLI analog of the `cwms://offices`
  resource, sharing the same core. Lists the office codes the `--office` option
  expects plus the NW regional-rollup guidance, so CLI agents can discover valid
  codes instead of relying on out-of-band knowledge. Every `--office` help
  string now points at it. (Adding the command bumps the capability fingerprint.)

- Agent-friendly GitHub hardening (no runtime changes):
  - `AGENTS.md` is now the canonical instructions file; `CLAUDE.md` is a thin
    `@AGENTS.md` pointer.
  - `.github/dependabot.yml` for `uv` and `github-actions` weekly updates.
  - `.gitattributes` normalizes line endings (`* text=auto eol=lf`).
  - CI gains a `ci-success` aggregate gate (the single required status check) and a
    PR-only `dependency-review` job.
  - All third-party GitHub Actions are pinned to full commit SHAs.
- MCPB bundle packaging: `manifest.json` generated from `pyproject.toml` and the
  live server by `scripts/gen_manifest.py`, packed into an installable `.mcpb`
  on release (`.github/workflows/mcpb.yml`). Manifest staleness is guarded by a
  prek hook, the CI `verify` job, and `tests/test_manifest.py`.
- CI now tests on Python 3.14, with the macOS/Windows checks bumped to 3.14.

### Fixed

- `cwms_search_places` no longer silently swallows per-office errors: a single
  NW-stub office (NWO/NWK/NWS/NWP/NWW) now returns the `ghost_office` envelope
  with its repair hint, and a failing office in a multi-office fan-out is
  reported via `partial: true` + `partial_reasons`.
- The ghost-office repair hint from single-location reads now points at
  `cwms_browse_region` (was a useless empty-query `cwms_search_places` call).
- Error responses now carry `source.fingerprint`, matching success responses.

### Changed

- Modernized for the Python 3.11 floor: ruff `target-version` raised to `py311`;
  the str-mixin enums (`ErrorCode`, `Detail`, `Unit`, `StatusClass`) converted to
  `enum.StrEnum`; and `datetime.timezone.utc` replaced with `datetime.UTC`. No
  agent-visible output or capability-fingerprint changes.
- Release pipeline hardening: a tag-gated `verify` job fails unless the git tag,
  `pyproject` version, and latest CHANGELOG heading agree; PyPI publish uses
  `skip-existing` for safe reruns; least-privilege top-level `permissions`; and
  the dist upload fails fast on no files.
- Tool `outputSchema`s now document the full error envelope (`code`, `field`,
  `repair`, `retryable`, `retry_after_ms`, `request_id`) instead of an opaque
  `error` object. Wire shape is unchanged.
- Removed dead error codes `session_unconfigured` and `truncated` from the
  error contract; `ghost_location`, `publisher_unavailable`, and `wrapper_bug`
  are now advertised as reserved (planned, not yet emitted) in
  `cwms://capabilities`, which also documents the live/reserved/per-tool
  code-list relationship.
- Responses now omit null-valued fields instead of serializing them; `value`
  and `timestamp` on observations keep explicit nulls (null = no observation).
  The convention is documented in `cwms://capabilities` under `response_shape`.
- `invalid_cursor` errors now echo the offending cursor/context in
  `offending_value`, bounded to 64 characters against forged-token payloads.
- The capability summary now reports the FastMCP verification baseline
  (`verified_against`, `drift`) and declares the deprecation policy; the
  baseline is folded into the capability fingerprint.
- MCP resources have explicit agent-facing names and titles (`capabilities`,
  `overview-index`, `overview-section`, `overview-chunk`) instead of leaked
  Python identifiers.
- Error envelopes carry `protocol_request_id` (the JSON-RPC request id) when
  the runtime exposes it, alongside the server-generated `request_id`.
- The fastmcp dependency floor moved from `>=3` to `>=3.4.2`; the capability
  baseline was re-verified against 3.4.2 (protocol `isError: true` with
  structured content is now possible — migration tracked in issue #19).

### Removed

- Dropped Python 3.10 support; the minimum is now Python 3.11
  (`requires-python = ">=3.11"`). 3.10 reaches end-of-life in October 2026.

## [0.3.0] - 2026-06-06

Agent-friendliness remediation (M-1, M-2, C-1, m-4–m-7): opaque cursor
pagination, history continuation, structured CLI schema, tool annotations,
latency metadata, and CLI contract folded into the capability fingerprint.

### Added

- **Opaque cursor pagination on `cwms_search_places` / `cwms_browse_region`.**
  Both tools now accept an optional `cursor` parameter (CLI: `--cursor`).
  Success responses carry `has_more` and `next_cursor`; when `has_more` is
  `true`, pass `next_cursor` as `cursor` on the next call to continue paging
  without repeating the search. The cursor encodes the office set so the
  fanout is locked across pages.
- **History window-continuation via `next_begin`.** When `cwms_get_history`
  truncates a response at the upstream 300 000-point limit it now sets
  `next_begin` (ISO-8601) in the response, giving the exact timestamp to
  pass as the next `begin_iso` / `--begin` to continue the window without
  overlap or gap.
- **`invalid_cursor` error code** (exit 2). A malformed or mismatched cursor
  returns `error.code = "invalid_cursor"`. Cheap mismatches — an undecodable
  token, a changed query/parameter, a malformed offset, or a cursor combined
  with an unlimited limit — are rejected before any fan-out. Catalog-shift
  staleness (the result-set size changed since the cursor was minted) is
  detected after the result set is assembled, which may have touched the
  network or cache depending on cache state.
- **`openWorldHint` and `idempotentHint` annotations** on all eight MCP tools.
  The seven live-CDA tools declare `openWorldHint: true` and `idempotentHint: true`;
  the bundled local-content tool (`cwms_get_overview_section`) declares `openWorldHint: false`
  so clients know which tools reach external services.
- **Per-tool latency metadata in `cwms://capabilities`** (`tool_latency`).
  Each tool entry lists its expected latency class (`local`, `cached`, `network`,
  `slow`) so agents can budget timeouts before calling.
- **Structured CLI `schema` output.** Each command entry now includes an
  `arguments` list (positional arguments with name, type, required, variadic),
  an `options` list (flags with name, type, default, enum, required,
  repeatable), a per-command `error_codes` list (each `{code, exit}` the
  command can emit), and a `latency_class` field.
- **CLI command contract folded into the capability fingerprint.** The
  fingerprint now covers the full CLI command schema in addition to the MCP
  tool/resource surface, so any change to a command's flags, error codes, or
  latency class moves the fingerprint.
- **Explicit `ok: true` discriminator** on all success responses. Every
  successful task response now carries `ok: true` alongside the existing
  `ok: false` on error envelopes, giving agents a single boolean to branch on
  without inspecting content.

### Changed

- Capability fingerprint value changes (additive surface growth). Agents or
  clients that cached the v0.2.0 fingerprint should re-walk `cwms://capabilities`
  on first call.
- Tool input/output schemas gained fields (`cursor`, `has_more`, `next_cursor`,
  `next_begin`, `ok`). These are all additive; existing callers that ignore
  unknown fields are unaffected.

### Known Limitations

- **m-5 (completion for resource-template variables) deferred.** FastMCP 3.3.1
  exposes no completion hook for URI-template variables; agents discover valid
  `{section_id}` values via the `cwms://overview` index resource. This will be
  revisited when the hook lands upstream.
- The MCP `isError` flag on tool failures remains framework-limited (FastMCP
  cannot set it alongside structured content). The in-band `ok: false`
  discriminator is the documented and tested contract.

## [0.2.0] - 2026-05-20

Agent-friendliness contract fixes from a cross-model (Claude + Codex) review of
the MCP server and CLI.

### Added

- **`cwms_browse_region` / `region browse` now cap results** with a `limit`
  (default 50; `--limit`/`-n` on the CLI, `0` for no cap). Responses carry
  `total_count`, `truncated`, `limit`, and a `truncation_hint`, and data-bearing
  rows sort ahead of ghosts so a capped browse keeps the useful records. Closes
  the unbounded-list hazard where a no-filter browse of a large office could
  return thousands of rows.
- **Browse results now carry `parameters` and `data_at`**, matching
  `cwms_search_places`. Previously `BrowseRegionResponse.results` was typed as
  `PlaceSummary` (which declares both) but never populated them.
- **`SearchPlacesResponse` now declares `total_count`/`truncated`/`limit`** as
  schema fields so the MCP output schema documents the pagination the tool
  already returned (it had relied on `extra="allow"`).
- **`cwms://capabilities` now publishes a per-tool error catalog**
  (`tool_error_codes`): the `error.code` values each tool can return, so an
  agent can branch per tool instead of against the global enum. The per-tool
  codes are folded into each tool's fingerprint definition.

### Changed

- **CLI structured errors now go to stderr in one consistent shape.** Every
  command emits failures as the full `{ok: false, error: {...}}` envelope (with
  `code`, `request_id`, `hint`, `repair`, …) on stderr; stdout stays
  success-only. Replaces three divergent shapes (full envelope, a hand-built
  partial dict, and a string-valued `error`). The bulk `value get` aggregate
  remains the stdout payload (per-item failures inline, non-zero exit), now
  declared as an explicit exception in `cwms-tools schema`'s `machine_profile`
  (`success_stream` / `error_stream` / `error_stream_exceptions`).
- **MCP error channels are now consistent.** The `cwms_get_overview_section`
  tool's miss returns the same in-band `{ok: false, error: {...}}` envelope
  (code `not_found`) as the seven task tools, replacing its bespoke
  `{error, repair}` shape. Overview `resources/read` misses now raise a JSON-RPC
  error carrying `machine_code`/`human_message`/`repair`/`recoverable` in
  `error.data`, instead of returning an error-shaped 200 body that didn't match
  the section schema. `cwms://capabilities` documents both channels under
  `error_handling` (tool errors discriminate on `ok`, not the protocol `isError`
  flag, which FastMCP cannot set alongside structured content).
- `cwms_publishers_for_parameter` coverage now distinguishes
  `offices_error_skipped` (catalog fetch errored) from
  `offices_skipped_for_budget` (hit the per-call fanout budget), so the agent
  can tell a retry case from a "re-run to continue indexing" case. The internal
  per-office handler now catches `CwmsToolsError` specifically rather than bare
  `Exception`, so genuine bugs surface instead of being silently absorbed into
  coverage. The per-call fetch budget is now consumed on *attempt* (not just on
  success), so a run of erroring uncached offices can't exceed the cap.

### Removed

- Dropped the `timeout` and `catalog_cursor_invalidated` error codes. They were
  advertised in the capability summary, CLI schema, exit-code map, and
  fingerprint but never emitted by any code path. Removing them keeps the
  advertised error surface honest. (Both were unreachable; this changes the
  capability fingerprint.)

### Fixed

- **Capability fingerprint is now identical across surfaces and covers tool
  schemas.** Previously `cwms://capabilities` hashed an empty tool set while the
  CLI `fingerprint` command and each tool's `source.fingerprint` hashed tool
  names only, so the three disagreed and a schema change did not move the
  fingerprint — defeating `fingerprint_scope: "schema-contract"`. A new
  `mcp/contract.py` extracts the real registered tool definitions (input/output
  schemas + annotations) once and feeds the single `canonical_fingerprint()`
  used by all three surfaces.
- **HTTP 429 is now classified as `rate_limited`** (retryable) with
  `retry_after_ms` parsed from the upstream `Retry-After` header, instead of the
  previous non-retryable `upstream_error` — so a backing-off agent waits and
  retries instead of giving up.
- **`publisher for-parameter` no longer leaks tracebacks.** It now wraps core
  failures like its sibling commands, so a propagating error becomes a
  structured envelope with the mapped exit code instead of an uncaught
  traceback on exit 1.
- **`value history` reports the precise offending field** (`begin` or `end`) on
  a bad timestamp instead of the lumped `begin/end`.
- **A negative `limit` on `cwms_search_places` / `cwms_browse_region` now returns
  a `usage_error` envelope** instead of an unstructured server error (the core's
  `ValueError` was not caught by the tool's `CwmsToolsError`-only handler).

## [0.1.0] - 2026-05-19

Initial public release. Agent-friendly read-only tools for the USACE
[CWMS Data API](https://cwms-data.usace.army.mil/cwms-data/), exposed
as both a [FastMCP 3](https://gofastmcp.com/) server and a
[Typer](https://typer.tiangolo.com/) CLI over one behavioral core.

### Added

- **MCP server** (`cwms-tools mcp serve --transport stdio|streamable-http`)
  with eight tools and four resources:
  - Tools: `cwms_search_places`, `cwms_describe_place`,
    `cwms_list_parameters`, `cwms_browse_region`, `cwms_get_value`,
    `cwms_get_history`, `cwms_publishers_for_parameter`,
    `cwms_get_overview_section`. All declared `readOnlyHint: true`.
    Every task tool returns a concrete pydantic v2 model so FastMCP
    derives a full `outputSchema` (properties, types, nested
    `PlaceSummary` / `ActiveThreshold` shapes).
  - Resources: `cwms://capabilities`, `cwms://overview` (index),
    `cwms://overview/{section_id}{?detail}` (RFC 6570 query-param
    template), `cwms://overview/{section_id}/chunk/{chunk_id}`.
    (`cwms://offices` and `cwms://parameters` deferred to v0.2 along
    with their backing data sources.)
  - Every tool accepts a `detail: summary | full` toggle that changes
    response density (not shape).
  - Every successful task response carries `source.fingerprint`
    (the capability fingerprint at call time), `source.workaround`
    (set when a cwms-python bug mitigation fired), `source.endpoints_called`,
    and `source.cached`.
- **CLI** (`cwms-tools`):
  - Inspection affordances: `whoami`, `env`, `config show --resolved`,
    `fingerprint`, `schema` (machine-readable command tree + error
    codes + exit-code map).
  - Task tools: `place {search,describe,parameters}`, `region browse`,
    `value {get,history}`, `publisher for-parameter`.
  - Global flags: `--machine` / `--json`, `--no-cache`, `--isolated`.
    Auto-enables machine mode on non-TTY stdout.
  - `mcp serve` subcommand with `_StdoutGuard` so stdio MCP traffic
    can't be corrupted by stray writes from logging or rich.
- **Catalog enrichment**: every search/browse result carries
  `parameter_count` (ghost detection), `publishers` (ranked by
  trust), `last_data_timestamp` (freshness), and `co_located` (other
  ids within ~100 m).
- **NW District stub repair**: requests against `NWO/NWK/NWS/NWP/NWW`
  short-circuit with `error.code = ghost_office` and a `repair` hint
  pointing at `NWDM` or `NWDP`.
- **Wrapper landmines covered**:
  - cwms-python issue #286 (seasonal levels): the seasonal-level
    workaround in `core/_workarounds.py` routes around
    `get_level_as_timeseries` and hits `/levels/{id}/timeseries`
    directly; responses carry `source_workaround: "issue-286"`.
  - `get_project` format-error fallback to the underlying Location
    with `partial: true, partial_reasons: ["get_project_format_error"]`.
  - `get_timeseries` silent truncation at 300 000 points detected
    and surfaced as `truncated: true` with a `truncation_hint`.
  - Multithread fan-out disabled at the wrapper call site; concurrency
    owned by a single bounded `ThreadPoolExecutor` (default 8 workers,
    `CWMS_TOOLS_WORKERS` overrides).
- **Capability fingerprint** (SHA-256) over: cwms-tools + cwms-python
  versions, tool inventory + schemas, resource catalog, error codes,
  bundled cwms-overview.md SHA, session config, active workarounds.
  Exposed at `cwms://capabilities`, `cwms-tools fingerprint`, and
  in `source.fingerprint` on every tool response.
- **Two-tier cache** (in-memory LRU + `diskcache`) rooted at
  `platformdirs.user_cache_dir("cwms-tools")`, overridable by
  `CWMS_TOOLS_CACHE_DIR`. Namespace TTLs:
  - `offices` / `parameters`: 7 d
  - `location_catalog` / `ts_catalog`: 6 h
  - `levels`: 24 h, keyed by `(level_id, office, effective_date)`
  - `timeseries`: not cached (live data)
- **Upstream-server etiquette**: descriptive `User-Agent`
  (`cwms-tools/<v> (+<repo>) cwms-python/<v>` plus
  `CWMS_TOOLS_USER_AGENT_EXTRA`), right-sized `pool_connections =
  max(2 * MAX_WORKERS, 16)`, optional `From:` header via
  `CWMS_TOOLS_OPERATOR_EMAIL`, `Retry-After` honored by
  `cwms-python`'s retry stack. No background scans or pre-warming.
- **Bundled overview**: `cwms-overview.md` ships under
  `cwms_tools/data/`, parsed at runtime into stable section slugs
  with 8 KB chunked bodies and stable chunk IDs.
- **Test suite**: 240 tests (unit + mocked integration via
  `responses` against the `requests`-backed cwms-python) and a
  fingerprint snapshot suite that pins the v0.1.0 tool/resource/
  error-code surface.

### Changed

- `PlaceSummary` and `ListParametersResponse` now declare `data_at` as a
  schema field with a description, so agents reading the response schema
  see the repair hint. Previously the field reached clients only through
  `extra="allow"` (addresses Codex review F3).
- `cwms_search_places` `office` is now optional and accepts `str | list[str]`
  (addresses Codex review F1). When omitted, the search fans out across
  offices already cached this session; explicit lists widen the scope.
  New (uncached) offices are capped per call by a small fanout budget;
  the response carries `offices_searched` and `offices_skipped_for_budget`
  with an embedded repair hint so the agent can widen deterministically.
  CLI exposes this as a repeatable `--office`/`-o` flag.
- `cwms_search_places` adds an optional `parameter` filter that drops
  non-publishing rows from `results` and surfaces co-located siblings
  that DO publish the parameter — even when those siblings did not
  literally match the natural-language query (addresses Codex review
  F2; this is the Fremont Bridge probe fix). The response carries
  `nearby_non_matching_count` so the agent sees how much was filtered
  without paying for the filtered rows themselves.
- `PlaceSummary` now declares a `parameters: list[str]` field — the
  distinct CWMS parameter codes published at each location — sourced
  from the enriched catalog. Empty for barren/ghost rows.
- `cwms_search_places` `data_at` lookup now falls back to the full
  office catalog when an in-result sibling does not match the natural
  query, so a parent like `FBLW` can name its `FBLW_D1-*` depth-tagged
  temperature sensors even when those names never matched.
- `unit` is now a closed set (`'EN'` or `'SI'`) on both surfaces: MCP
  tools use `Literal["EN", "SI"]` so FastMCP/pydantic rejects unknown
  values before the tool body runs; CLI uses a `Unit(str, Enum)` so
  Typer surfaces the same choice validation. Parameter descriptions
  for the free-form `parameter` field gained richer examples and a
  pointer at `cwms_list_parameters` for discovery (addresses Codex
  review F5).
- MCP error envelope normalization: the two manual validation branches
  (`cwms_browse_region` partial-bbox and `cwms_get_history` datetime
  parse) now flow through the full `CwmsToolsError.of(...)` envelope via
  a new `_envelope_ref` helper, so agents see `request_id`,
  `offending_value`, `hint`, and `source` on these errors just like
  every other failure (addresses Codex review F4). Datetime parsing is
  split into separate `begin_iso` / `end_iso` blocks; the response
  `field` now names the offending field precisely instead of the
  lumped `"begin_iso/end_iso"`.

### Known limitations (v0.1.0)

- Forecast retrieval (`cwms_get_forecast`) deferred to v0.2 — the
  forecast publisher conventions are an open empirical question.
- `--filter` / `--field` / `--sort` flags on list outputs and
  `--allow-partial` on multi-id `value get` deferred to v0.2.
- `CWMS_TOOLS_MAX_RPS` declared in the schema but not enforced in
  v0.1.0; the bounded executor caps concurrency below any plausible
  per-host RPS limit.
- No global reverse-index build (parameter → publishers across all
  ~68 offices) in v0.1.0; `cwms_publishers_for_parameter` answers
  from cached + bounded-fetch offices only.

[Unreleased]: https://github.com/briandconnelly/cwms-tools/compare/v0.13.0...HEAD
[0.13.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.10.0...v0.12.0
[0.11.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.10.0...4e991c9
[0.10.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/briandconnelly/cwms-tools/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/briandconnelly/cwms-tools/releases/tag/v0.1.0
