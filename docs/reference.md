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

`value history` returns at most 5,000 raw points per response (the CDA
upstream separately truncates at 300 000), so even a year of hourly data needs
more than one call. When a response is cut short it sets `next_begin`. Pass it as `--begin` on the next call to continue the window without
overlap or gap:

```bash
cwms-tools --machine value history NWDM/FTPK/Elev \
  --begin 2025-01-01T00:00:00Z --end 2025-12-31T23:59:59Z
# If response.next_begin is set, continue from there:
cwms-tools --machine value history NWDM/FTPK/Elev \
  --begin <next_begin> --end 2025-12-31T23:59:59Z
```

## MCP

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

- `cwms://capabilities`: server version, fingerprint, tools, and resources.
- `cwms://offices`: valid office codes, with NW rollup guidance.
- `cwms://overview`: index of bundled CWMS overview sections.
- `cwms://overview/{section_id}{?detail}`: summary or full section body.
- `cwms://overview/{section_id}/chunk/{chunk_id}`: one large-section chunk.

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
