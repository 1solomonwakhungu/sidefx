"""Schema and consistency tests for plugin and MCP registry manifests."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from sidefx import __version__
from sidefx.mcp_proxy import build_mcp_proxy_parser, parse_mcp_proxy_args

REPO_ROOT = Path(__file__).resolve().parent.parent

AGENT_PLUGIN_NAME_RE = re.compile(r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
MCP_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _read_json(rel_path: str) -> dict:
    return json.loads((REPO_ROOT / rel_path).read_text(encoding="utf-8"))


def test_portable_and_claude_plugin_manifests_stay_in_sync() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    portable = _read_json("plugin.json")
    claude = _read_json(".claude-plugin/plugin.json")

    assert portable["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert claude["$schema"] == "https://json.schemastore.org/claude-code-plugin-manifest.json"
    assert AGENT_PLUGIN_NAME_RE.match(portable["name"])
    assert portable["version"] == __version__ == pyproject["project"]["version"]

    allowed_portable_keys = {
        "$schema",
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }
    assert set(portable.keys()).issubset(allowed_portable_keys)

    for key in (
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
    ):
        assert portable[key] == claude[key], f"mismatch for {key}"

    interface = portable["extensions"]["com.openai"]["interface"]
    assert interface["displayName"] == "sidefx"
    assert interface["developerName"] == "Solomon Wakhungu"
    assert interface["category"] == "Developer Tools"
    assert interface["websiteURL"] == portable["homepage"]
    assert HEX_COLOR_RE.match(interface["brandColor"])
    assert 1 <= len(interface["defaultPrompt"]) <= 3

    for rel_icon in (interface["composerIcon"], interface["logo"]):
        assert rel_icon.startswith("./")
        icon_path = (REPO_ROOT / rel_icon).resolve()
        assert icon_path.is_relative_to(REPO_ROOT)
        assert icon_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_codex_and_claude_marketplaces_resolve_same_plugin_and_skill() -> None:
    codex_market = _read_json(".agents/plugins/marketplace.json")
    claude_market = _read_json(".claude-plugin/marketplace.json")
    name = _read_json("plugin.json")["name"]
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    assert claude_market["$schema"] == "https://json.schemastore.org/claude-code-marketplace.json"
    assert codex_market["interface"]["displayName"] == "sidefx"
    assert "codex plugin marketplace add 1solomonwakhungu/sidefx" in readme
    assert "codex plugin add sidefx@sidefx" in readme
    assert "/plugin marketplace add 1solomonwakhungu/sidefx" in readme
    assert "/plugin install sidefx@sidefx" in readme

    for market in (codex_market, claude_market):
        assert market["name"] == "sidefx"
        assert f"{name}@{market['name']}" in readme
        entries = [plugin for plugin in market["plugins"] if plugin["name"] == name]
        assert len(entries) == 1
        entry = entries[0]
        source = entry["source"]
        if market is codex_market:
            assert "version" not in entry
            assert source["source"] == "local"
            assert entry["policy"]["installation"] == "AVAILABLE"
            assert entry["policy"]["authentication"] == "ON_INSTALL"
            source_path = source["path"]
        else:
            assert entry["version"] == __version__
            source_path = source
        assert source_path == "./"
        skill_path = REPO_ROOT / source_path / "skills" / "sidefx" / "SKILL.md"
        skill_text = skill_path.read_text(encoding="utf-8")
        assert "name: sidefx" in skill_text.splitlines()


def test_mcp_registry_manifests_are_valid_and_consistent() -> None:
    server = _read_json("server.json")
    glama = _read_json("glama.json")
    smithery = (REPO_ROOT / "smithery.yaml").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    assert (
        server["$schema"]
        == "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"
    )
    assert MCP_SERVER_NAME_RE.match(server["name"])
    assert server["name"] == "io.github.1solomonwakhungu/sidefx"
    assert 1 <= len(server["title"]) <= 100
    assert 1 <= len(server["description"]) <= 100
    assert server["version"] == __version__
    assert server["websiteUrl"] == "https://sidefx.harlo.dev"
    assert server["repository"]["source"] == "github"
    assert server["repository"]["url"] == "https://github.com/1solomonwakhungu/sidefx"

    assert len(server["packages"]) == 1
    pkg = server["packages"][0]
    assert pkg["registryType"] == "pypi"
    assert pkg["registryBaseUrl"] == "https://pypi.org"
    assert pkg["identifier"] == "sidefx"
    assert pkg["version"] == __version__
    assert pkg["runtimeHint"] == "uvx"
    assert pkg["transport"] == {"type": "stdio"}
    arg_values = [arg.get("value") for arg in pkg["packageArguments"]]
    assert arg_values[:3] == ["mcp-proxy", "--deterministic-ids", "--"]

    env_names = [env["name"] for env in pkg["environmentVariables"]]
    assert "SIDEFX_DB" in env_names

    assert f"<!-- mcp-name: {server['name']} -->" in readme

    assert glama["$schema"] == "https://glama.ai/mcp/schemas/server.json"
    assert "1solomonwakhungu" in glama["maintainers"]

    assert "type: stdio" in smithery
    assert "upstreamCommand" in smithery
    assert "journalPath" in smithery
    assert "mcp-proxy" in smithery
    assert '"uvx"' in smithery


def test_mcp_manifest_arguments_match_real_mcp_proxy_parser() -> None:
    server = _read_json("server.json")
    fixed_values = [
        arg["value"] for arg in server["packages"][0]["packageArguments"] if "value" in arg
    ]
    assert fixed_values[0] == "mcp-proxy"
    parsed, upstream = parse_mcp_proxy_args([*fixed_values[1:], "cat"])
    assert parsed.deterministic_ids is True
    assert upstream == ["cat"]

    smithery = (REPO_ROOT / "smithery.yaml").read_text(encoding="utf-8")
    parser = build_mcp_proxy_parser()
    known_flags: set[str] = set()
    for action in parser._actions:
        known_flags.update(action.option_strings)

    smithery_flags = set(re.findall(r"--[a-z][a-z0-9-]+", smithery))
    assert smithery_flags, "expected CLI flags in smithery.yaml"
    assert smithery_flags.issubset(known_flags), f"unknown flags: {smithery_flags - known_flags}"

    parsed_smithery, upstream_smithery = parse_mcp_proxy_args(
        [
            "--db=/tmp/sidefx.db",
            "--target=-leading-dash",
            "--deterministic-ids",
            "--timeout=30",
            "--",
            "npx",
            "-y",
            "@modelcontextprotocol/server-filesystem",
            ".",
        ]
    )
    assert parsed_smithery.db_path == "/tmp/sidefx.db"
    assert parsed_smithery.target == "-leading-dash"
    assert parsed_smithery.deterministic_ids is True
    assert parsed_smithery.timeout == 30.0
    assert upstream_smithery == ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]


def test_distribution_manifests_and_plugin_docs_have_no_em_or_en_dashes() -> None:
    manifest_paths = [
        "plugin.json",
        ".agents/plugins/marketplace.json",
        ".claude-plugin/plugin.json",
        ".claude-plugin/marketplace.json",
        "server.json",
        "glama.json",
        "smithery.yaml",
    ]
    for rel_path in manifest_paths:
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "\u2014" not in text, f"em dash found in {rel_path}"
        assert "\u2013" not in text, f"en dash found in {rel_path}"

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index("### Codex CLI and Claude Code Plugins")
    end = readme.index("---", start)
    plugin_section = readme[start:end]
    assert "\u2014" not in plugin_section
    assert "\u2013" not in plugin_section
