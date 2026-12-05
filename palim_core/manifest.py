#!/usr/bin/env python3
"""Loader and contract v1.0 validator for palim-module.json manifests."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "palim-module.json"
REQUIRED_KEYS = (
    "id",
    "name",
    "version",
    "contractVersion",
    "minHubVersion",
    "engine",
    "toolPrefix",
    "entrypoint",
    "commands",
    "devmcp",
    "supportedRuntimes",
)
VALID_COMMANDS = frozenset(
    {
        "version",
        "detect",
        "doctor",
        "prereqs",
        "sandbox",
        "saves",
        "init",
        "index",
        "build",
        "test",
        "launch",
        "stop",
        "logs",
        "mcp",
        "export",
        "sync",
    }
)
_ID_RE = re.compile(r"^palim-[a-z0-9-]+$")
_ENGINE_RE = re.compile(r"^[a-z0-9-]+$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$")
_CONTRACT_RE = re.compile(r"^\d+\.\d+$")
_PREFIX_RE = re.compile(r"^[a-z0-9]+_$")


def validate_module_manifest(data: Any) -> list[str]:
    """Validates a parsed palim-module.json dict; returns list of error messages."""
    if not isinstance(data, dict):
        return ["Manifest root must be a JSON object."]

    errors: list[str] = []
    for key in REQUIRED_KEYS:
        if key not in data:
            errors.append(f"Missing required manifest field: {key}")
    if errors:
        return errors

    mod_id = data.get("id")
    if not isinstance(mod_id, str) or not _ID_RE.match(mod_id):
        errors.append("Manifest 'id' must match '^palim-[a-z0-9-]+$'.")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("Manifest 'name' must be a non-empty string.")

    engine = data.get("engine")
    if not isinstance(engine, str) or not _ENGINE_RE.match(engine):
        errors.append("Manifest 'engine' must match '^[a-z0-9-]+$'.")

    for ver_key in ("version", "minHubVersion"):
        val = data.get(ver_key)
        if not isinstance(val, str) or not _SEMVER_RE.match(val):
            errors.append(f"Manifest '{ver_key}' must be semver (e.g. 0.1.0).")

    c_ver = data.get("contractVersion")
    if not isinstance(c_ver, str) or not _CONTRACT_RE.match(c_ver):
        errors.append("Manifest 'contractVersion' must match 'MAJOR.MINOR'.")

    prefix = data.get("toolPrefix")
    if not isinstance(prefix, str) or not _PREFIX_RE.match(prefix):
        errors.append("Manifest 'toolPrefix' must end with '_' (e.g. 'engine_').")

    ep = data.get("entrypoint")
    if (
        not isinstance(ep, dict)
        or ep.get("runtime") not in ("python", "binary")
        or not isinstance(ep.get("script"), str)
        or not ep["script"].strip()
    ):
        errors.append("Manifest 'entrypoint' must define runtime ('python'|'binary') and non-empty script.")

    cmds = data.get("commands")
    if not isinstance(cmds, list) or not cmds or not all(isinstance(c, str) and c in VALID_COMMANDS for c in cmds):
        errors.append("Manifest 'commands' must be a non-empty list of standard contract commands.")

    devmcp = data.get("devmcp")
    if not isinstance(devmcp, dict):
        errors.append("Manifest 'devmcp' must be an object.")
    else:
        port = devmcp.get("defaultPort")
        if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
            errors.append("Manifest 'devmcp.defaultPort' must be an integer in 1024..65535.")
        prange = devmcp.get("portRange")
        if (
            not isinstance(prange, list)
            or len(prange) != 2
            or any(isinstance(p, bool) or not isinstance(p, int) or not (1024 <= p <= 65535) for p in prange)
            or prange[0] > prange[1]
        ):
            errors.append("Manifest 'devmcp.portRange' must be a [min, max] integer pair in 1024..65535.")
        tools = devmcp.get("canonicalTools")
        tools_manifest = devmcp.get("toolsManifest")
        if (
            not isinstance(tools, list)
            or not tools
            or not all(isinstance(t, str) and t.strip() for t in tools)
            or not isinstance(tools_manifest, str)
            or not tools_manifest.strip()
        ):
            errors.append("Manifest 'devmcp' must specify non-empty canonicalTools and toolsManifest.")

    runtimes = data.get("supportedRuntimes")
    if not isinstance(runtimes, list) or not runtimes or not all(isinstance(r, str) and r.strip() for r in runtimes):
        errors.append("Manifest 'supportedRuntimes' must be a non-empty string list.")

    return errors


def load_module_manifest(manifest_path: Path) -> dict[str, Any]:
    """Loads and validates palim-module.json."""
    resolved = manifest_path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Манифест модуля не найден: {resolved}")
    data = json.loads(resolved.read_text(encoding="utf-8-sig"))
    errors = validate_module_manifest(data)
    if errors:
        raise ValueError("Некорректный манифест модуля: " + "; ".join(errors))
    return data
