"""The committed ``plugin.json`` and ``mcp.json`` (Agent Plugins 1.1.0) must
stay in lockstep with their generator, with ``pyproject.toml``, and with the
official Agent Plugins 1.1.0 JSON Schemas.

Mirrors the three places ``gen_plugin.py --check`` is wired (prek, CI, here):
this is the pytest layer of that drift guard.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_JSON = REPO_ROOT / "plugin.json"
MCP_JSON = REPO_ROOT / "mcp.json"
SCHEMA_DIR = REPO_ROOT / "tests" / "fixtures" / "agent_plugins_1_1_0"


def _load_gen_plugin():
    """Import ``scripts/gen_plugin.py`` (not an installed package)."""
    spec = importlib.util.spec_from_file_location(
        "gen_plugin", REPO_ROOT / "scripts" / "gen_plugin.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("gen_plugin", module)
    spec.loader.exec_module(module)
    return module


gen_plugin = _load_gen_plugin()


def test_plugin_json_in_sync() -> None:
    """The committed plugin.json equals the generator's output."""
    assert PLUGIN_JSON.exists(), "plugin.json missing; run: uv run python scripts/gen_plugin.py"
    expected = gen_plugin.render(gen_plugin.build_plugin_manifest())
    assert PLUGIN_JSON.read_text(encoding="utf-8") == expected, (
        "plugin.json is stale; regenerate with: uv run python scripts/gen_plugin.py"
    )


def test_mcp_json_in_sync() -> None:
    """The committed mcp.json equals the generator's output."""
    assert MCP_JSON.exists(), "mcp.json missing; run: uv run python scripts/gen_plugin.py"
    expected = gen_plugin.render(gen_plugin.build_mcp_config())
    assert MCP_JSON.read_text(encoding="utf-8") == expected, (
        "mcp.json is stale; regenerate with: uv run python scripts/gen_plugin.py"
    )


def test_plugin_json_validates_against_1_1_0_schema() -> None:
    """plugin.json conforms to the official Agent Plugins 1.1.0 schema."""
    schema = json.loads((SCHEMA_DIR / "plugin.schema.json").read_text(encoding="utf-8"))
    instance = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(instance)


def test_mcp_json_validates_against_1_1_0_schema() -> None:
    """mcp.json conforms to the official Agent Plugins 1.1.0 schema."""
    schema = json.loads((SCHEMA_DIR / "mcp.schema.json").read_text(encoding="utf-8"))
    instance = json.loads(MCP_JSON.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(instance)


def test_plugin_version_matches_package() -> None:
    """The plugin manifest version tracks the installed package version."""
    from cwms_tools import __version__

    plugin = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
    assert plugin["version"] == __version__


def test_mcp_json_launch_matches_manifest() -> None:
    """mcp.json launches the same stdio server command as manifest.json."""
    mcp_cfg = json.loads(MCP_JSON.read_text(encoding="utf-8"))
    manifest = json.loads((REPO_ROOT / "manifest.json").read_text(encoding="utf-8"))

    server = mcp_cfg["mcpServers"]["cwms-tools"]
    assert server["type"] == "stdio"
    assert server["command"] == manifest["server"]["mcp_config"]["command"]

    expected_args = [
        "${PLUGIN_ROOT}" if arg == "${__dirname}" else arg
        for arg in manifest["server"]["mcp_config"]["args"]
    ]
    assert server["args"] == expected_args
    assert server["env"] == {"UV_PROJECT_ENVIRONMENT": "${PLUGIN_DATA}/venv"}
