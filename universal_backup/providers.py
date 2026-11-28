"""Source inventory and transfer providers used by the shared backup engine.

Providers describe where source files live and how missing content is fetched.
The content-addressed engine owns hashing, deduplication, snapshots and restore.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from .android import (
    AdbInventoryUnsupported,
    pull_adb_file,
    scan_adb_sources,
    stage_adb_sources,
)
from .engine import scan


class SourceProviderError(RuntimeError):
    """Raised when a source provider cannot produce a safe inventory."""


class LocalFilesystemProvider:
    """Inventory local paths on Linux desktop or in a Termux CLI session."""

    kind = "local"
    remote = False

    def __init__(self, entries):
        self.sources = []
        self._source_map = {}
        for entry in entries:
            alias = str(entry["name"])
            path = Path(entry["path"]).expanduser()
            self.sources.append((alias, path))
            self._source_map[alias] = path

    def inventory(self):
        return scan(self.sources)

    def fetch_file(self, logical_path, _metadata, destination):
        alias, relative = logical_path.split("/", 1)
        source = self._source_map[alias] / Path(*Path(relative).parts)
        if source.is_symlink() or not source.is_file():
            raise SourceProviderError(f"source file disappeared or became unsafe: {source}")
        shutil.copyfile(source, destination)

    def manifest_sources(self):
        return self.sources

    def close(self):
        return None


class TermuxFilesystemProvider(LocalFilesystemProvider):
    """CLI-only local filesystem provider for Python running under Termux.

    It deliberately has no GUI integration. A Termux path is still backed up
    through the same common inventory and content-addressed engine.
    """

    kind = "termux"


class AndroidAdbProvider:
    """ADB provider with remote hashing and a safe full-pull fallback."""

    kind = "android"
    remote = True

    def __init__(self, serial, entries, staging_parent):
        self.serial = str(serial)
        self.entries = list(entries)
        self.staging_parent = Path(staging_parent)
        self._fallback_root = None
        self._fallback_sources = {}
        self._remote_roots = {str(item["name"]): str(item["path"]) for item in self.entries}

    def inventory(self):
        try:
            return scan_adb_sources(self.serial, self.entries)
        except AdbInventoryUnsupported:
            print(
                "[ADB] Remote SHA-256 tools unavailable; using safe full-folder transfer fallback.",
                flush=True,
            )
            self._fallback_root, pulled = stage_adb_sources(
                self.serial, self.entries, staging_parent=self.staging_parent
            )
            self._fallback_sources = {alias: path for alias, path in pulled}
            return scan(pulled)

    def fetch_file(self, logical_path, _metadata, destination):
        alias, relative = logical_path.split("/", 1)
        if self._fallback_root is not None:
            source = self._fallback_sources[alias] / Path(*Path(relative).parts)
            if source.is_symlink() or not source.is_file():
                raise SourceProviderError(f"staged Android file is missing or unsafe: {source}")
            shutil.copyfile(source, destination)
            return
        remote_root = self._remote_roots[alias].rstrip("/")
        remote_path = f"{remote_root}/{relative}"
        pull_adb_file(self.serial, remote_path, destination)

    def manifest_sources(self):
        return [(str(item["name"]), str(item["path"])) for item in self.entries]

    def close(self):
        if self._fallback_root is not None:
            shutil.rmtree(self._fallback_root, ignore_errors=True)
            self._fallback_root = None
            self._fallback_sources = {}


def provider_for_source(source, *, staging_parent=None):
    """Create the correct inventory provider for a validated source mapping."""
    source_type = source.get("type")
    entries = source.get("entries") or []
    if source_type == "android":
        if staging_parent is None:
            raise SourceProviderError("Android provider requires destination-backed staging")
        return AndroidAdbProvider(source.get("device_id"), entries, staging_parent)
    if source_type in ("local", "termux"):
        if source_type == "termux" or os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
            return TermuxFilesystemProvider(entries)
        return LocalFilesystemProvider(entries)
    raise SourceProviderError(f"unsupported source provider: {source_type!r}")
