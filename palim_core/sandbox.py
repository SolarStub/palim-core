#!/usr/bin/env python3
"""
Engine-agnostic game sandbox isolation manager for Palim modules.

Handles hardlink vs copy detection, disk footprint calculation, Steam AppID
preservation, port allocation, and process-lock-safe sandbox deletion using
module-provided SandboxPolicy exclusion masks.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from palim_core.fs import rmtree_safe
from palim_core.processes import find_running_processes_in_dir, kill_process_by_exe_name

DEFAULT_SANDBOX_ROOT_DIRNAME = "Palim_Sandboxes"
DEFAULT_SANDBOX_MARKER_FILENAME = ".palim_sandbox.json"
DEFAULT_DEVMCP_START_PORT = 27015
VALID_SANDBOX_MODES = ("auto", "hardlink", "copy")


@dataclass(frozen=True)
class SandboxPolicy:
    """Module-supplied exclusion and mutability rules for sandbox isolation."""

    excluded_dirs: frozenset[str] = field(default_factory=frozenset)
    excluded_files: frozenset[str] = field(default_factory=frozenset)
    excluded_suffixes: tuple[str, ...] = (".log",)
    local_save_dir_names: frozenset[str] = field(default_factory=lambda: frozenset({"saves", "savedata", "userdata"}))
    mutable_config_extensions: frozenset[str] = field(default_factory=lambda: frozenset({".cfg", ".ini"}))
    mutable_config_filenames: frozenset[str] = field(default_factory=lambda: frozenset({"steam_appid.txt"}))
    loader_overhead_bytes: int = 16 * 1024 * 1024
    sandbox_root_dirname: str = DEFAULT_SANDBOX_ROOT_DIRNAME
    marker_filename: str = DEFAULT_SANDBOX_MARKER_FILENAME


@dataclass
class SandboxFootprint:
    original_game_dir: Path
    sandbox_dir: Path
    requested_mode: str
    effective_mode: str
    hardlink_supported: bool
    fallback_reason: str | None
    game_size_bytes: int
    mutable_bytes: int
    estimated_bytes: int
    free_bytes: int
    remaining_bytes: int
    enough_space: bool
    file_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_game_dir": str(self.original_game_dir),
            "sandbox_dir": str(self.sandbox_dir),
            "requested_mode": self.requested_mode,
            "effective_mode": self.effective_mode,
            "hardlink_supported": self.hardlink_supported,
            "fallback_reason": self.fallback_reason,
            "game_size_bytes": self.game_size_bytes,
            "mutable_bytes": self.mutable_bytes,
            "estimated_bytes": self.estimated_bytes,
            "free_bytes": self.free_bytes,
            "remaining_bytes": self.remaining_bytes,
            "enough_space": self.enough_space,
            "file_count": self.file_count,
        }


def slugify_name(raw_name: str, fallback: str = "Game") -> str:
    """Converts a game display/folder name into a filesystem-safe ASCII slug."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_name.strip()).strip("_-")
    return cleaned or fallback


def default_sandbox_dir(
    original_game_dir: Path,
    game_name: str | None = None,
    *,
    sandbox_root: Path | None = None,
    suffix: str | None = None,
    root_dirname: str = DEFAULT_SANDBOX_ROOT_DIRNAME,
) -> Path:
    """Computes default isolated sandbox directory on the same volume as the game."""
    resolved_game = original_game_dir.expanduser().resolve()
    slug = slugify_name(game_name or resolved_game.name)
    if suffix:
        clean_suffix = slugify_name(suffix, "")
        if clean_suffix:
            slug = f"{slug}_{clean_suffix}"

    if sandbox_root is not None:
        return sandbox_root.expanduser().resolve() / slug

    if os.name == "nt" and resolved_game.drive:
        anchor = Path(f"{resolved_game.drive}{os.sep}")
        return anchor / root_dirname / slug

    return Path.home() / root_dirname / slug


def _find_existing_ancestor(path: Path) -> Path:
    cur = path.expanduser().resolve()
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            return cur
        cur = parent
    return cur


def _windows_filesystem_name(path: Path) -> str | None:
    if os.name != "nt":
        return None
    root_drive, _ = os.path.splitdrive(str(path))
    if not root_drive:
        return None
    root_path = f"{root_drive}{os.sep}"
    fs_buf = ctypes.create_unicode_buffer(64)
    vol_buf = ctypes.create_unicode_buffer(260)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
        ctypes.c_wchar_p(root_path),
        vol_buf,
        len(vol_buf),
        None,
        None,
        None,
        fs_buf,
        len(fs_buf),
    )
    if not ok:
        return None
    return fs_buf.value.upper() or None


