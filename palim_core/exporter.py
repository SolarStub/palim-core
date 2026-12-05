#!/usr/bin/env python3
"""
Engine-agnostic export primitives: clean project tree copying, MIT LICENSE
generation, and ZIP archive assembly from caller-supplied entries.
"""

from __future__ import annotations

import os
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

from palim_core.fs import rmtree_safe

DEFAULT_PROMOTE_EXCLUDED_TOP_DIRS = frozenset(
    {
        ".git",
        ".cursor",
        ".vscode",
        "saves_backup",
        "reports",
        "__pycache__",
        "bin",
        "obj",
    }
)

DEFAULT_PROMOTE_EXCLUDED_ROOT_FILES = frozenset(
    {
        ".palim.local.yaml",
        "palim.cmd",
        ".mcp.json",
        "PALIM_BRIEF.md",
        "draft.json",
        "saves_backup_meta.json",
    }
)

MIT_LICENSE_TEMPLATE = """MIT License

Copyright (c) {year} {author}

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


def render_mit_license(author: str = "Mod Author", *, year: int | None = None) -> str:
    """Renders MIT LICENSE text for exported projects."""
    return MIT_LICENSE_TEMPLATE.format(year=year or datetime.now().year, author=author.strip() or "Mod Author")


def copy_clean_project_tree(
    src_dir: Path,
    dst_dir: Path,
    *,
    excluded_top_dirs: frozenset[str] = DEFAULT_PROMOTE_EXCLUDED_TOP_DIRS,
    excluded_root_files: frozenset[str] = DEFAULT_PROMOTE_EXCLUDED_ROOT_FILES,
    excluded_nested_dirs: frozenset[str] = frozenset({"bin", "obj", "__pycache__"}),
    overwrite: bool = False,
) -> int:
    """Copies src_dir to dst_dir excluding local bindings, build artifacts, and logs."""
    src = src_dir.expanduser().resolve()
    dst = dst_dir.expanduser().resolve()
    if dst == src or src.is_relative_to(dst) or dst.is_relative_to(src):
        raise ValueError(f"Целевая папка проекта ({dst}) не должна пересекаться с источником ({src}).")

    if dst.exists():
        if not overwrite:
            if any(dst.iterdir()):
                raise FileExistsError(f"Целевая папка проекта не пуста: {dst}")
        else:
            rmtree_safe(dst)
    dst.mkdir(parents=True, exist_ok=True)

    copied_files = 0
    for dirpath, dirnames, filenames in os.walk(src):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(src)
        if rel_dir == Path("."):
            dirnames[:] = [d for d in sorted(dirnames) if d not in excluded_top_dirs]
        else:
            dirnames[:] = [d for d in sorted(dirnames) if d not in excluded_nested_dirs]

        (dst / rel_dir).mkdir(parents=True, exist_ok=True)
        for fname in sorted(filenames):
            if rel_dir == Path(".") and fname in excluded_root_files:
                continue
            if fname.endswith(".Local.props") or fname.endswith(".pyc"):
                continue
            if fname.lower().endswith(".log"):
                continue
            shutil.copy2(cur / fname, dst / rel_dir / fname)
            copied_files += 1

    return copied_files


def write_zip_package(
    output_zip: Path,
    *,
    file_entries: list[tuple[Path, str]],
    text_entries: list[tuple[str, str]] | None = None,
) -> list[str]:
    """Creates a compressed ZIP archive from (disk_path, archive_path) and (text, archive_path) entries."""
    out_zip = output_zip.expanduser().resolve()
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    included: list[str] = []
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src_path, arc_name in file_entries:
            zf.write(src_path, arc_name)
            included.append(arc_name)
        for content, arc_name in text_entries or ():
            zf.writestr(arc_name, content.encode("utf-8"))
            included.append(arc_name)
    return included
