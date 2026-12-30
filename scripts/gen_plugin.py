#!/usr/bin/env python
"""Generate ``plugin.json`` and ``mcp.json`` (Agent Plugins 1.1.0) from a
single source of truth.

Identity (name/version/description/author/homepage/repository/license/keywords)
comes from ``pyproject.toml`` so the plugin manifest cannot drift from the
package metadata. Only the plugin-specific surface (schema URIs, display name,
and the ``uv run`` stdio launch arguments) lives here as constants.

``tests/test_plugin.py`` asserts the committed files match this generator's
output and validate against the Agent Plugins 1.1.0 JSON Schemas, so
regenerate and commit whenever ``pyproject.toml`` metadata or launch args
change.

Usage:
    uv run python scripts/gen_plugin.py            # write plugin.json & mcp.json
    uv run python scripts/gen_plugin.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
PLUGIN_JSON = REPO_ROOT / "plugin.json"
MCP_JSON = REPO_ROOT / "mcp.json"

PLUGIN_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json"
MCP_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/mcp.schema.json"

DISPLAY_NAME = "CWMS Tools"

# Launch the guarded stdio entry point reproducibly from the plugin directory's
# uv.lock. The end user only needs `uv` on PATH.
LAUNCH_ARGS = [
    "run",
    "--directory",
    "${PLUGIN_ROOT}",
    "--frozen",
    "--no-dev",
    "cwms-tools",
    "mcp",
    "serve",
    "--transport",
    "stdio",
]

# Installed plugin directories (${PLUGIN_ROOT}) may be read-only, so direct uv
# to create its virtualenv inside the writable ${PLUGIN_DATA} directory.
LAUNCH_ENV = {
    "UV_PROJECT_ENVIRONMENT": "${PLUGIN_DATA}/venv",
}


def build_plugin_manifest() -> dict[str, Any]:
    """Build the Agent Plugins 1.1.0 ``plugin.json`` document."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    author = project["authors"][0]
    urls = project.get("urls", {})
    repo_url = urls.get("Repository") or urls.get("Homepage", "")

    return {
        "$schema": PLUGIN_SCHEMA_URL,
        "name": project["name"],
        "displayName": DISPLAY_NAME,
        "version": project["version"],
        "description": project["description"],
        "author": {"name": author["name"], "email": author["email"]},
        "homepage": urls.get("Homepage", repo_url),
        "repository": repo_url,
        "license": project.get("license", "MIT"),
        "keywords": project.get("keywords", []),
    }


def build_mcp_config() -> dict[str, Any]:
    """Build the Agent Plugins 1.1.0 ``mcp.json`` document."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    return {
        "$schema": MCP_SCHEMA_URL,
        "mcpServers": {
            project["name"]: {
                "type": "stdio",
                "command": "uv",
                "args": list(LAUNCH_ARGS),
                "env": dict(LAUNCH_ENV),
            }
        },
    }


def render(doc: dict[str, Any]) -> str:
    """Deterministic JSON rendering used for both writing and drift comparison."""
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if plugin.json or mcp.json is missing or stale (do not write).",
    )
    args = parser.parse_args()

    targets = [
        (PLUGIN_JSON, render(build_plugin_manifest())),
        (MCP_JSON, render(build_mcp_config())),
    ]

    if args.check:
        stale = [
            path.relative_to(REPO_ROOT)
            for path, rendered in targets
            if not path.exists() or path.read_text(encoding="utf-8") != rendered
        ]
        if stale:
            names = ", ".join(str(p) for p in stale)
            print(f"{names} out of date; run: uv run python scripts/gen_plugin.py")
            return 1
        print("plugin.json and mcp.json are up to date.")
        return 0

    for path, rendered in targets:
        path.write_text(rendered, encoding="utf-8")
        print(f"Wrote {path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