def check_hardlink_support(source_dir: Path, target_dir: Path) -> tuple[bool, str | None]:
    """Checks whether hardlinks can be created between source_dir and target_dir."""
    src = source_dir.expanduser().resolve()
    dst_ancestor = _find_existing_ancestor(target_dir)

    if os.name == "nt":
        src_drive, _ = os.path.splitdrive(str(src))
        dst_drive, _ = os.path.splitdrive(str(dst_ancestor))
        if src_drive.lower() != dst_drive.lower():
            return False, (
                f"Песочница находится на другом логическом диске ({dst_drive or '?'} вместо {src_drive or '?'}). "
                "Hardlink невозможен между разными томами — будет использовано полное копирование."
            )
        fs_name = _windows_filesystem_name(dst_ancestor)
        if fs_name is not None and fs_name not in ("NTFS", "REFS"):
            return False, (
                f"Файловая система {fs_name} не поддерживает hardlink — будет использовано полное копирование."
            )
        return True, None

    try:
        if os.stat(src).st_dev != os.stat(dst_ancestor).st_dev:
            return False, "Песочница расположена на другом разделе файловой системы — требуется полное копирование."
    except OSError as exc:
        return False, f"Не удалось проверить файловую систему ({exc}) — используется полное копирование."
    return True, None


def _is_excluded_root_entry(rel_parts: tuple[str, ...], is_dir: bool, policy: SandboxPolicy) -> bool:
    if not rel_parts:
        return False
    top = rel_parts[0].lower()
    excluded_dirs = {d.lower() for d in policy.excluded_dirs}
    excluded_files = {f.lower() for f in policy.excluded_files}
    excluded_suffixes = tuple(s.lower() for s in policy.excluded_suffixes)
    if len(rel_parts) == 1:
        if is_dir and top in excluded_dirs:
            return True
        if not is_dir:
            if top in excluded_files:
                return True
            if any(top.endswith(sfx) for sfx in excluded_suffixes):
                return True
    elif top in excluded_dirs:
        return True
    return False


def _must_copy_file(rel_path: Path, policy: SandboxPolicy) -> bool:
    parts_low = [p.lower() for p in rel_path.parts]
    local_dirs = {d.lower() for d in policy.local_save_dir_names}
    if parts_low and parts_low[0] in local_dirs:
        return True
    name_low = rel_path.name.lower()
    if name_low in {f.lower() for f in policy.mutable_config_filenames}:
        return True
    return rel_path.suffix.lower() in {e.lower() for e in policy.mutable_config_extensions}


def _iter_clean_game_entries(
    original_game_dir: Path,
    policy: SandboxPolicy,
) -> tuple[list[Path], list[tuple[Path, Path, bool]]]:
    """Collects (dirs, files_with_rel_and_must_copy) excluding third-party loader artifacts."""
    root = original_game_dir.resolve()
    dirs: list[Path] = []
    files: list[tuple[Path, Path, bool]] = []

    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(root)

        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            rel_parts = (*rel_dir.parts, dname)
            if _is_excluded_root_entry(rel_parts, True, policy):
                continue
            kept_dirs.append(dname)
            dirs.append(Path(*rel_parts))
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            rel_parts = (*rel_dir.parts, fname)
            if _is_excluded_root_entry(rel_parts, False, policy):
                continue
            rel_path = Path(*rel_parts)
            src_file = cur / fname
            files.append((src_file, rel_path, _must_copy_file(rel_path, policy)))

    return dirs, files


