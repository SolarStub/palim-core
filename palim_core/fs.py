#!/usr/bin/env python3
"""Shared filesystem helpers for Palim modules (read-only rmtree and safe zip extraction)."""

from __future__ import annotations

import os
import shutil
import stat
import zipfile
from pathlib import Path
from typing import Any


def handle_readonly_remove_error(func: Any, path: str, _exc: Any) -> None:
    """Clears read-only attribute on Windows files before retrying removal."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def rmtree_safe(target_dir: Path) -> None:
    """Recursively removes target_dir handling Windows read-only attributes."""
    shutil.rmtree(target_dir, onexc=handle_readonly_remove_error)


def safe_extract_zip(zip_path: Path, dest_dir: Path, *, label: str = "архива") -> int:
    """Extracts a ZIP archive into dest_dir while blocking path traversal (zip-slip) and hardlink inode mutation."""
    resolved_dest = dest_dir.expanduser().resolve()
    resolved_dest.mkdir(parents=True, exist_ok=True)
    extracted = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_name = member.filename.replace("\\", "/").lstrip("/")
            if not member_name:
                continue
            if len(member_name) >= 2 and member_name[1] == ":":
                raise ValueError(f"Обнаружен небезопасный путь внутри {label}: {member.filename}")
            target_path = (resolved_dest / member_name).resolve()
            if not target_path.is_relative_to(resolved_dest):
                raise ValueError(f"Обнаружен небезопасный путь внутри {label}: {member.filename}")
            if member.is_dir():
                target_path.mkdir(parents=True, exist_ok=True)
                continue
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.exists() or target_path.is_symlink():
                target_path.unlink()
            with zf.open(member, "r") as src_fh, target_path.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            extracted += 1
    return extracted
