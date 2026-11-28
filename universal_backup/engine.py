"""Content-addressed backup engine with a shared SQLite repository index.

A backup set owns its version manifests. One repository on a destination
filesystem owns immutable SHA-256 objects shared by every job using that
repository. Manifests, not the SQLite index, remain the restoration authority.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid


class BackupError(RuntimeError):
    """Raised when a backup, verification, or restore cannot be completed safely."""


_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_REPOSITORY_MARKER = ".universal-backup-repository.json"
_INDEX_NAME = "backup-index.sqlite3"


def digest(path: Path | str) -> str:
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def safe_rel(value: str) -> PurePosixPath:
    path = PurePosixPath(str(value))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise BackupError(f"unsafe relative path: {value}")
    if any("\x00" in part for part in path.parts):
        raise BackupError(f"unsafe relative path: {value}")
    return path


@contextmanager
def lock(root: Path | str):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".universal-backup.lock").open("a+") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("backup repository is busy") from exc
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _paths_overlap(source: Path, destination: Path) -> bool:
    return source == destination or source in destination.parents or destination in source.parents


def _validate_backup_paths(sources, root, object_root=None):
    dataset_root = Path(root).expanduser()
    if dataset_root.is_symlink():
        raise BackupError(f"backup destination must not be a symlink: {dataset_root}")
    dataset_root = dataset_root.resolve()

    repository_root = Path(object_root).expanduser() if object_root is not None else dataset_root
    if repository_root.is_symlink():
        raise BackupError(f"object repository must not be a symlink: {repository_root}")
    repository_root = repository_root.resolve()

    if dataset_root != repository_root and _paths_overlap(dataset_root, repository_root):
        raise BackupError("backup set directory and shared repository must not overlap")

    normalized = []
    aliases = set()
    for alias, source in sources:
        if not isinstance(alias, str) or not alias or "/" in alias or alias in (".", ".."):
            raise BackupError("invalid source alias")
        if "\x00" in alias or any(ord(char) < 32 for char in alias):
            raise BackupError("invalid source alias")
        if alias in aliases:
            raise BackupError(f"duplicate source alias: {alias}")
        aliases.add(alias)

        source_path = Path(source).expanduser()
        if source_path.is_symlink() or not source_path.is_dir():
            raise BackupError(f"source missing or unsafe: {source_path}")
        source_path = source_path.resolve()
        if _paths_overlap(source_path, dataset_root) or _paths_overlap(source_path, repository_root):
            raise BackupError(
                f"source overlaps a backup destination or shared object repository: {source_path}"
            )
        normalized.append((alias, source_path))

    if not normalized:
        raise BackupError("at least one source directory is required")
    return normalized, dataset_root, repository_root


def scan(sources):
    """Build a local filesystem inventory, hashing every regular file."""
    files = {}
    directories = []
    for alias, source in sources:
        if not alias or "/" in alias or alias in (".", ".."):
            raise BackupError("invalid source alias")
        root = Path(source)
        if not root.is_dir() or root.is_symlink():
            raise BackupError(f"source missing or unsafe: {root}")
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                raise BackupError(f"symlink refused: {path}")
            relative = path.relative_to(root).as_posix()
            if not relative:
                continue
            key = f"{alias}/{relative}"
            if path.is_dir():
                directories.append(key)
            elif path.is_file():
                before = path.stat()
                sha = digest(path)
                after = path.stat()
                if (before.st_size, before.st_mtime_ns, before.st_ino) != (
                    after.st_size, after.st_mtime_ns, after.st_ino
                ):
                    raise BackupError(f"file changed during scan: {path}")
                files[key] = {
                    "sha256": sha,
                    "size": after.st_size,
                    "mtime_ns": after.st_mtime_ns,
                    "mode": after.st_mode & 0o777,
                }
    return {"files": files, "directories": sorted(set(directories))}


def _object_path(object_root: Path, sha256: str) -> Path:
    if not _HASH_RE.fullmatch(str(sha256)):
        raise BackupError(f"invalid SHA-256 value: {sha256!r}")
    return object_root / "Objects" / sha256[:2] / sha256[2:]


def _ensure_repository(object_root: Path) -> str:
    object_root.mkdir(parents=True, exist_ok=True)
    marker = object_root / _REPOSITORY_MARKER
    if marker.is_symlink():
        raise BackupError("repository marker must not be a symbolic link")
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            repository_id = data.get("repository_id")
            if data.get("schema") != 1 or not isinstance(repository_id, str) or not repository_id:
                raise ValueError("invalid marker")
            return repository_id
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise BackupError("shared object repository marker is invalid") from exc

    repository_id = str(uuid.uuid4())
    temporary = object_root / f".{_REPOSITORY_MARKER}.{os.getpid()}.tmp"
    temporary.write_text(
        json.dumps({"schema": 1, "repository_id": repository_id}, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, marker)
    (object_root / "Objects").mkdir(exist_ok=True)
    return repository_id


class ContentIndex:
    """SQLite accelerator for immutable content objects and manifest references."""

    def __init__(self, repository_root: Path, database_path: Path | None = None):
        self.root = Path(repository_root)
        _ensure_repository(self.root)
        self.path = Path(database_path) if database_path is not None else self.root / _INDEX_NAME
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, timeout=30)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS objects (
                sha256 TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                relative_path TEXT NOT NULL,
                device INTEGER,
                inode INTEGER,
                mtime_ns INTEGER,
                verified_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS file_references (
                job_id TEXT NOT NULL,
                version TEXT NOT NULL,
                logical_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                mode INTEGER,
                PRIMARY KEY (job_id, version, logical_path)
            );
            CREATE INDEX IF NOT EXISTS idx_file_references_hash
                ON file_references(sha256);
            """
        )
        self.connection.commit()

    def close(self):
        self.connection.close()

    def object_is_valid(self, sha256: str, size: int) -> bool:
        path = _object_path(self.root, sha256)
        if not path.is_file() or path.is_symlink():
            return False
        try:
            stat = path.stat()
        except OSError:
            return False
        if stat.st_size != size:
            return False

        row = self.connection.execute(
            "SELECT size, device, inode, mtime_ns FROM objects WHERE sha256=?",
            (sha256,),
        ).fetchone()
        if row and row == (size, stat.st_dev, stat.st_ino, stat.st_mtime_ns):
            return True

        if digest(path) != sha256:
            return False
        self.record_object(sha256, size, path)
        return True

    def record_object(self, sha256: str, size: int, path: Path):
        stat = path.stat()
        self.connection.execute(
            """INSERT INTO objects(sha256,size,relative_path,device,inode,mtime_ns,verified_utc)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(sha256) DO UPDATE SET
                 size=excluded.size, relative_path=excluded.relative_path,
                 device=excluded.device, inode=excluded.inode,
                 mtime_ns=excluded.mtime_ns, verified_utc=excluded.verified_utc""",
            (
                sha256, size, path.relative_to(self.root).as_posix(), stat.st_dev,
                stat.st_ino, stat.st_mtime_ns, datetime.now(timezone.utc).isoformat(),
            ),
        )

    def register_manifest(self, job_id: str, manifest: dict):
        version = manifest["version"]
        self.connection.execute(
            "DELETE FROM file_references WHERE job_id=? AND version=?", (job_id, version)
        )
        rows = []
        for logical_path, info in manifest["files"].items():
            rows.append((
                job_id, version, logical_path, info["sha256"], int(info["size"]),
                int(info.get("mtime_ns", 0)), info.get("mode"),
            ))
        self.connection.executemany(
            """INSERT INTO file_references
               (job_id,version,logical_path,sha256,size,mtime_ns,mode)
               VALUES(?,?,?,?,?,?,?)""",
            rows,
        )

    def reference_count(self, sha256: str) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM file_references WHERE sha256=?", (sha256,)
        ).fetchone()
        return int(row[0])