def estimate_sandbox_footprint(
    original_game_dir: Path,
    sandbox_dir: Path,
    *,
    policy: SandboxPolicy | None = None,
    mode: str = "auto",
    auto_fallback: bool = True,
) -> SandboxFootprint:
    """Calculates clean game footprint, effective isolation mode, and free disk space."""
    pol = policy or SandboxPolicy()
    req_mode = mode.strip().lower()
    if req_mode not in VALID_SANDBOX_MODES:
        raise ValueError(f"Недопустимый режим изоляции '{mode}'; допустимо: {', '.join(VALID_SANDBOX_MODES)}.")

    src = original_game_dir.expanduser().resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"Папка игры не найдена: {src}")
    dst = sandbox_dir.expanduser().resolve()

    hardlink_ok, fallback_reason = check_hardlink_support(src, dst)
    if req_mode == "copy":
        effective_mode = "copy"
        reason = None
    elif req_mode == "hardlink":
        if not hardlink_ok:
            if not auto_fallback:
                raise ValueError(fallback_reason or "Режим hardlink недоступен для выбранной папки песочницы.")
            effective_mode = "copy"
            reason = fallback_reason
        else:
            effective_mode = "hardlink"
            reason = None
    else:
        effective_mode = "hardlink" if hardlink_ok else "copy"
        reason = None if hardlink_ok else fallback_reason

    _, files = _iter_clean_game_entries(src, pol)
    game_size_bytes = 0
    mutable_bytes = 0
    for src_file, _, must_copy in files:
        try:
            fsize = src_file.stat().st_size
        except OSError:
            fsize = 0
        game_size_bytes += fsize
        if must_copy:
            mutable_bytes += fsize

    if effective_mode == "copy":
        estimated_bytes = game_size_bytes + pol.loader_overhead_bytes
    else:
        estimated_bytes = mutable_bytes + pol.loader_overhead_bytes

    ancestor = _find_existing_ancestor(dst)
    usage = shutil.disk_usage(ancestor)
    free_bytes = int(usage.free)
    remaining_bytes = max(0, free_bytes - estimated_bytes)
    enough_space = free_bytes >= estimated_bytes

    return SandboxFootprint(
        original_game_dir=src,
        sandbox_dir=dst,
        requested_mode=req_mode,
        effective_mode=effective_mode,
        hardlink_supported=hardlink_ok,
        fallback_reason=reason,
        game_size_bytes=game_size_bytes,
        mutable_bytes=mutable_bytes,
        estimated_bytes=estimated_bytes,
        free_bytes=free_bytes,
        remaining_bytes=remaining_bytes,
        enough_space=enough_space,
        file_count=len(files),
    )


def detect_steam_appid(game_dir: Path) -> str | None:
    """Detects Steam AppID from existing steam_appid.txt or parent appmanifest_*.acf."""
    resolved = game_dir.expanduser().resolve()
    existing_txt = resolved / "steam_appid.txt"
    if existing_txt.is_file():
        raw = existing_txt.read_text(encoding="utf-8-sig", errors="replace").strip()
        first_token = raw.splitlines()[0].strip() if raw else ""
        if first_token.isdigit() and int(first_token) > 0:
            return first_token

    steamapps_candidates: list[Path] = []
    if resolved.parent.name.lower() == "common":
        steamapps_candidates.append(resolved.parent.parent)
    steamapps_candidates.append(resolved.parent)

    target_installdir = resolved.name.lower()
    for steamapps in steamapps_candidates:
        if not steamapps.is_dir():
            continue
        for acf in sorted(steamapps.glob("appmanifest_*.acf")):
            try:
                text = acf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m_install = re.search(r'"installdir"\s+"([^"]+)"', text, re.IGNORECASE)
            if not m_install or m_install.group(1).strip().lower() != target_installdir:
                continue
            m_appid = re.search(r'"appid"\s+"(\d+)"', text, re.IGNORECASE)
            if m_appid and int(m_appid.group(1)) > 0:
                return m_appid.group(1)
            m_name = re.match(r"appmanifest_(\d+)\.acf$", acf.name, re.IGNORECASE)
            if m_name and int(m_name.group(1)) > 0:
                return m_name.group(1)

    return None


def allocate_port(
    start_port: int = DEFAULT_DEVMCP_START_PORT,
    used_ports: set[int] | None = None,
    *,
    max_attempts: int = 100,
) -> int:
    """Finds an available localhost TCP port starting from start_port."""
    if start_port < 1024 or start_port > 65535:
        raise ValueError(f"Стартовый порт DevMCP вне диапазона 1024..65535: {start_port}")
    reserved = set(used_ports or ())
    for offset in range(max_attempts):
        port = start_port + offset
        if port > 65535:
            break
        if port in reserved:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"Не удалось подобрать свободный порт DevMCP, начиная с {start_port}.")


def _validate_sandbox_target_paths(src: Path, dst: Path) -> None:
    if src == dst:
        raise ValueError(f"Папка песочницы не может совпадать с оригиналом игры: {dst}")
    if src.is_relative_to(dst):
        raise ValueError(f"Папка песочницы ({dst}) не может быть родителем оригинала игры ({src}).")
    if dst.is_relative_to(src):
        raise ValueError(f"Папка песочницы ({dst}) не может находиться внутри оригинала игры ({src}).")


