#!/usr/bin/env python3
"""Unit tests for engine-agnostic palim_core isolation, manifest, sandbox, saves, and MCP client."""

from __future__ import annotations

import ast
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_PKG_ROOT = Path(__file__).resolve().parents[1]
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from palim_core.exporter import copy_clean_project_tree, write_zip_package
from palim_core.manifest import load_module_manifest, validate_module_manifest
from palim_core.mcp_client import DevMcpClient, DevMcpError
from palim_core.profile import PROFILE_FILENAME, find_workspace_root, load_profile, resolve_game_dir, resolve_palim_root
from palim_core.sandbox import SandboxPolicy, create_sandbox, remove_sandbox
from palim_core.saves import discover_saves_from_candidates, prepare_saves_session, restore_saves_backup

PALIM_CORE_DIR = _PKG_ROOT / "palim_core"


def _sample_manifest() -> dict:
    return {
        "id": "palim-demo",
        "name": "Palim: Demo",
        "description": "Engine-agnostic manifest fixture.",
        "version": "0.1.0",
        "contractVersion": "1.0",
        "minHubVersion": "0.1.0",
        "engine": "demo",
        "toolPrefix": "demo_",
        "entrypoint": {"runtime": "python", "script": "cli/mod.py", "module": "cli.mod"},
        "commands": ["version", "detect", "doctor"],
        "detectSignatures": {"anyFiles": ["Demo.exe"]},
        "supportedRuntimes": ["demo-runtime-v1"],
        "devmcp": {
            "defaultPort": 27015,
            "portRange": [27015, 27099],
            "protocolVersion": "2024-11-05",
            "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
            "toolsManifest": "tools_manifest.json",
            "supportsAuthToken": True,
        },
    }