def _manifest_object_root(dataset_root: Path, manifest: dict) -> Path:
    relative = manifest.get("object_store_relpath")
    if not relative:
        # Schema-1 backups created before the shared repository feature.
        return dataset_root
    candidate_path = Path(relative)
    if candidate_path.is_absolute():
        raise BackupError("manifest contains an absolute object-store path")
    candidate = (dataset_root / candidate_path).resolve(strict=False)
    marker = candidate / _REPOSITORY_MARKER
    if marker.is_symlink() or not marker.is_file():
        raise BackupError("manifest shared object repository is unavailable")
    _ensure_repository(candidate)
    return candidate


def _history_versions(dataset_root: Path):
    versions_dir = dataset_root / "Versions"
    if not versions_dir.is_dir():
        return []
    return sorted(
        (path for path in versions_dir.glob("V[0-9]*") if path.is_dir()),
        key=lambda path: int(path.name[1:]),
    )


def _register_backup_set(repository_root: Path, dataset_root: Path, job_id: str):
    """Persist a portable registry so SQLite can be rebuilt from manifests."""
    registry_path = repository_root / "backup-sets.json"
    if registry_path.is_symlink():
        raise BackupError("backup-set registry must not be a symbolic link")
    if registry_path.exists():
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BackupError("backup-set registry is corrupt") from exc
    else:
        registry = {"schema": 1, "sets": []}
    if registry.get("schema") != 1 or not isinstance(registry.get("sets"), list):
        raise BackupError("backup-set registry has an unsupported format")
    relative = os.path.relpath(dataset_root.resolve(), repository_root.resolve())
    record = {"job_id": job_id, "dataset_relpath": relative}
    registry["sets"] = [
        item for item in registry["sets"]
        if not (item.get("job_id") == job_id and item.get("dataset_relpath") == relative)
    ]
    registry["sets"].append(record)
    fd, temporary = tempfile.mkstemp(prefix=".backup-sets-", dir=repository_root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(registry, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, registry_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _import_legacy_history(dataset_root: Path, repository_root: Path, index: ContentIndex):
    """Import objects referenced by old per-job manifests into the shared store.

    Old snapshots and their local Objects directories are retained. Importing
    only copies each unique historical object once into the shared repository;
    manifests are never rewritten or removed.
    """
    imported = set()
    for version_dir in _history_versions(dataset_root):
        manifest_path = version_dir / "manifest.json"
        if not manifest_path.is_file():
            raise BackupError(f"backup manifest is missing: {manifest_path}")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BackupError(f"cannot read historical manifest: {manifest_path}") from exc
        old_object_root = _manifest_object_root(dataset_root, manifest)
        for logical_path, info in manifest.get("files", {}).items():
            sha = info.get("sha256")
            size = int(info.get("size", -1))
            if not isinstance(sha, str) or not _HASH_RE.fullmatch(sha) or size < 0:
                raise BackupError(f"invalid historical manifest entry: {logical_path}")
            target = _object_path(repository_root, sha)
            if target.exists():
                if not index.object_is_valid(sha, size):
                    raise BackupError(f"shared repository object is corrupt: {sha}")
            elif sha not in imported:
                source = _object_path(old_object_root, sha)
                if not source.is_file() or source.is_symlink():
                    # Keep the manifest; the object will be fetched again only
                    # if it is present in a future source inventory.
                    continue
                if source.stat().st_size != size or digest(source) != sha:
                    raise BackupError(f"historical object is missing or corrupt: {source}")
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    # Existing backup sets and the shared repository live on
                    # the same selected filesystem. Prefer a hard link so
                    # repository migration does not duplicate hundreds of GB.
                    os.link(source, target)
                except OSError:
                    temporary = target.parent / f".import-{os.getpid()}-{uuid.uuid4().hex}"
                    try:
                        shutil.copyfile(source, temporary)
                        if digest(temporary) != sha:
                            raise BackupError(f"historical object import verification failed: {sha}")
                        os.chmod(temporary, 0o444)
                        os.replace(temporary, target)
                    finally:
                        temporary.unlink(missing_ok=True)
                if digest(target) != sha:
                    target.unlink(missing_ok=True)
                    raise BackupError(f"historical object import verification failed: {sha}")
                os.chmod(target, 0o444)
                index.record_object(sha, size, target)
                imported.add(sha)
            index.register_manifest(manifest.get("job_id", "legacy"), manifest)
    index.connection.commit()


def _find_legacy_object(legacy_roots, sha256: str, size: int):
    for legacy_root in legacy_roots:
        candidate = _object_path(Path(legacy_root), sha256)
        if candidate.is_file() and not candidate.is_symlink():
            if candidate.stat().st_size == size and digest(candidate) == sha256:
                return candidate
    return None


def _validate_inventory(inventory: dict):
    if not isinstance(inventory, dict):
        raise BackupError("inventory must be a mapping")
    files = inventory.get("files")
    directories = inventory.get("directories")
    if not isinstance(files, dict) or not isinstance(directories, list):
        raise BackupError("inventory must contain file and directory lists")
    checked_files = {}
    for logical_path, info in files.items():
        safe_rel(logical_path)
        if not isinstance(info, dict):
            raise BackupError(f"invalid inventory entry: {logical_path}")
        sha = info.get("sha256")
        size = info.get("size")
        mtime_ns = info.get("mtime_ns", 0)
        mode = info.get("mode", 0o644)
        if not isinstance(sha, str) or not _HASH_RE.fullmatch(sha):
            raise BackupError(f"invalid SHA-256 for {logical_path}")
        if not isinstance(size, int) or size < 0:
            raise BackupError(f"invalid size for {logical_path}")
        if not isinstance(mtime_ns, int) or mtime_ns < 0:
            raise BackupError(f"invalid modification time for {logical_path}")
        if not isinstance(mode, int) or mode < 0 or mode > 0o7777:
            raise BackupError(f"invalid file mode for {logical_path}")
        checked_files[logical_path] = {
            "sha256": sha, "size": size, "mtime_ns": mtime_ns, "mode": mode,
        }
    checked_directories = sorted({str(safe_rel(path)) for path in directories})
    return {"files": checked_files, "directories": checked_directories}


def _remove_path(path: Path):
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _write_latest(dataset_root: Path, repository_root: Path, manifest: dict):
    latest = dataset_root / "Latest"
    if latest.is_symlink():
        raise BackupError("Latest must not be a symbolic link")
    if latest.exists() and not latest.is_dir():
        raise BackupError("Latest exists but is not a directory")
    new_latest = dataset_root / f".Latest-new-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    old_latest = dataset_root / f".Latest-old-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    _remove_path(new_latest)
    new_latest.mkdir(parents=True)
    for directory in manifest["directories"]:
        (new_latest / Path(*safe_rel(directory).parts)).mkdir(parents=True, exist_ok=True)
    for logical_path, info in manifest["files"].items():
        destination = new_latest / Path(*safe_rel(logical_path).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        source = _object_path(repository_root, info["sha256"])
        try:
            # Objects are immutable and read-only. Hard links keep Latest as a
            # convenient browseable view without storing another content copy.
            os.link(source, destination)
        except OSError:
            shutil.copyfile(source, destination)
            os.chmod(destination, 0o444)
    if latest.exists():
        os.replace(latest, old_latest)
    os.replace(new_latest, latest)
    _remove_path(old_latest)


def _commit_inventory(
    sources, dataset_root, job_id, inventory, *, repository_root=None,
    fetch_file=None, legacy_object_roots=(), staging_parent=None,
    remote_sources=False,
):
    if remote_sources:
        if dataset_root.is_symlink():
            raise BackupError("backup destination must not be a symlink")
        dataset_root = dataset_root.resolve()
        repository_root = Path(repository_root).expanduser() if repository_root is not None else dataset_root
        if repository_root.is_symlink():
            raise BackupError("object repository must not be a symlink")
        repository_root = repository_root.resolve()
        if dataset_root != repository_root and _paths_overlap(dataset_root, repository_root):
            raise BackupError("backup set directory and shared repository must not overlap")
        normalized = []
        aliases = set()
        for alias, remote_path in sources:
            if not isinstance(alias, str) or not alias or "/" in alias or alias in (".", "..") or alias in aliases:
                raise BackupError("invalid or duplicate remote source alias")
            aliases.add(alias)
            if not isinstance(remote_path, str) or not remote_path.startswith("/") or ".." in PurePosixPath(remote_path).parts:
                raise BackupError(f"unsafe remote source path: {remote_path!r}")
            normalized.append((alias, remote_path))
        if not normalized:
            raise BackupError("at least one remote source is required")
    else:
        normalized, dataset_root, repository_root = _validate_backup_paths(
            sources, dataset_root, repository_root
        )
    snapshot = _validate_inventory(inventory)
    dataset_root.mkdir(parents=True, exist_ok=True)
    repository_root.mkdir(parents=True, exist_ok=True)

    with lock(repository_root):
        repository_id = _ensure_repository(repository_root)
        index = ContentIndex(repository_root)
        try:
            _register_backup_set(repository_root, dataset_root, job_id)
            _import_legacy_history(dataset_root, repository_root, index)
            versions = _history_versions(dataset_root)
            previous = None
            if versions:
                previous = json.loads((versions[-1] / "manifest.json").read_text(encoding="utf-8"))

            # A no-change snapshot is reusable only when it already points at
            # this repository. The first run after migration creates one new
            # manifest in the shared repository, without re-pulling history.
            repository_relative = os.path.relpath(repository_root, dataset_root)
            source_records = [{"name": name, "path": str(path)} for name, path in normalized]
            same_repository = bool(previous) and previous.get("object_store_relpath") == repository_relative
            if (
                previous
                and same_repository
                and previous.get("sources") == source_records
                and previous.get("files") == snapshot["files"]
                and previous.get("directories") == snapshot["directories"]
            ):
                # Do not call a snapshot unchanged if one of its immutable
                # objects has disappeared or failed the repository index check.
                unique_entries = {
                    (info["sha256"], int(info["size"]))
                    for info in previous.get("files", {}).values()
                }
                objects_present = all(
                    index.object_is_valid(sha, size)
                    for sha, size in unique_entries
                )
                if objects_present:
                    index.register_manifest(job_id, previous)
                    index.connection.commit()
                    if not (dataset_root / "Latest").is_dir():
                        _write_latest(dataset_root, repository_root, previous)
                    return previous["version"]

            old_refs = previous.get("files", {}) if previous else {}
            version_number = max([int(path.name[1:]) for path in versions] or [0]) + 1
            version_name = f"V{version_number:06d}"
            versions_dir = dataset_root / "Versions"
            versions_dir.mkdir(exist_ok=True)
            manifest_stage = Path(tempfile.mkdtemp(prefix=".building-", dir=versions_dir))

            staged_root = None
            if staging_parent is not None:
                staging_parent = Path(staging_parent)
                if staging_parent.is_symlink() or not staging_parent.is_dir():
                    raise BackupError("staging parent is unavailable or unsafe")
                staged_root = Path(tempfile.mkdtemp(prefix="inventory-", dir=staging_parent))

            try:
                legacy_roots = [Path(path) for path in legacy_object_roots]
                if dataset_root not in legacy_roots:
                    legacy_roots.append(dataset_root)
                object_count = 0
                transferred_count = 0
                reused_count = 0

                for logical_path, info in snapshot["files"].items():
                    target = _object_path(repository_root, info["sha256"])
                    if index.object_is_valid(info["sha256"], info["size"]):
                        reused_count += 1
                        continue

                    # A historical per-job object can seed the shared repository
                    # before any device transfer is attempted.
                    legacy = _find_legacy_object(legacy_roots, info["sha256"], info["size"])
                    temporary = None
                    try:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if legacy is not None:
                            fd, name = tempfile.mkstemp(prefix=".legacy-", dir=target.parent)
                            os.close(fd)
                            temporary = Path(name)
                            shutil.copyfile(legacy, temporary)
                        else:
                            if fetch_file is None:
                                alias, relative = logical_path.split("/", 1)
                                source_map = dict(normalized)
                                source_file = source_map[alias] / Path(*safe_rel(relative).parts)
                                fd, name = tempfile.mkstemp(prefix=".object-", dir=target.parent)
                                os.close(fd)
                                temporary = Path(name)
                                shutil.copyfile(source_file, temporary)
                            else:
                                if staged_root is None:
                                    raise BackupError("incremental transfer requires a safe staging directory")
                                fd, name = tempfile.mkstemp(prefix=".download-", dir=staged_root)
                                os.close(fd)
                                temporary = Path(name)
                                fetch_file(logical_path, info, temporary)
                                transferred_count += 1

                        if temporary.stat().st_size != info["size"] or digest(temporary) != info["sha256"]:
                            raise BackupError(f"transferred content failed SHA-256 verification: {logical_path}")
                        os.chmod(temporary, 0o444)
                        os.replace(temporary, target)
                        temporary = None
                        index.record_object(info["sha256"], info["size"], target)
                        object_count += 1
                    finally:
                        if temporary is not None:
                            temporary.unlink(missing_ok=True)

                manifest = {
                    "schema": 2,
                    "job_id": job_id,
                    "version": version_name,
                    "created_utc": datetime.now(timezone.utc).isoformat(),
                    "sources": source_records,
                    "repository_id": repository_id,
                    "object_store_relpath": repository_relative,
                    **snapshot,
                    "file_count": len(snapshot["files"]),
                    "total_bytes": sum(info["size"] for info in snapshot["files"].values()),
                    "transfer_summary": {
                        "objects_added": object_count,
                        "files_transferred": transferred_count,
                        "file_references_reused": reused_count,
                    },
                }
                manifest_path = manifest_stage / "manifest.json"
                with manifest_path.open("w", encoding="utf-8") as stream:
                    json.dump(manifest, stream, indent=2, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                final_version = versions_dir / version_name
                os.replace(manifest_stage, final_version)
                index.register_manifest(job_id, manifest)
                index.connection.commit()
                _write_latest(dataset_root, repository_root, manifest)
                print(
                    f"[INDEX] {len(snapshot['files'])} files scanned; "
                    f"{transferred_count} transferred; {reused_count} content references reused; "
                    f"{object_count} new objects created.",
                    flush=True,
                )
                return version_name
            except Exception:
                shutil.rmtree(manifest_stage, ignore_errors=True)
                raise
            finally:
                if staged_root is not None:
                    shutil.rmtree(staged_root, ignore_errors=True)
        finally:
            index.close()


def backup(sources, root, job_id, *, object_root=None):
    """Back up local folders through the shared content-addressed engine."""
    normalized, dataset_root, repository_root = _validate_backup_paths(sources, root, object_root)
    inventory = scan(normalized)
    return _commit_inventory(
        normalized, dataset_root, job_id, inventory,
        repository_root=repository_root, legacy_object_roots=(dataset_root,),
    )


def backup_inventory(
    sources, root, job_id, inventory, fetch_file, *, object_root=None,
    staging_parent=None, legacy_object_roots=(), remote_sources=True,
):
    """Commit a pre-scanned inventory and fetch only content objects not stored.

    ``fetch_file(logical_path, metadata, local_temporary_path)`` is called only
    when the SHA-256 object is absent from the shared repository and all legacy
    object roots. Providers can therefore scan remote files without transferring
    unchanged content.
    """
    return _commit_inventory(
        sources, root, job_id, inventory, repository_root=object_root,
        fetch_file=fetch_file, staging_parent=staging_parent,
        legacy_object_roots=legacy_object_roots, remote_sources=remote_sources,
    )


def rebuild_index(repository_root):
    """Atomically rebuild the SQLite lookup index from registered manifests.

    The manifest/object store remains authoritative. A complete replacement
    index is built beside the live database and is promoted only after every
    registered manifest and referenced object has been validated. A failed
    rebuild leaves the previous database untouched.
    """
    repository_root = Path(repository_root).expanduser().resolve(strict=True)
    marker = repository_root / _REPOSITORY_MARKER
    if not marker.is_file() or marker.is_symlink():
        raise BackupError("repository marker not found; this is not a Universal Backup repository")
    registry_path = repository_root / "backup-sets.json"
    if not registry_path.is_file() or registry_path.is_symlink():
        raise BackupError("backup-set registry not found; no manifests are registered")
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupError("backup-set registry is corrupt") from exc
    if registry.get("schema") != 1 or not isinstance(registry.get("sets"), list):
        raise BackupError("backup-set registry has an unsupported format")

    with lock(repository_root):
        database = repository_root / _INDEX_NAME
        temporary_database = repository_root / f".{_INDEX_NAME}.rebuild-{uuid.uuid4().hex}.sqlite3"
        previous_database = repository_root / f"{_INDEX_NAME}.previous-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        index = None
        versions_seen = 0
        references_seen = 0
        objects_seen = set()
        try:
            index = ContentIndex(repository_root, database_path=temporary_database)
            for item in registry["sets"]:
                if not isinstance(item, dict):
                    raise BackupError("backup-set registry contains an invalid record")
                relative_value = item.get("dataset_relpath")
                if not isinstance(relative_value, str) or not relative_value:
                    raise BackupError("backup-set registry contains an invalid dataset path")
                relative = Path(relative_value)
                if relative.is_absolute():
                    raise BackupError("backup-set registry contains an absolute path")
                dataset_root = (repository_root / relative).resolve(strict=True)
                if not dataset_root.is_dir():
                    raise BackupError(f"registered backup set is unavailable: {dataset_root}")
                job_id = str(item.get("job_id") or "legacy")
                for version_dir in _history_versions(dataset_root):
                    manifest_path = version_dir / "manifest.json"
                    try:
                        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        raise BackupError(f"cannot rebuild index; invalid manifest: {manifest_path}") from exc
                    if manifest.get("version") != version_dir.name:
                        raise BackupError(f"cannot rebuild index; manifest version mismatch: {manifest_path}")
                    if not isinstance(manifest.get("files"), dict):
                        raise BackupError(f"cannot rebuild index; invalid file map: {manifest_path}")
                    object_source_root = _manifest_object_root(dataset_root, manifest)
                    for logical_path, info in manifest.get("files", {}).items():
                        safe_rel(logical_path)
                        if not isinstance(info, dict):
                            raise BackupError(f"cannot rebuild index; invalid file entry: {logical_path}")
                        sha = info.get("sha256")
                        size = int(info.get("size", -1))
                        if not isinstance(sha, str) or not _HASH_RE.fullmatch(sha) or size < 0:
                            raise BackupError(f"cannot rebuild index; invalid object metadata: {logical_path}")
                        object_target = _object_path(repository_root, sha)
                        if object_target.is_symlink():
                            raise BackupError(f"cannot rebuild index; object path is a symbolic link: {sha}")
                        if not object_target.exists():
                            old_object = _object_path(object_source_root, sha)
                            if not old_object.is_file() or old_object.is_symlink() or old_object.stat().st_size != size or digest(old_object) != sha:
                                raise BackupError(f"cannot rebuild index; object missing/corrupt: {logical_path}")
                            object_target.parent.mkdir(parents=True, exist_ok=True)
                            try:
                                os.link(old_object, object_target)
                            except OSError:
                                temporary_object = object_target.parent / f".rebuild-{uuid.uuid4().hex}"
                                try:
                                    shutil.copyfile(old_object, temporary_object)
                                    if temporary_object.stat().st_size != size or digest(temporary_object) != sha:
                                        raise BackupError(f"object verification failed during index rebuild: {sha}")
                                    os.chmod(temporary_object, 0o444)
                                    os.replace(temporary_object, object_target)
                                finally:
                                    temporary_object.unlink(missing_ok=True)
                        if not index.object_is_valid(sha, size):
                            raise BackupError(f"shared object is corrupt during index rebuild: {sha}")
                        objects_seen.add(sha)
                        references_seen += 1
                    index.register_manifest(str(manifest.get("job_id") or job_id), manifest)
                    versions_seen += 1

            index.connection.commit()
            # Flush the temporary database and switch it out of WAL mode so a
            # single atomic rename promotes a self-contained SQLite file.
            index.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            index.connection.execute("PRAGMA journal_mode=DELETE")
            index.connection.commit()
            index.close()
            index = None

            # Keep the previous index for manual recovery. Move sidecars with
            # it only after the temporary replacement is completely ready.
            moved_previous = []
            if database.exists():
                os.replace(database, previous_database)
                moved_previous.append((previous_database, database))
            for suffix in ("-wal", "-shm"):
                live_sidecar = repository_root / f"{_INDEX_NAME}{suffix}"
                if live_sidecar.exists():
                    backup_sidecar = Path(str(previous_database) + suffix)
                    os.replace(live_sidecar, backup_sidecar)
                    moved_previous.append((backup_sidecar, live_sidecar))
            try:
                os.replace(temporary_database, database)
                directory_fd = os.open(repository_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except Exception:
                database.unlink(missing_ok=True)
                for saved, original in reversed(moved_previous):
                    if saved.exists():
                        os.replace(saved, original)
                raise
        except Exception:
            if index is not None:
                try:
                    index.close()
                except Exception:
                    pass
            temporary_database.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(str(temporary_database) + suffix).unlink(missing_ok=True)
            raise

    return {"backup_sets": len(registry["sets"]), "versions": versions_seen,
            "file_references": references_seen, "unique_objects": len(objects_seen)}


def _resolve_for_manifest(dataset_root: Path, manifest: dict, explicit=None) -> Path:
    if explicit is not None:
        candidate = Path(explicit).expanduser().resolve(strict=False)
        return candidate
    if manifest.get("object_store_relpath"):
        return _manifest_object_root(dataset_root, manifest)
    return dataset_root


def verify(root, *, object_root=None):
    dataset_root = Path(root)
    versions = _history_versions(dataset_root)
    if not versions:
        raise BackupError("no backup versions")
    count = 0
    unique_objects = set()
    for version_dir in versions:
        manifest_path = version_dir / "manifest.json"
        if not manifest_path.is_file():
            raise BackupError(f"backup manifest is missing: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("version") != version_dir.name:
            raise BackupError("manifest version mismatch")
        repository_root = _resolve_for_manifest(dataset_root, manifest, object_root)
        for logical_path, info in manifest.get("files", {}).items():
            target = _object_path(repository_root, info["sha256"])
            if not target.is_file() or target.is_symlink() or target.stat().st_size != info["size"] or digest(target) != info["sha256"]:
                raise BackupError(f"missing/corrupt object for {logical_path}: {target}")
            unique_objects.add(info["sha256"])
            count += 1
    return {"versions": len(versions), "objects_checked": count, "unique_objects": len(unique_objects)}


def restore(root, version, destination, *, object_root=None):
    dataset_root = Path(root)
    target_root = Path(destination)
    if target_root.exists():
        raise BackupError("restore destination exists; refusing overwrite")
    manifest_path = dataset_root / "Versions" / version / "manifest.json"
    if not manifest_path.is_file():
        raise BackupError("version not found")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    repository_root = _resolve_for_manifest(dataset_root, manifest, object_root)
    stage = target_root.parent / f".{target_root.name}.restore-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    if stage.exists():
        raise BackupError("restore staging path exists")
    stage.mkdir(parents=True)
    try:
        for directory in manifest.get("directories", []):
            (stage / Path(*safe_rel(directory).parts)).mkdir(parents=True, exist_ok=True)
        for logical_path, info in manifest["files"].items():
            relative = safe_rel(logical_path)
            destination_file = stage / Path(*relative.parts)
            destination_file.parent.mkdir(parents=True, exist_ok=True)
            source_object = _object_path(repository_root, info["sha256"])
            if not source_object.is_file() or digest(source_object) != info["sha256"]:
                raise BackupError(f"restore source object is missing or corrupt: {logical_path}")
            shutil.copyfile(source_object, destination_file)
            if digest(destination_file) != info["sha256"]:
                raise BackupError(f"restore verification failed: {logical_path}")
            if "mode" in info:
                os.chmod(destination_file, int(info["mode"]) & 0o777)
            if "mtime_ns" in info:
                os.utime(destination_file, ns=(info["mtime_ns"], info["mtime_ns"]))
        target_root.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, target_root)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