def create_sandbox(
    original_game_dir: Path,
    sandbox_dir: Path | None = None,
    *,
    policy: SandboxPolicy | None = None,
    game_name: str | None = None,
    mode: str = "auto",
    auto_fallback: bool = True,
    overwrite: bool = False,
    sandbox_root: Path | None = None,
) -> dict[str, Any]:
    """Creates an isolated game sandbox using hardlink or clean copy mode."""
    pol = policy or SandboxPolicy()
    src = original_game_dir.expanduser().resolve()
    dst = (
        sandbox_dir.expanduser().resolve()
        if sandbox_dir is not None
        else default_sandbox_dir(src, game_name, sandbox_root=sandbox_root, root_dirname=pol.sandbox_root_dirname)
    )
    _validate_sandbox_target_paths(src, dst)

    if dst.exists():
        if not overwrite:
            raise FileExistsError(f"Папка песочницы уже существует: {dst}")
        remove_sandbox(dst, original_game_dir=src, kill_running=False, policy=pol)

    footprint = estimate_sandbox_footprint(src, dst, policy=pol, mode=mode, auto_fallback=auto_fallback)
    if not footprint.enough_space:
        need_mb = footprint.estimated_bytes / (1024 * 1024)
        free_mb = footprint.free_bytes / (1024 * 1024)
        raise OSError(
            f"Недостаточно свободного места на диске для создания песочницы: "
            f"требуется ~{need_mb:.1f} МБ, свободно {free_mb:.1f} МБ."
        )

    dirs, files = _iter_clean_game_entries(src, pol)
    dst.mkdir(parents=True, exist_ok=True)
    for rel_dir in dirs:
        (dst / rel_dir).mkdir(parents=True, exist_ok=True)

    linked_files = 0
    copied_files = 0
    for src_file, rel_path, must_copy in files:
        dst_file = dst / rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        if footprint.effective_mode == "copy" or must_copy:
            shutil.copy2(src_file, dst_file)
            copied_files += 1
        else:
            try:
                os.link(src_file, dst_file)
                linked_files += 1
            except OSError:
                shutil.copy2(src_file, dst_file)
                copied_files += 1

    steam_appid = detect_steam_appid(src)
    if steam_appid:
        (dst / "steam_appid.txt").write_text(f"{steam_appid}\n", encoding="utf-8")

    marker_payload = {
        "original_game_dir": str(src),
        "mode": footprint.effective_mode,
        "steam_appid": steam_appid,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "linked_files": linked_files,
        "copied_files": copied_files,
    }
    marker_path = dst / pol.marker_filename
    marker_path.write_text(
        json.dumps(marker_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    return {
        **footprint.to_dict(),
        "steam_appid": steam_appid,
        "linked_files": linked_files,
        "copied_files": copied_files,
        "marker_path": str(marker_path),
    }


def remove_sandbox(
    sandbox_dir: Path,
    *,
    original_game_dir: Path | None = None,
    kill_running: bool = False,
    policy: SandboxPolicy | None = None,
) -> dict[str, Any]:
    """Safely deletes a Palim sandbox after verifying marker, original path safety, and process locks."""
    pol = policy or SandboxPolicy()
    dst = sandbox_dir.expanduser().resolve()
    if not dst.exists():
        return {"removed": False, "reason": "not_found", "sandbox_dir": str(dst)}

    marker_path = dst / pol.marker_filename
    marker_data: dict[str, Any] = {}
    if marker_path.is_file():
        try:
            loaded = json.loads(marker_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                marker_data = loaded
        except (OSError, json.JSONDecodeError):
            pass

    if not marker_data and dst.parent.name != pol.sandbox_root_dirname:
        raise ValueError(
            f"Отказ в удалении {dst}: отсутствует маркер песочницы {pol.marker_filename}. "
            "Palim удаляет только созданные им песочницы."
        )

    orig_path = original_game_dir
    if orig_path is None and isinstance(marker_data.get("original_game_dir"), str):
        orig_path = Path(marker_data["original_game_dir"])
    if orig_path is not None:
        _validate_sandbox_target_paths(orig_path.expanduser().resolve(), dst)

    running = find_running_processes_in_dir(dst)
    if running:
        if not kill_running:
            names = ", ".join(f"{p['name']} (PID {p['pid']})" for p in running)
            raise RuntimeError(
                f"Невозможно удалить песочницу {dst}: игра ещё запущена ({names}). Закройте игру перед очисткой."
            )
        for proc in running:
            kill_process_by_exe_name(str(proc["name"]), pid=int(proc["pid"]))
        time.sleep(0.3)
        still_running = find_running_processes_in_dir(dst)
        if still_running:
            names = ", ".join(f"{p['name']} (PID {p['pid']})" for p in still_running)
            raise RuntimeError(f"Не удалось завершить процессы песочницы {dst}: {names}.")

    rmtree_safe(dst)
    return {"removed": True, "reason": "deleted", "sandbox_dir": str(dst)}