class PalimCoreIsolationTests(unittest.TestCase):
    def test_zero_engine_or_module_imports_in_palim_core(self) -> None:
        forbidden_prefixes = ("core", "cli", "hub", "tools", "palim_unity", "bepinex", "unity", "godot", "harmony")
        for py_file in sorted(PALIM_CORE_DIR.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0].lower()
                        self.assertNotIn(top, forbidden_prefixes, f"Forbidden import {alias.name} in {py_file.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0].lower()
                    self.assertNotIn(top, forbidden_prefixes, f"Forbidden from-import {node.module} in {py_file.name}")

    def test_manifest_validation_rejects_invalid_and_accepts_valid_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "palim-module.json"
            sample = _sample_manifest()
            manifest_path.write_text(json.dumps(sample, indent=2), encoding="utf-8")
            loaded = load_module_manifest(manifest_path)
            self.assertEqual(loaded["id"], "palim-demo")
            self.assertEqual(loaded["toolPrefix"], "demo_")

        bad_errors = validate_module_manifest({"id": "bad", "version": "x"})
        self.assertTrue(len(bad_errors) >= 1)

        bad_bounds = _sample_manifest()
        bad_bounds["name"] = "   "
        bad_bounds["engine"] = ""
        bad_bounds["entrypoint"] = {"runtime": "python", "script": "   "}
        bad_bounds["devmcp"] = {
            **bad_bounds["devmcp"],
            "portRange": [-5, 999999],
            "canonicalTools": [],
        }
        bound_errors = validate_module_manifest(bad_bounds)
        joined = "\n".join(bound_errors)
        self.assertIn("name", joined)
        self.assertIn("engine", joined)
        self.assertIn("entrypoint", joined)
        self.assertIn("portRange", joined)
        self.assertIn("canonicalTools", joined)

    def test_sandbox_policy_excludes_module_loader_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "Game"
            game.mkdir()
            (game / "Game.exe").write_bytes(b"MZ")
            (game / "loader_shim.dll").write_bytes(b"loader")
            (game / "ModLoader" / "core").mkdir(parents=True)
            (game / "ModLoader" / "core" / "ModLoader.dll").write_bytes(b"old")

            sb = root / "Sandboxes" / "Game"
            pol = SandboxPolicy(
                excluded_dirs=frozenset({"modloader"}),
                excluded_files=frozenset({"loader_shim.dll"}),
            )
            res = create_sandbox(game, sb, policy=pol, mode="copy")
            self.assertTrue((sb / "Game.exe").is_file())
            self.assertFalse((sb / "loader_shim.dll").exists())
            self.assertFalse((sb / "ModLoader").exists())
            self.assertTrue(Path(res["marker_path"]).is_file())

            rm = remove_sandbox(sb, original_game_dir=game, policy=pol)
            self.assertTrue(rm["removed"])

    def test_saves_candidates_backup_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "Game"
            game.mkdir()
            saves = root / "UserSaves"
            saves.mkdir()
            (saves / "slot1.dat").write_text("initial", encoding="utf-8")
            draft = root / "Draft"

            disc = discover_saves_from_candidates(game, priority_candidates=[("custom", saves)])
            self.assertTrue(disc["found"])
            self.assertEqual(Path(disc["save_dir"]), saves.resolve())

            prep = prepare_saves_session(saves, draft, mode="clean")
            self.assertTrue(prep["backup_created"])
            self.assertFalse((saves / "slot1.dat").exists())

            restored = restore_saves_backup(draft)
            self.assertTrue(restored["restored"])
            self.assertEqual((saves / "slot1.dat").read_text(encoding="utf-8"), "initial")

    def test_profile_and_clean_export_and_default_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ModProj"
            ws.mkdir()
            (ws / PROFILE_FILENAME).write_text("game:\n  name: Demo\n  game_dir: ../Game\n", encoding="utf-8")
            (ws / ".palim.local.yaml").write_text("palim_root: ../PalimMod\n", encoding="utf-8")
            (root / "Game").mkdir()
            (root / "PalimMod").mkdir()

            self.assertEqual(find_workspace_root(ws), ws.resolve())
            pdata = load_profile(ws / PROFILE_FILENAME)
            resolved_game = resolve_game_dir(workspace_dir=ws, profile_data=pdata, profile_dir=ws)
            self.assertEqual(resolved_game, (root / "Game").resolve())
            self.assertEqual(resolve_palim_root(workspace_dir=ws), (root / "PalimMod").resolve())

            custom_mod = root / "CustomModule"
            custom_mod.mkdir()
            with mock.patch.dict(os.environ, {"PALIM_ROOT": ""}):
                self.assertEqual(resolve_palim_root(default_root=custom_mod), custom_mod.resolve())

            dst = root / "Promoted"
            copied = copy_clean_project_tree(ws, dst)
            self.assertEqual(copied, 1)
            self.assertFalse((dst / ".palim.local.yaml").exists())

            zip_path = root / "out.zip"
            entries = write_zip_package(
                zip_path,
                file_entries=[(dst / PROFILE_FILENAME, PROFILE_FILENAME)],
                text_entries=[("hi", "README.txt")],
            )
            self.assertEqual(entries, [PROFILE_FILENAME, "README.txt"])

    def test_mcp_client_auth_token_and_error_formatter(self) -> None:
        received_tokens: list[str | None] = []

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _serve() -> None:
            conn, _ = srv.accept()
            with conn:
                buf = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        req = json.loads(line.decode("utf-8"))
                        params = req.get("params") or {}
                        received_tokens.append(params.get("authToken"))
                        if req["method"] == "initialize":
                            resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2024-11-05"}}
                        else:
                            resp = {
                                "jsonrpc": "2.0",
                                "id": req["id"],
                                "result": {"isError": True, "content": [{"type": "text", "text": "raw err"}]},
                            }
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        try:
            client = DevMcpClient(
                port=port,
                auth_token="sec-123",
                error_formatter=lambda name, _args, msg: f"{msg} [hint:{name}]",
            )
            with client:
                with self.assertRaises(DevMcpError) as ctx:
                    client.execute_script("bad")
                self.assertIn("[hint:execute_script]", str(ctx.exception))
            self.assertEqual(received_tokens, ["sec-123", "sec-123"])
        finally:
            srv.close()

    def test_mcp_client_env_token_fallback_and_unauthorized_error(self) -> None:
        received_tokens: list[str | None] = []

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _serve() -> None:
            conn, _ = srv.accept()
            with conn:
                buf = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        req = json.loads(line.decode("utf-8"))
                        params = req.get("params") or {}
                        received_tokens.append(params.get("authToken"))
                        if req["method"] == "initialize":
                            resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2024-11-05"}}
                        else:
                            resp = {
                                "jsonrpc": "2.0",
                                "id": req["id"],
                                "error": {"code": -32001, "message": "Unauthorized: valid DevMCP authToken required"},
                            }
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        try:
            with mock.patch.dict(os.environ, {"PALIM_DEVMCP_TOKEN": "env-tok-99"}):
                client = DevMcpClient(port=port)
                with client:
                    with self.assertRaises(DevMcpError) as ctx:
                        client.list_tools()
                    self.assertIn("-32001", str(ctx.exception))
            self.assertEqual(received_tokens, ["env-tok-99", "env-tok-99"])
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
