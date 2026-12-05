#!/usr/bin/env python3
"""
Engine-agnostic save backup, fork/clean-slate session modes, and restore engine.

Operates on save paths and name candidates discovered by the caller module,
keeping engine-specific heuristics (like engine-specific app metadata) out of palim_core.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from palim_core.fs import handle_readonly_remove_error, rmtree_safe
from palim_core.processes import find_running_processes_in_dir

SAVES_BACKUP_DIRNAME = "saves_backup"
SAVES_META_FILENAME = "saves_backup_meta.json"
VALID_SAVE_MODES = ("fork", "clean", "none")


def find_child_ci(parent: Path, name: str) -> Path | None:
    """Finds a direct child directory matching name case-insensitively."""
    if not parent.is_dir() or not name:
        return None
    exact = parent / name
    if exact.is_dir():
        return exact
    low = name.lower()
    try:
        for child in parent.iterdir():
            if child.is_dir() and child.name.lower() == low:
                return child
    except OSError:
        return None
    return None


def default_system_roots(user_home: Path | None = None) -> dict[str, Path]:
    """Returns standard Windows/user save container directories."""
    home = (user_home or Path.home()).expanduser().resolve()
    if user_home is not None:
        return {
            "locallow": home / "AppData" / "LocalLow",
            "roaming": home / "AppData" / "Roaming",
            "local": home / "AppData" / "Local",
            "my_games": home / "Documents" / "My Games",
        }
    roaming_env = os.environ.get("APPDATA", "").strip()
    local_env = os.environ.get("LOCALAPPDATA", "").strip()
    return {
        "locallow": home / "AppData" / "LocalLow",
        "roaming": Path(roaming_env).expanduser().resolve() if roaming_env else (home / "AppData" / "Roaming"),
        "local": Path(local_env).expanduser().resolve() if local_env else (home / "AppData" / "Local"),
        "my_games": home / "Documents" / "My Games",
    }


def count_dir_files(root_dir: Path) -> tuple[int, int]:
    """Counts total regular files and cumulative byte size inside root_dir."""
    files = 0
    total_bytes = 0
    if not root_dir.is_dir():
        return 0, 0
    for item in root_dir.rglob("*"):
        if item.is_file():
            files += 1
            try:
                total_bytes += item.stat().st_size
            except OSError:
                pass
    return files, total_bytes


def discover_saves_from_candidates(
    game_dir: Path,
    *,
    explicit_save_dir: Path | None = None,
    local_save_dir_names: frozenset[str] = frozenset({"saves", "savedata", "userdata"}),
    priority_candidates: list[tuple[str, Path]] | None = None,
    name_candidates: list[str] | None = None,
    system_roots: dict[str, Path] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Runs generic deterministic save discovery using module-supplied candidates."""
    resolved_game = game_dir.expanduser().resolve()
    if not resolved_game.is_dir():
        raise FileNotFoundError(f"Папка игры не найдена: {resolved_game}")

    meta_extra = dict(extra_meta or {})

    def _found_payload(save_dir: Path, source: str, message: str, *, is_local: bool) -> dict[str, Any]:
        files, size_bytes = count_dir_files(save_dir)
        return {
            "found": True,
            "status": "found",
            "source": source,
            "save_dir": str(save_dir),
            "is_local_to_game": is_local,
            "needs_manual": False,
            "candidates": [str(save_dir)],
            "file_count": files,
            "size_bytes": size_bytes,
            "message": message,
            **meta_extra,
        }

    if explicit_save_dir is not None:
        cand = explicit_save_dir.expanduser().resolve()
        if cand.is_dir():
            return _found_payload(
                cand,
                "explicit",
                f"Используется указанная папка сохранений: {cand}",
                is_local=cand.is_relative_to(resolved_game),
            )
        return {
            "found": False,
            "status": "not_found",
            "source": "explicit",
            "save_dir": None,
            "is_local_to_game": False,
            "needs_manual": True,
            "candidates": [],
            "file_count": 0,
            "size_bytes": 0,
            "message": f"Указанная папка сохранений не найдена: {cand}. Укажите существующую папку вручную.",
            **meta_extra,
        }

    local_names_low = {n.lower() for n in local_save_dir_names}
    local_matches: list[Path] = []
    try:
        for child in sorted(resolved_game.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and child.name.lower() in local_names_low:
                local_matches.append(child.resolve())
    except OSError:
        local_matches = []

    if len(local_matches) == 1:
        save_dir = local_matches[0]
        return _found_payload(
            save_dir,
            "local_game",
            f"Обнаружены локальные сохранения внутри папки игры ({save_dir.name}/).",
            is_local=True,
        )
    if len(local_matches) > 1:
        return {
            "found": False,
            "status": "ambiguous",
            "source": "local_game",
            "save_dir": None,
            "is_local_to_game": True,
            "needs_manual": True,
            "candidates": [str(p) for p in local_matches],
            "file_count": 0,
            "size_bytes": 0,
            "message": "В папке игры найдено несколько возможных папок сохранений — выберите нужную вручную.",
            **meta_extra,
        }

    for source_label, cand_path in priority_candidates or ():
        resolved_cand = cand_path.expanduser().resolve()
        if resolved_cand.is_dir():
            return _found_payload(
                resolved_cand,
                source_label,
                f"Папка сохранений найдена: {resolved_cand}",
                is_local=resolved_cand.is_relative_to(resolved_game),
            )

    roots = system_roots or default_system_roots()
    found_candidates: list[Path] = []
    seen_keys: set[str] = set()
    for base_key in ("my_games", "roaming", "local"):
        base_dir = roots.get(base_key)
        if base_dir is None or not base_dir.is_dir():
            continue
        for cand_name in name_candidates or ():
            match_dir = find_child_ci(base_dir, cand_name)
            if match_dir is None:
                continue
            resolved_match = match_dir.resolve()
            norm_key = os.path.normcase(str(resolved_match))
            if norm_key not in seen_keys:
                seen_keys.add(norm_key)
                found_candidates.append(resolved_match)

    if len(found_candidates) == 1:
        resolved_save = found_candidates[0]
        return _found_payload(
            resolved_save,
            "system_candidate",
            f"Папка сохранений найдена в системном каталоге: {resolved_save}",
            is_local=False,
        )

    if len(found_candidates) > 1:
        return {
            "found": False,
            "status": "ambiguous",
            "source": "system_candidate",
            "save_dir": None,
            "is_local_to_game": False,
            "needs_manual": True,
            "candidates": [str(p) for p in found_candidates],
            "file_count": 0,
            "size_bytes": 0,
            "message": "Найдено несколько возможных папок сохранений — выберите нужную вручную, чтобы не затронуть лишние данные.",
            **meta_extra,
        }

    return {
        "found": False,
        "status": "not_found",
        "source": "none",
        "save_dir": None,
        "is_local_to_game": False,
        "needs_manual": True,
        "candidates": [],
        "file_count": 0,
        "size_bytes": 0,
        "message": "Папка сохранений не найдена автоматически. Укажите её вручную или пропустите изоляцию сейвов.",
        **meta_extra,
    }


def _clear_directory_contents(target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    for child in list(target_dir.iterdir()):
        if child.is_dir():
            shutil.rmtree(child, onexc=handle_readonly_remove_error)
        else:
            try:
                child.unlink()
            except OSError:
                os.chmod(child, stat.S_IWRITE)
                child.unlink()


def _copy_dir_contents(src_dir: Path, dst_dir: Path) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        target = dst_dir / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)


def get_saves_backup_status(draft_dir: Path) -> dict[str, Any]:
    """Returns backup metadata and presence status for a draft directory."""
    d_dir = draft_dir.expanduser().resolve()
    backup_dir = d_dir / SAVES_BACKUP_DIRNAME
    meta_path = d_dir / SAVES_META_FILENAME
    if not meta_path.is_file():
        return {"has_backup": False, "backup_dir": str(backup_dir), "meta": None}
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            meta = {}
    except (OSError, json.JSONDecodeError):
        meta = {}
    return {
        "has_backup": backup_dir.is_dir() and bool(meta),
        "backup_dir": str(backup_dir),
        "meta": meta,
    }


def prepare_saves_session(
    save_dir: Path,
    draft_dir: Path,
    *,
    mode: str = "fork",
    sandbox_dir: Path | None = None,
    original_game_dir: Path | None = None,
    overwrite_backup: bool = False,
) -> dict[str, Any]:
    """Backs up confirmed save_dir to draft_dir/saves_backup and applies 'fork' or 'clean' mode."""
    clean_mode = mode.strip().lower()
    if clean_mode not in VALID_SAVE_MODES:
        raise ValueError(f"Недопустимый режим сохранений '{mode}'; допустимо: {', '.join(VALID_SAVE_MODES)}.")

    d_dir = draft_dir.expanduser().resolve()
    d_dir.mkdir(parents=True, exist_ok=True)
    src_saves = save_dir.expanduser().resolve()

    if clean_mode == "none":
        return {"mode": "none", "backup_created": False, "active_save_dir": str(src_saves)}

    if not src_saves.is_dir():
        raise FileNotFoundError(f"Папка сохранений не найдена: {src_saves}")

    if src_saves.is_relative_to(d_dir) or d_dir.is_relative_to(src_saves):
        raise ValueError(f"Папка сохранений ({src_saves}) не может пересекаться с папкой черновика ({d_dir}).")
    if original_game_dir is not None:
        orig_chk = original_game_dir.expanduser().resolve()
        if orig_chk.is_relative_to(src_saves):
            raise ValueError(
                f"Недопустимая папка сохранений ({src_saves}): она совпадает с корнем игры ({orig_chk}) или содержит его."
            )
    if sandbox_dir is not None:
        sb_chk = sandbox_dir.expanduser().resolve()
        if sb_chk.is_relative_to(src_saves):
            raise ValueError(
                f"Недопустимая папка сохранений ({src_saves}): она совпадает с корнем песочницы ({sb_chk}) или содержит его."
            )

    active_saves = src_saves
    if sandbox_dir is not None and original_game_dir is not None:
        orig_res = original_game_dir.expanduser().resolve()
        sb_res = sandbox_dir.expanduser().resolve()
        if src_saves.is_relative_to(orig_res):
            rel = src_saves.relative_to(orig_res)
            active_saves = (sb_res / rel).resolve()
            active_saves.mkdir(parents=True, exist_ok=True)

    backup_dir = d_dir / SAVES_BACKUP_DIRNAME
    meta_path = d_dir / SAVES_META_FILENAME
    backup_created = False

    if overwrite_backup or not meta_path.is_file():
        if backup_dir.exists():
            rmtree_safe(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        _copy_dir_contents(src_saves, backup_dir)
        files, size_bytes = count_dir_files(backup_dir)
        meta = {
            "source_dir": str(active_saves),
            "original_save_dir": str(src_saves),
            "mode": clean_mode,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "file_count": files,
            "size_bytes": size_bytes,
        }
        meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        backup_created = True
    else:
        files, size_bytes = count_dir_files(backup_dir)

    if clean_mode == "clean":
        _clear_directory_contents(active_saves)

    return {
        "mode": clean_mode,
        "backup_created": backup_created,
        "backup_dir": str(backup_dir),
        "active_save_dir": str(active_saves),
        "file_count": files,
        "size_bytes": size_bytes,
    }


def restore_saves_backup(
    draft_dir: Path,
    *,
    target_save_dir: Path | None = None,
    running_check_dir: Path | None = None,
) -> dict[str, Any]:
    """Restores saves from draft_dir/saves_backup back to the active save folder."""
    if running_check_dir is not None:
        running = find_running_processes_in_dir(running_check_dir)
        if running:
            names = ", ".join(f"{p['name']} (PID {p['pid']})" for p in running)
            raise RuntimeError(f"Закройте запущенную игру ({names}) перед восстановлением сохранений.")

    d_dir = draft_dir.expanduser().resolve()
    backup_dir = d_dir / SAVES_BACKUP_DIRNAME
    meta_path = d_dir / SAVES_META_FILENAME
    if not backup_dir.is_dir() or not meta_path.is_file():
        raise FileNotFoundError(f"Резервная копия сохранений не найдена в {d_dir}")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    raw_dest = str(target_save_dir) if target_save_dir is not None else str(meta.get("source_dir") or "")
    if not raw_dest.strip():
        raise ValueError("В метаданных резервной копии отсутствует целевой путь сохранений.")
    dest = Path(raw_dest).expanduser().resolve()

    _clear_directory_contents(dest)
    _copy_dir_contents(backup_dir, dest)
    files, size_bytes = count_dir_files(dest)
    return {
        "restored": True,
        "target_dir": str(dest),
        "file_count": files,
        "size_bytes": size_bytes,
    }
