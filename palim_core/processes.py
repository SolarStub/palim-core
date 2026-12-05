#!/usr/bin/env python3
"""OS-level process inspection and graceful termination helpers."""

from __future__ import annotations

import csv
import ctypes
import io
import os
import subprocess
import time
from pathlib import Path
from typing import Any


def list_windows_processes_with_paths() -> list[tuple[int, str]]:
    """Enumerates running Windows processes with full executable paths via kernel32 ctypes."""
    if os.name != "nt":
        return []

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.OpenProcess.restype = ctypes.c_void_p

    snapshot = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot in (None, INVALID_HANDLE_VALUE):
        return []

    results: list[tuple[int, str]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not k32.Process32FirstW(ctypes.c_void_p(snapshot), ctypes.byref(entry)):
            return results
        while True:
            pid = int(entry.th32ProcessID)
            if pid > 0:
                h_proc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if h_proc:
                    try:
                        buf_len = ctypes.c_uint32(1024)
                        buf = ctypes.create_unicode_buffer(1024)
                        if k32.QueryFullProcessImageNameW(ctypes.c_void_p(h_proc), 0, buf, ctypes.byref(buf_len)):
                            results.append((pid, buf.value))
                    finally:
                        k32.CloseHandle(ctypes.c_void_p(h_proc))
            if not k32.Process32NextW(ctypes.c_void_p(snapshot), ctypes.byref(entry)):
                break
    finally:
        k32.CloseHandle(ctypes.c_void_p(snapshot))

    return results


def find_running_processes_in_dir(target_dir: Path) -> list[dict[str, Any]]:
    """Returns running processes whose executable resides inside target_dir."""
    resolved = target_dir.expanduser().resolve()
    running: list[dict[str, Any]] = []

    if os.name == "nt":
        for pid, exe_str in list_windows_processes_with_paths():
            try:
                exe_path = Path(exe_str).resolve()
            except OSError:
                continue
            if exe_path.is_relative_to(resolved):
                running.append({"pid": pid, "name": exe_path.name, "exe_path": str(exe_path)})
        return running

    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                exe_path = (entry / "exe").resolve(strict=True)
            except OSError:
                continue
            if exe_path.is_relative_to(resolved):
                running.append({"pid": int(entry.name), "name": exe_path.name, "exe_path": str(exe_path)})
    return running


def list_pids_by_exe_name(exe_name: str) -> set[int]:
    """Returns currently running PIDs matching exe_name (Windows)."""
    if os.name != "nt":
        return set()
    image_name = f"{Path(exe_name).stem}.exe"
    proc = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    pids: set[int] = set()
    for row in csv.reader(io.StringIO(proc.stdout)):
        if len(row) >= 2 and row[0].strip().lower() == image_name.lower():
            try:
                pids.add(int(row[1].strip()))
            except ValueError:
                pass
    return pids


def kill_process_by_exe_name(exe_name: str, pid: int | None = None, graceful_timeout: float = 3.0) -> None:
    """Requests graceful window close first so logs flush, then force-kills."""
    proc_stem = Path(exe_name).stem
    if os.name == "nt":
        if pid is not None:
            subprocess.run(["taskkill", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            deadline = time.monotonic() + graceful_timeout
            while time.monotonic() < deadline:
                if pid not in list_pids_by_exe_name(exe_name):
                    return
                time.sleep(0.2)
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return

        image_name = f"{proc_stem}.exe"
        subprocess.run(["taskkill", "/IM", image_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        deadline = time.monotonic() + graceful_timeout
        while time.monotonic() < deadline:
            if not list_pids_by_exe_name(exe_name):
                return
            time.sleep(0.2)
        subprocess.run(["taskkill", "/F", "/IM", image_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        subprocess.run(
            ["pkill", "-f", proc_stem],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
