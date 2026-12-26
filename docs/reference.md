# cwms-tools reference

Details of the CLI and MCP contract that the [README](../README.md) leaves
out. The authoritative, machine-readable version is `cwms-tools schema`; the
capability fingerprint (`cwms-tools fingerprint`) changes whenever it does.

## CLI

### Machine mode

When stdout is not a TTY, machine mode is enabled automatically: compact JSON
on stdout, diagnostics on stderr, no color, no prompts, and no progress UI.
Force it with `--machine` or `--json`.

### Global flags

- `--machine` / `--json`: compact structured output for agents and scripts.
- `--no-cache`: bypass the on-disk catalog cache for one invocation.
- `--isolated`: bypass cache and ignore `CWMS_TOOLS_*` environment variables.
- `--version`: print the installed `cwms-tools` version.

### Introspection

```bash
cwms-tools whoami        # resolved session and upstream API root
cwms-tools schema        # command tree, output classes, exit codes, env inputs, MCP tools/resources
cwms-tools fingerprint   # SHA-256 over the agent-visible capability surface
cwms-tools env           # CWMS_TOOLS_* variables as set (raw values, secrets redacted)
cwms-tools config show --resolved   # effective settings, defaults applied
```

### Exit codes

| Exit | Meaning |
| ---: | --- |
| `0` | success |
| `2` | usage, invalid field, or invalid cursor (`invalid_cursor`) |
| `3` | not found or publisher unavailable |
| `4` | session unconfigured |
| `6` | rate limited |
| `9` | upstream error |
| `11` | wrapper bug |
| `12` | ghost location or ghost office |

### Pagination

`place search` and `region browse` return a `next_cursor` when more results
remain. Pass it back as `--cursor`:

```bash
RESULT=$(cwms-tools --machine place search "Reservoir" --office NWDM)
CURSOR=$(echo "$RESULT" | python -c "import sys,json; print(json.load(sys.stdin).get('next_cursor',''))")
# If CURSOR is non-empty, there are more pages:
cwms-tools --machine place search "Reservoir" --office NWDM --cursor "$CURSOR"
```

`--limit` sets the page size: 1 to 200, default 50. An integer outside that range,
including `0`, is an `invalid_field` error; there is no unlimited option.

The limit counts rows, not bytes. By default a row has only `co_located_count`. With
`--detail full` it also lists the ids, which can be long: browsing all of
NWDM, where hundreds of locations share one point, a 200-row page can reach about 3 MB. Use
a smaller page there. A smaller limit shrinks the response but not the work behind it: each
page ranks the full match list again, from cached catalogs when they are still fresh.

`value history` returns at most 5,000 raw points per response, so even a year of hourly data needs
more than one call. When a response is cut short it sets `next_begin`. Pass it as `--begin` on the next call to continue the window without
overlap or gap:

```bash
cwms-tools --machine value history NWDM/FTPK/Elev \
  --begin 2025-01-01T00:00:00Z --end 2025-12-31T23:59:59Z
# If response.next_begin is set, continue from there:
cwms-tools --machine value history NWDM/FTPK/Elev \
  --begin <next_begin> --end 2025-12-31T23:59:59Z --ts-id <response.ts_id>
```

Passing the returned `ts_id` keeps every page on the same series, even if the catalog
changes in between.

`next_begin` is the first instant that did not fit. Points that share a timestamp always
arrive together, so a page can hold slightly fewer than 5,000 points. If the points at one
timestamp do not fit on a page, or the last page cannot be split before the window end, the
call fails with `usage_error`; use a rollup. Following `next_begin` recovers every value;
CDA may trim null points at the edges of each window.

Each response's `summary` and `value_count` cover the whole window it asked for, not just
the points returned. When you follow `next_begin`, use the first response's summary.
`delta` is the change from `first_timestamp` to `last_timestamp`, the first and last usable
points. If data starts late or stops early, that is less than the window.

### Choosing a series

A place can publish several series for one parameter. `value get`, `value history` and the
matching MCP tools pick one by publisher rank, and `ts_id_alternatives_count` says how many
others there were. To read a particular one, take its id from `ts_ids` in `place describe`
and pass it as `--ts-id` (MCP: `ts_id`). It must match the place and parameter and be
published there; otherwise the call fails, and no other series is read instead. `value get`
takes `--ts-id` with one id only.

### Limits on history windows

A `value history` or `cwms_get_history` call checks the points it received against the
count CDA reports, and fails rather than return a partial summary. (A server that reports
neither a count nor a next page is assumed to have sent everything. The public CDA reports
a count.) A window that is too large fails with `usage_error` (exit code 2):

