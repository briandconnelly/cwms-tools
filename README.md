# cwms-tools

[![CI](https://github.com/briandconnelly/cwms-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/briandconnelly/cwms-tools/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/cwms-tools.svg)](https://pypi.org/project/cwms-tools/)
[![Python](https://img.shields.io/pypi/pyversions/cwms-tools.svg)](https://pypi.org/project/cwms-tools/)

Ask an AI agent about U.S. Army Corps of Engineers reservoirs, dams, locks and
river gages, and get answers from live data.

`cwms-tools` is a read-only [MCP](https://modelcontextprotocol.io/) server and
CLI for the USACE [CWMS Data API](https://cwms-data.usace.army.mil/cwms-data/).
It turns common questions ("How full is Fort Peck?", "Which gages in Oklahoma
report data?") into a single call each, instead of a chain of raw API lookups.
Both surfaces share one core and return the same fields.

> **Status:** pre-1.0. The CLI/MCP output contract may change between minor
> releases; see the [CHANGELOG](CHANGELOG.md).

## Example

Asked in an MCP client such as Claude Code:

> **You:** What's the current pool elevation at Fort Peck?
>
> **Agent** *(calls `cwms_search_places`, then `cwms_get_value`)*: Fort Peck
> Dam & Reservoir (NWDM/FTPK) is at 2,220.34 ft as of 14:00 UTC, from the
> Missouri River Basin Water Management hourly series.

The same lookup from the CLI:

```console
$ cwms-tools --json place search "Fort Peck" --office NWDM
{"query": "Fort Peck", "results": [{"office_id": "NWDM", "name": "FTPK",
  "public_name": "Fort Peck Dam & Reservoir", "parameter_count": 8, ...}, ...]}

$ cwms-tools --json value get NWDM/FTPK/Elev
{"results": [{"id": "NWDM/FTPK/Elev", "ok": true, "data": {
  "ts_id": "FTPK.Elev.Inst.1Hour.0.Best-MRBWM", "publisher": "Best-MRBWM",
  "value": 2220.34, "unit": "ft", "timestamp": "2026-12-14T14:00:00Z", ...}}], ...}
```

## What it does

- **Finds places:** resolves names like "Fort Peck" to CWMS locations, and
  flags catalog entries that carry no data.
- **Describes a place:** location, project metadata, published parameters and
  publishers in one call.
- **Reads data:** the latest value or a bounded history window, optionally
  classified against flood and conservation-pool thresholds.
- **Browses a region:** one office's locations, by state, bounding box or kind.
- **Explains CWMS:** serves a bundled orientation guide so agents can learn the
  data model as they go.

It does not read CWMS forecast endpoints or write data. Values come from an ordinary CWMS
timeseries chosen by parameter and publisher, or the exact one you name. The tools do not
verify whether that series is observed, computed or forecast, so check the `ts_id` and
`publisher` in the response.

## Use with an AI agent (MCP)

Choose **one** installation method below (installing both the Agent Plugin and
the marketplace plugin in the same client can register the server twice): use
the **Agent Plugin** if your client supports Agent Plugins 1.1.0 (`stdio` MCP
servers) and you want the repository's locked dependencies; use the
**`briandconnelly-plugins` marketplace** in Claude Code or Codex to run the
latest PyPI release via `uvx`.

### Agent Plugin

This repository is a portable
[Agent Plugin](https://agent-plugins.org/specification) (spec 1.1.0), defined by
`plugin.json` and `mcp.json` at the repo root. It requires a client that
supports `stdio` MCP servers and [uv](https://docs.astral.sh/uv/) on your
`PATH`, launching the server via `uv run` against the repository's `uv.lock`.

In **Antigravity** (requires Agent Plugins 1.1 support — available in the
Antigravity App, or in `agy` with `enable-agent-plugins-spec` and
`enable-agent-plugins-spec-1-1` enabled):

```bash
agy plugin install https://github.com/briandconnelly/cwms-tools
```

(Or from a local clone: `agy plugin install ./cwms-tools`.)

### Claude Code and Codex plugins

The `cwms` plugin in the
[briandconnelly-plugins](https://github.com/briandconnelly/briandconnelly-plugins)
marketplace configures the server for you. It launches the server with `uvx`,
so [uv](https://docs.astral.sh/uv/) must be installed and on your `PATH`.

In **Claude Code**:

```text
/plugin marketplace add briandconnelly/briandconnelly-plugins
/plugin install cwms@briandconnelly-plugins
```

In **Codex**:

```bash
codex plugin marketplace add briandconnelly/briandconnelly-plugins
codex plugin add cwms@briandconnelly-plugins
```

### Any MCP client

With [uv](https://docs.astral.sh/uv/) installed, add the server to your
client's MCP configuration:

```json
{
  "mcpServers": {
    "cwms-tools": {
      "command": "uvx",
      "args": ["cwms-tools", "mcp", "serve", "--transport", "stdio"]
    }
  }
}
```

For Claude Desktop, each [GitHub release](https://github.com/briandconnelly/cwms-tools/releases)
also includes a one-click `.mcpb` bundle. For shared deployments, serve over
HTTP with `cwms-tools mcp serve --transport streamable-http`.

The server exposes task-level tools:

| Tool | Purpose |
| --- | --- |
| `cwms_search_places` | Resolve a place name to ranked locations. |
| `cwms_describe_place` | Location, project, parameter and publisher details in one call. |
| `cwms_list_parameters` | Parameters published at a location, grouped by publisher. |
| `cwms_get_value` | The latest value, optionally with threshold status. |
| `cwms_get_values` | The latest value at up to 25 places in one call, e.g. to compare lakes. |
| `cwms_get_history` | Values across a bounded time window. |
| `cwms_get_profile` | A depth profile of one parameter from the sensors on one string. |
| `cwms_browse_region` | One office's locations, filtered by state, bounding box or kind. |
| `cwms_publishers_for_parameter` | Publishers reporting a parameter across offices. |
| `cwms_get_overview_section` | Sections of the bundled CWMS orientation guide, or this server's capabilities. |
| `cwms_list_offices` | USACE office codes, with guidance on which ones publish data. |

## Use from the command line

Install the CLI with `uv tool install cwms-tools` (or `pipx install cwms-tools`),
or run it without installing via `uvx cwms-tools`. Requires Python 3.11+.

Places are addressed as `OFFICE/LOCATION`, and data series as
`OFFICE/LOCATION/PARAMETER`: for example `NWDM/FTPK/Elev` is the pool
elevation (`Elev`) at Fort Peck (`FTPK`), reported by the Missouri River
regional office (`NWDM`). IDs and parameter codes are case-sensitive; use
`place search` to find them.

```bash
cwms-tools place search "Fort Peck" --office NWDM      # name → location IDs
cwms-tools place describe NWDM/FTPK                    # what's there
cwms-tools value get SWT/FOSS/Elev --with-status       # latest value + thresholds
cwms-tools value history NWDM/FTPK/Elev \
  --begin 2026-05-16T00:00:00Z --end 2026-05-17T00:00:00Z
cwms-tools region browse --office SWT --state OK       # an office's locations
```

Output is compact JSON when piped (or with `--json`), with stable exit codes.
Run `cwms-tools --help` for all commands, or see the
[reference](docs/reference.md) for exit codes, pagination and the
machine-readable schema.

## Configuration

No account or API key is needed. Every setting is an optional environment
variable; the ones most often changed are:

| Variable | Purpose |
| --- | --- |
| `CWMS_TOOLS_API_ROOT` | Use a different CWMS Data API deployment. |
| `CWMS_TOOLS_CACHE_DIR` | Move the on-disk catalog cache. |
| `CWMS_TOOLS_DEADLINE` | Time budget per call in seconds (default 60). |
| `CWMS_TOOLS_OPERATOR_EMAIL` | Contact email sent to the API operator. |

See the [reference](docs/reference.md#environment-variables) for the full list,
or run `cwms-tools config show --resolved` to see the settings in effect.

## About CWMS data

CWMS is the Corps Water Management System, the USACE platform for federal
reservoirs, flood-control dams, navigation locks, hydropower projects and
monitoring stations. Two things surprise most newcomers:

- **Many catalog entries have no data.** A dam may appear under a dozen IDs,
  and only one or two publish. Search results show which ones do, and point to
  the sibling that does.
- **Northwestern Division districts are empty.** Missouri River data is
  published under `NWDM` and Pacific Northwest data under `NWDP`, not under the
  district offices (`NWO`, `NWK`, `NWS`, `NWP`, `NWW`).

The bundled [CWMS overview](src/cwms_tools/data/cwms-overview.md) covers the
data model in depth.

## Upstream etiquette

The CWMS Data API is a shared public service. `cwms-tools` identifies itself
with a descriptive `User-Agent`, caps concurrent requests, avoids background
scans, and does not cache live values. If you operate CDA and see problematic
traffic from this client, please
[open an issue](https://github.com/briandconnelly/cwms-tools/issues).

## Development

```bash
git clone https://github.com/briandconnelly/cwms-tools.git
cd cwms-tools
uv sync
uv run prek run --all-files
uv run pytest --cov=cwms_tools
uv run ty check
```

Live API tests are skipped by default; run them with
`uv run pytest --run-integration -m integration`. See [AGENTS.md](AGENTS.md)
for project conventions. Before opening a substantial PR, please open an issue
to discuss the change.

## License

[MIT](LICENSE)
