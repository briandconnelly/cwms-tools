# Review instructions

Agents act on these responses, often without a human checking them. Look hardest for
plausible answers that are wrong, incomplete or stale and do not say so.

## Severity

**Important** should block the merge even when CI passes. Use it when the change adds or
worsens a defect and a reachable case:

- returns a wrong value, unit, time, threshold class, count or "none found";
- loses data without saying so, including by caching a transient or malformed read as good;
- marks a transient failure permanent or a permanent one retryable, or gives a next step that
  fails, loops, loses requested work or stops too early;
- crashes or breaks a supported call, or regresses the published schema, the error envelope or
  the CLI ↔ MCP match;
- hangs, deadlocks, exceeds the upstream worker limit or breaks a caller's wait bound;
- exposes a secret or a raw upstream error body, or sends the operator email anywhere but the
  local inspection commands and the CDA contact header;
- changes behavior for callers with no CHANGELOG entry, or breaks them on purpose without
  saying who is affected and what to do;
- weakens a required check, least-privilege workflow permissions or the release path.

A misleading description is Important if an agent following it would take a wrong action. A
rare trigger does not lower the severity.

**Nit** is anything else in this change worth fixing. Each one asks for a specific edit. Report
at most five, most useful first.

**Pre-existing** is a bug on the changed code path that would be Important, but also happens on
the base branch and is not made worse. It does not block the merge. Leave out smaller old
problems.

## Evidence

- Give each finding a `file:line`, a case that reaches it, and the expected and actual
  result. For a workflow, test or locking problem, name the guarantee that no longer holds.
- Read the callers and tests before saying that a case is unhandled.
- You do not have to show that CDA sends a bad response. If the code would accept one as good
  data, or report it wrongly, that is a finding. A synthetic fixture is enough to prove it.
- A claim about what CDA really sends needs a live read or a dated measurement in
  `src/cwms_tools/data/cwms-overview.md`. A claim about a dependency needs the version in
  `uv.lock` and the range in `pyproject.toml`.
- If running code in the checkout would settle a doubt, run it. A stubbed CDA response is
  usually enough. "Not verified" is only for facts the checkout cannot answer, such as what CDA
  sends today. Say what would settle them.
- Report one root cause once, and list the places it affects.

## How to check

Use the sections that match the change, and skip the rest. A passing suite shows only that the
cases it covers work, so try the cases below that it does not cover.

### Reads from CDA

This covers changes to a read, and to code that handles its data or failures. Try these
responses: an empty body or `{}`; a missing or renamed
collection key; one malformed row among good ones; `null`, a numeric string or NaN where a
number belongs; a 404, a 429 and a 500; a timeout. For a paged read, add a later page that
fails, repeats a cursor, repeats rows, or changes or omits a value that an earlier page gave.

- The result is right, or it reports the problem. `{}` from a list endpoint is a failed read,
  not an empty list.
- An anomaly that a retry may clear is temporary. A failure is permanent only when the same
  request must fail again, such as one over a fixed size limit.
- Only complete reads and settled outcomes (such as a 404, or a fallback marked `partial` for
  one) are cached. If an upgrade could still serve bad or reshaped entries, the affected keys
  change or are rejected on read.
- Completeness signals differ by endpoint. Levels follow the cursor chain and match `total`
  when CDA gives one. Catalogs refuse any `next-page` and ignore `total`, on purpose.
- Observations and thresholds pass through `finite_float` and are compared only when
  `same_unit` holds. `EN` and `SI` are unit systems, not units.
- Where order in time matters, times are compared as instants. CDA strings can differ in
  offset and precision.

### Partial results, continuations and repairs

- When one office, sensor, level or batch item fails, the others survive and the response
  identifies the failure. Nothing is concluded from a lookup that failed, and nothing already
  known is discarded because of one.
- Trace one success and one failure in the same call through every derived field: counts,
  suggestions, flags, reasons and hints. Each must hold for that mix.
- Follow a changed continuation to the end. Over a stable result, every row arrives exactly
  once. Try tied timestamps at the cap. If rows move between calls, or cannot be paged, the
  response says so.
- Replay a changed repair or hint. It works, it covers the work still to be done, and the
  chain ends where the text says. Success hints are shared, so the CLI also shows MCP tool names.
- Errors in the request itself are rejected before the first CDA call when they can be found
  locally, including a malformed last id in a batch.

### Errors

For changed validation, send: an unknown argument, including one that matches an internal name
such as `office_id`; a wrong type inside a list; two bad arguments at once; a tampered cursor;
and a malformed id in the middle of a batch.

- `details` describes the first problem correctly: the argument as the caller spelled it, and
  the reason for the input that was sent. `message` may add the others and a list index.
  A malformed id in a CLI batch is located in `details.field` (`id_specs[1]`).
- Text that failed to parse is not repeated in `message`, `details` or `repair`, and neither is
  anything decoded from a rejected cursor. Numbers may be. A repair does not carry a second bad
  argument forward.
- `retry_after_ms` is always present, and null when `temporary` is false or no delay is known.

### What the client sees

- A changed field or shaper has a parity test in every `detail` mode the CLI and MCP share. It
  starts from the raw producer payload; one already cleaned by the response model hides
  differences.
- For adapter changes, check the real carrier: MCP `isError` and structured content, JSON-RPC
  error data for resources, and CLI stdout, stderr and exit code.
- When behavior changes, search the whole repo for text that is no longer true, including
  general claims ("every", "always", "only") that a new field or case breaks. Look in tool
  docstrings and parameter text (`mcp/tools.py`, `mcp/server.py`), field descriptions
  (`core/models.py`), capabilities and error codes (`mcp/resources.py`), CLI help and
  `cli/commands/schema.py`, `README.md`, `docs/reference.md`, and `cwms-overview.md`. A stale
  comment that no client sees is a Nit.
- Changed contract text reaches the fingerprint (`mcp/contract.py`, `cli_contract_payload()`).

### Concurrency and shared state

- Async MCP handlers send blocking CDA work through `run_sync`, never `asyncio.to_thread`.
- Trace the change with `CWMS_TOOLS_WORKERS=1`. Nothing waits for a task that needs a lock or
  permit the waiter holds.
- Caller waits and upstream work are both bounded, including shared work that outlives a caller.
- Overlap a read with a write, an expiry and a failure. A slow read must not put stale data back
  after a newer write, and a failed leader must release its followers.

### Tests

- A regression test must fail when the fix is removed. If it would not, name the bug it misses.
- Threads are ordered with events or barriers that time out. Sleeps only simulate latency.

## Do not report

- Failures CI already reports: lint, format, types, coverage, manifest sync, `tools/list` size.
  Do report a change that weakens one of those checks.
- Style or content of vendored skills (`.agents/skills/`, linked from `.claude/skills`), or
  generated files (`uv.lock`, `manifest.json`). Do report a harmful effect of changing them,
  such as an unexpected dependency; for `manifest.json`, report it on the source.
- Requests for abstraction, options or defensive code with no case that needs them.
- Deliberate behavior: rounding to six significant figures (coordinates and costs are exempt),
  fields that `summary` omits, and optional nulls that are dropped.

## Summary

Open with the number of Important findings, or "No blocking issues", then "Not verified" if
needed. Do not restate or praise the change.