| Limit | Applies to | What to do |
| --- | --- | --- |
| 400,000 points in the window (over 11 years of 15-minute data) | every rollup | Split the window. A rollup reads the same points, so it does not help. |
| 5,000 non-empty buckets (208 days hourly, 13.7 years daily) | `hourly`, `daily` | Go from `hourly` to `daily`, or split the window. |

### Malformed values

If CDA sends a value that is not a finite number, `value history` returns that point as
null with `malformed: true`, leaves it out of `summary` and `buckets`, and counts it in
`malformed_count`. If the *latest* value is malformed, `value get` fails with
`upstream_error` instead of returning an older reading, and `value profile` reports the
error on that sensor.

### Threshold status

`value get --with-status` sets `status_class` from the names of the levels the value has
reached. It looks only for high water: `nominal` means that at least one watch, action or
flood level was compared and none was reached. It says nothing about low pools or drought.

`unknown` with `level_lookup_status: computed` means every level was read but they do not
settle the class. `status_unknown.reason` is then:

- `unrecognized_level_crossed`: the value is at or above the levels named in
  `status_unknown.levels`, and their names do not say what that means;
- `no_flood_side_level`: no watch, action or flood level was found to compare with.

In both cases `thresholds_active` lists every level, so you can judge for yourself.

### Threshold units

`value get --with-status` compares a value with a threshold only when both report the same
unit. It never converts. A threshold in another or a missing unit is listed in
`thresholds_unresolved` with reason `unit_mismatch`, and with its value and unit if it was
read. `status_class` is then `unknown`. `level_lookup_status` is:

- `partial` if some other threshold could be compared;
- `lookup_failed` if none could, and at least one threshold read failed upstream;
- `unresolved` if none could, no read failed, and at least one has reason `unit_mismatch`;
- `no_levels` if none could for other reasons, such as levels that carry no number.

### When the lookup does not finish

The lookup has 8 seconds. After that the value is returned without a class:

- `timed_out`: CDA had not answered. A server keeps the lookup running, so a retry can join it.
- `busy`: other lookups held all 4 places for the whole time, so this one never started.

## MCP

### Reading several places at once

`cwms_get_values` reads the latest value for 1 to 25 `items`, each an `office`, `name`,
`parameter` and optional `ts_id`. `window_hours`, `unit` and `with_status` apply to all of
them. A malformed request is refused before anything is read, and the error names the item,
such as `items[2].ts_id`.

There is one result per item, in request order. A failed item has `ok: false` and its own
`error`. Its `repair`, when there is one, covers that item alone: usually `cwms_get_value`
with corrected arguments, or a tool that finds the right id. `partial` is true when any
item failed. In `counts`, `requested` is `ok` plus `failed`, `empty` counts the `ok` items
with no value in the window, and `status_unknown` the `ok` items whose `status_class` is
`unknown`.

With `with_status`, each `ok` item sorts the levels into three lists. They use full level ids,
because two levels at one place can share a name:

| Field | Levels |
| --- | --- |
| `thresholds_crossed` | The value is at or above these. Has the level's id, its value and the difference. |
| `thresholds_not_crossed` | The value is below these. Level ids only. |
| `thresholds_unresolved` | Apply here, but could not be compared. Level ids only. |

A level in none of the lists is not established: the place may not define it, or
`level_lookup_status` says why the lookup did not finish. Do not count it as not crossed.

All items share one call deadline (60 seconds by default). Items read by then are returned,
and the rest fail with a temporary `upstream_error`. A call reads at most half of
`CWMS_TOOLS_WORKERS` items at a time, rounded up. With 2 or more workers, that leaves some
for other calls.

With `with_status`, 25 Oklahoma reservoirs took 45 seconds with nothing cached (2026-12-25), and
3 of their lookups timed out. Send fewer items if your client gives up sooner.

The CLI equivalent is `value get` with several ids. It returns the full threshold list, takes
any number of ids, and gives each its own deadline. The fields that both return have the same
values.

### Transports and protocol versions

```bash
cwms-tools mcp serve --transport stdio
cwms-tools mcp serve --transport streamable-http --host 127.0.0.1 --port 8765
```

Behind a reverse proxy or tunnel, pass the public hostname with
`--allowed-host` (repeatable).

The server speaks both MCP protocol eras over either transport, negotiated per
connection: the sessionless `2026-07-28` revision and the `2025-11-25`
initialize handshake. Its catalog is static, so on `2026-07-28` connections it
advertises no `listChanged` or `resources.subscribe` and does not serve
`subscriptions/listen`. Handshake-era capabilities are FastMCP's defaults.

### Resources

- `cwms://capabilities`: server version, fingerprint and what it covers, tools, resources,
  protocol revisions, the per-call deadline, and cache and cursor behavior.
- `cwms://offices`: valid office codes, with NW rollup guidance.
- `cwms://overview`: index of bundled CWMS overview sections.
- `cwms://overview/{section_id}{?detail}`: summary, or with `detail=full` the section body.
  A large section returns its first chunk; follow `next_chunk_id` through the chunk resource.
- `cwms://overview/{section_id}/chunk/{chunk_id}`: one large-section chunk,
  with the section title and summary, and `next_chunk_id` until the last chunk.

Clients without resource support can call `cwms_list_offices` and
`cwms_get_overview_section`. The latter takes `section_id='capabilities'` for
`cwms://capabilities`: the main keys by default, everything with `detail='full'`.

### Slow calls and progress

A search over many uncached offices, a long history or a deep profile can take 10 seconds or
more. Each call has one overall time budget, `CWMS_TOOLS_DEADLINE` (60 seconds by default).

If the client sends a progress token, `cwms_search_places` and
`cwms_publishers_for_parameter` report offices, `cwms_get_profile` sensors and
`cwms_get_values` items, in at most 10 notifications per call.
`cwms_get_history` has no milestones to report. Nothing is sent without a
token, or after the result. The CLI reports no progress.

### What clients show the model

Every tool publishes an output schema, and output schemas are about three quarters of
`tools/list`. Whether they use up model context depends on the client. On 2026-12-26 we
pointed each CLI at a local server that recorded its model requests, with this as the only
configured MCP server:

| Client | Output schema shown to the model | What the requests held |
| --- | --- | --- |
| Claude Code 2.1.358, tool search off | No | Name, description and input schema of all 11 tools. |
| Claude Code 2.1.358, tool search on | No | At first, tool names only. The definition loaded later has no output schema (seen in a session on 2026-12-25, not in this capture). |
| Codex CLI 0.180.0, code mode (`gpt-6.3-astra`, `gpt-5.6-sol`) | Yes, when the model looks a tool up | At first, one line about the server. A lookup in `ALL_TOOLS` returns the description, the server instructions, and a TypeScript declaration whose return type is the output schema, with descriptions as comments. |
| Codex CLI 0.180.0, direct tool calls (a model name Codex does not know) | No | Name, description and input schema of all 11 tools. |

Code mode is the usual case for Codex: every model in the catalog we checked was set to
`code_mode_only`. We scripted the lookup, so it shows what a model can read, not how many
tools a model usually looks up.

A Codex lookup returned 4,000 to 8,400 characters per tool. Of that, 1,500 to 4,400 were
the return type and about 2,000 the server instructions, which come with every tool. (The
instructions have since been cut to about 1,350 characters, see #316; the capture was not
repeated.) All 11 together were about 65,000 characters, more than Codex's default output limit of 10,000
tokens, so the middle was cut. Text repeated across tools costs once for each tool looked
up, and each definition has to make sense alone.

Claude Desktop and other clients were not checked. All of them receive the schemas over the
wire, so `tests/test_tools_list_budget.py` limits their size.

## Environment variables

All optional; `cwms-tools` works anonymously by default.

| Variable | Purpose |
| --- | --- |
| `CWMS_TOOLS_API_ROOT` | Override the CWMS Data API root. |
| `CWMS_TOOLS_CACHE_DIR` | Override the disk cache location. |
| `CWMS_TOOLS_WORKERS` | Set bounded worker concurrency. |
| `CWMS_TOOLS_CONNECT_TIMEOUT` | Per-attempt connect timeout in seconds (default 5). |
| `CWMS_TOOLS_READ_TIMEOUT` | Per-attempt socket read timeout in seconds (default 30). |
| `CWMS_TOOLS_DEADLINE` | Overall time budget per tool call in seconds, retries included (default 60). |
| `CWMS_TOOLS_REPO_URL` | Override the repository URL advertised in the user agent. |
| `CWMS_TOOLS_USER_AGENT_EXTRA` | Append extra text to the user agent. |
| `CWMS_TOOLS_OPERATOR_EMAIL` | Send a contact email via the `From` header. |
| `CWMS_TOOLS_MAX_RPS` | Declared for rate-limit policy; not yet enforced. |
| `CWMS_API_KEY` | Reserved secret input for authenticated CDA deployments. |
| `CWMS_TOKEN` | Reserved secret input for authenticated CDA deployments. |
