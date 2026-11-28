"""ADB shared-storage staging for Android backup sources."""
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import tempfile
from threading import Thread


class AdbError(RuntimeError):
    """Raised when an Android source cannot be safely staged."""


class AdbInventoryUnsupported(AdbError):
    """Raised when the device lacks commands needed for remote hashing."""




ANDROID_SHARED_ROOT = "/storage/emulated/0"


def _validate_serial(serial: str) -> str:
    value = str(serial or "")
    if not value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise AdbError("An online Android device must be selected.")
    if any(ch in value for ch in ("'", '"', "`", "$", ";", "&", "|", "<", ">")):
        raise AdbError("The Android device ID contains unsupported characters.")
    return value


def _normalise_remote_path(value: str, root: str = ANDROID_SHARED_ROOT) -> str:
    raw = str(value or "")
    if not raw.startswith("/") or "\x00" in raw:
        raise AdbError("Android folder paths must be absolute paths.")
    if any(ord(ch) < 32 for ch in raw):
        raise AdbError("Android folder paths cannot contain control characters.")
    path = PurePosixPath(raw)
    if ".." in path.parts:
        raise AdbError("Android folder paths cannot contain '..'.")
    clean = "/" + "/".join(part for part in path.parts if part not in ("/", "", "."))
    clean = clean or "/"
    root_path = PurePosixPath(root)
    candidate = PurePosixPath(clean)
    if candidate != root_path and root_path not in candidate.parents:
        raise AdbError(f"Android browsing is restricted to shared storage: {root}")
    return clean


def validate_android_source_paths(paths, root: str = ANDROID_SHARED_ROOT) -> list[str]:
    """Validate Android source paths and reject duplicates/parent-child overlap."""
    resolved = []
    for raw in paths:
        path = _normalise_remote_path(raw, root=root)
        candidate = PurePosixPath(path)
        for previous in resolved:
            other = PurePosixPath(previous)
            if candidate == other or candidate in other.parents or other in candidate.parents:
                raise AdbError(
                    "Android source folders overlap. Choose either a parent folder "
                    "or its subfolder, not both."
                )
        resolved.append(path)
    if not resolved:
        raise AdbError("Select at least one Android folder.")
    return resolved


def make_android_entries(paths) -> list[dict[str, str]]:
    """Build unique local aliases for validated Android remote paths."""
    normalized = validate_android_source_paths(paths)
    entries = []
    used = set()
    for path in normalized:
        base = PurePosixPath(path).name or "shared-storage"
        alias = base
        counter = 2
        while alias in used:
            alias = f"{base}-{counter}"
            counter += 1
        used.add(alias)
        entries.append({"name": alias, "path": path})
    return entries


def list_adb_directories(serial: str, remote_path: str, *, runner=subprocess.run,
                         timeout: int = 30, root: str = ANDROID_SHARED_ROOT) -> list[str]:
    """List immediate directories in an Android shared-storage folder."""
    device_id = _validate_serial(serial)
    path = _normalise_remote_path(remote_path, root=root)
    if not shutil.which("adb"):
        raise AdbError("ADB is not installed. Install Android platform-tools first.")

    command = f"ls -1Ap {shlex.quote(path)}"
    try:
        result = runner(
            ["adb", "-s", device_id, "shell", command],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdbError(f"Could not query the Android device: {exc}") from exc

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "ADB could not list this folder.").strip()
        raise AdbError(detail)

    directories = []
    for line in (result.stdout or "").splitlines():
        item = line.rstrip("\r")
        if not item.endswith("/"):
            continue
        name = item[:-1]
        if not name or name in (".", "..") or "/" in name or any(ord(ch) < 32 for ch in name):
            continue
        directories.append(str(PurePosixPath(path) / name))
    return sorted(set(directories), key=lambda item: PurePosixPath(item).name.casefold())


def _validate_source_entry(entry):
    if not isinstance(entry, dict):
        raise AdbError("invalid Android source entry")

    name = entry.get("name")
    remote = entry.get("path")
    if not isinstance(name, str) or not name.strip():
        raise AdbError("Android source entry needs a folder name")
    if name in (".", "..") or "/" in name or "\\" in name or any(ord(ch) < 32 for ch in name):
        raise AdbError(f"unsafe Android source name: {name!r}")
    if not isinstance(remote, str) or not remote.startswith("/"):
        raise AdbError(f"unsafe Android path: {remote!r}")
    if "\x00" in remote or "\n" in remote or "\r" in remote or ".." in Path(remote).parts:
        raise AdbError(f"unsafe Android path: {remote!r}")
    return name, remote


def _validate_staging_parent(staging_parent):
    """Require an existing, real directory supplied by the destination manager."""
    parent = Path(staging_parent).expanduser()
    if not parent.is_absolute():
        raise AdbError("Android staging directory must be an absolute path")

    current = Path(parent.anchor)
    for part in parent.parts[1:]:
        current = current / part
        if current.is_symlink():
            raise AdbError(f"Android staging path contains a symbolic link: {current}")

    if not parent.exists() or not parent.is_dir():
        raise AdbError(f"Android staging directory is unavailable: {parent}")
    try:
        resolved = parent.resolve(strict=True)
    except OSError as exc:
        raise AdbError("cannot resolve Android staging directory") from exc
    if resolved != parent:
        raise AdbError("Android staging directory must not resolve through an alias")
    return resolved


_ANDROID_PENDING_FILENAME = re.compile(r"^\.pending-\d+-.+$")


def _remove_android_pending_files(directory: Path, source_name: str) -> int:
    """Remove Android MediaStore files that are still marked as pending.

    Android MediaProvider materializes IS_PENDING items on disk with names
    shaped like ``.pending-<expiry>-<display-name>``. These files are not yet
    published media and may still be incomplete, so they must not enter a
    backup snapshot. Only regular files matching that exact naming convention
    are removed; unrelated hidden files and trashed files are preserved.
    """
    removed = 0
    for candidate in directory.rglob("*"):
        if (
            candidate.is_file()
            and not candidate.is_symlink()
            and _ANDROID_PENDING_FILENAME.fullmatch(candidate.name)
        ):
            candidate.unlink()
            removed += 1
    if removed:
        print(
            f"[ADB] {source_name}: skipped {removed} Android MediaStore "
            "pending file(s)",
            flush=True,
        )
    return removed



def _read_pull_output(process, label):
    """Drain ADB progress concurrently so the caller can enforce a timeout."""
    output = []

    def reader():
        pending = []
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        while True:
            char = stream.read(1)
            if char == "":
                break
            if char in ("\r", "\n"):
                line = "".join(pending).strip()
                pending.clear()
                if line:
                    output.append(line)
                    print(f"[ADB] {label}: {line}", flush=True)
            else:
                pending.append(char)
        line = "".join(pending).strip()
        if line:
            output.append(line)
            print(f"[ADB] {label}: {line}", flush=True)

    thread = Thread(target=reader, name="universal-backup-adb-progress", daemon=True)
    thread.start()
    return thread, output


def _wait_for_pull(process, thread, timeout, command):
    """Wait for ADB while a reader thread drains its pipe; enforce timeout."""
    try:
        if timeout is None:
            returncode = process.wait()
        else:
            try:
                returncode = process.wait(timeout=timeout)
            except TypeError:
                # Keep compatibility with lightweight process doubles used by
                # integrations/tests; real Popen.wait always accepts timeout.
                returncode = process.wait()
    except subprocess.TimeoutExpired as exc:
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        thread.join(timeout=2)
        raise AdbError(f"ADB transfer timed out after {timeout} seconds: {command[-2]}") from exc
    except BaseException:
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        thread.join(timeout=2)
        raise
    thread.join(timeout=5)
    if thread.is_alive():
        try:
            process.stdout.close()
        except Exception:
            pass
        thread.join(timeout=1)
    return returncode


def stage_adb_sources(serial, entries, *, staging_parent, timeout=3600):
    """Pull Android folders into a unique workspace below staging_parent.

    staging_parent is deliberately mandatory: callers must choose a validated
    location on the selected backup filesystem rather than falling back to
    the system's often memory-backed /tmp filesystem.
    """
    if not shutil.which("adb"):
        raise AdbError("adb executable not found")
    if not isinstance(serial, str) or not serial.strip():
        raise AdbError("Android device serial is required")
    if not isinstance(entries, list) or not entries:
        raise AdbError("at least one Android source folder is required")

    parent = _validate_staging_parent(staging_parent)
    validated_entries = []
    seen_names = set()
    for entry in entries:
        name, remote = _validate_source_entry(entry)
        if name in seen_names:
            raise AdbError(f"duplicate Android source name: {name}")
        seen_names.add(name)
        validated_entries.append((name, remote))

    root = Path(tempfile.mkdtemp(prefix="transfer-", dir=parent))
    out = []
    try:
        for name, remote in validated_entries:
            local = root / name
            command = ["adb", "-s", serial, "pull", "-a", "-p", remote, str(local)]
            try:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
            except OSError as exc:
                raise AdbError(f"cannot start adb pull for {remote}: {exc}") from exc

            reader, output = _read_pull_output(process, f"{name} ({remote})")
            returncode = _wait_for_pull(process, reader, timeout, command)

            if returncode:
                raise AdbError(output[-1] if output else f"adb pull failed: {remote}")
            if not local.is_dir():
                raise AdbError(f"expected directory was not pulled: {remote}")
            _remove_android_pending_files(local, name)
            out.append((name, local))
        return root, out
    except BaseException:
        # Also clean up on Ctrl+C / worker interruption, not only ordinary errors.
        shutil.rmtree(root, ignore_errors=True)
        raise


def scan_adb_sources(serial, entries, *, runner=subprocess.run, timeout=900):
    """Inventory Android shared-storage folders without downloading file data.

    The device computes SHA-256 locally. Only a compact metadata inventory is
    returned over ADB. Pending MediaStore files are excluded. Newline/tab
    filenames and symbolic links are rejected rather than misrepresented.
    """
    device_id = _validate_serial(serial)
    if not shutil.which("adb"):
        raise AdbError("ADB is not installed. Install Android platform-tools first.")
    if not isinstance(entries, list) or not entries:
        raise AdbError("at least one Android source folder is required")

    validated = []
    aliases = set()
    for entry in entries:
        name, raw_path = _validate_source_entry(entry)
        remote = _normalise_remote_path(raw_path)
        if name in aliases:
            raise AdbError(f"duplicate Android source name: {name}")
        aliases.add(name)
        validated.append((name, remote))

    files = {}
    directories = []
    pending_count = 0
    for alias, remote in validated:
        script = r'''root=__UB_REMOTE__
[ -d "$root" ] || { echo "ERROR: source directory is unavailable" >&2; exit 20; }
list_file=$(mktemp) || { echo "ERROR: cannot create inventory list" >&2; exit 21; }
trap 'rm -f "$list_file"' 0
find "$root" -print > "$list_file" || { echo "ERROR: find failed" >&2; exit 22; }
while IFS= read -r path; do
    [ "$path" = "$root" ] && continue
    relative=${path#"$root"/}
    if [ -L "$path" ]; then
        echo "ERROR: symbolic links are unsupported" >&2
        exit 26
    elif [ -d "$path" ]; then
        printf 'D\t%s\n' "$relative"
    elif [ -f "$path" ]; then
        base=${path##*/}
        case "$base" in .pending-[0-9]*-*) printf 'P\n'; continue;; esac
        before=$(stat -c '%s:%Y:%a' "$path" 2>/dev/null) || { echo "ERROR: stat failed" >&2; exit 23; }
        hash_line=$(sha256sum "$path" 2>/dev/null) || { echo "ERROR: sha256sum failed" >&2; exit 24; }
        sha=${hash_line%% *}
        after=$(stat -c '%s:%Y:%a' "$path" 2>/dev/null) || { echo "ERROR: final stat failed" >&2; exit 25; }
        [ "$before" = "$after" ] || { echo "ERROR: source changed during scan" >&2; exit 27; }
        size=${before%%:*}
        remainder=${before#*:}
        mtime=${remainder%%:*}
        mode=${remainder#*:}
        printf 'F\t%s\t%s\t%s\t%s\t%s\n' "$sha" "$size" "$mtime" "$mode" "$relative"
    fi
done < "$list_file"'''.replace("__UB_REMOTE__", shlex.quote(remote))
        try:
            result = runner(
                ["adb", "-s", device_id, "shell", script],
                capture_output=True, text=True, check=False, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AdbError(f"could not scan Android source {remote}: {exc}") from exc
        if result.returncode != 0:
            detail = "\n".join(x for x in (result.stderr, result.stdout) if x).strip()
            lower_detail = detail.casefold()
            missing_inventory_tool = any(
                tool in lower_detail for tool in ("sha256sum", "stat", "find", "mktemp")
            ) and any(
                marker in lower_detail
                for marker in ("not found", "inaccessible", "unknown command", "command not found")
            )
            if missing_inventory_tool:
                raise AdbInventoryUnsupported(
                    "this Android device lacks stat/sha256sum needed for incremental scanning"
                )
            raise AdbError(f"Android inventory scan failed for {remote}: {detail or 'unknown ADB error'}")

        alias_pending = 0
        for line in (result.stdout or "").splitlines():
            fields = line.split("\t")
            if not fields or fields[0] == "":
                continue
            if fields[0] == "P" and len(fields) == 1:
                alias_pending += 1
                continue
            if fields[0] == "D" and len(fields) == 2:
                relative = fields[1]
                safe_path = PurePosixPath(relative)
                if safe_path.is_absolute() or ".." in safe_path.parts or not relative:
                    raise AdbError(f"unsafe Android directory path returned by device: {relative!r}")
                if any(ord(char) < 32 for char in relative):
                    raise AdbError("Android directory names containing control characters are unsupported")
                directories.append(f"{alias}/{relative}")
                continue
            if fields[0] == "F" and len(fields) == 6:
                _, sha, size_text, mtime_text, mode_text, relative = fields
                if not re.fullmatch(r"[0-9a-f]{64}", sha):
                    raise AdbError(f"invalid Android SHA-256 returned for {relative!r}")
                safe_path = PurePosixPath(relative)
                if safe_path.is_absolute() or ".." in safe_path.parts or not relative:
                    raise AdbError(f"unsafe Android file path returned by device: {relative!r}")
                if any(ord(char) < 32 for char in relative):
                    raise AdbError("Android filenames containing control characters are unsupported")
                try:
                    size = int(size_text)
                    mtime_ns = int(mtime_text) * 1_000_000_000
                    mode = int(mode_text, 8)
                except ValueError as exc:
                    raise AdbError(f"invalid Android metadata returned for {relative!r}") from exc
                if size < 0 or mtime_ns < 0 or mode < 0 or mode > 0o7777:
                    raise AdbError(f"invalid Android metadata returned for {relative!r}")
                key = f"{alias}/{relative}"
                if key in files:
                    raise AdbError(f"duplicate Android inventory path: {key}")
                files[key] = {
                    "sha256": sha,
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "mode": mode,
                }
                continue
            raise AdbError(f"unrecognised Android inventory record: {line[:160]!r}")
        if alias_pending:
            pending_count += alias_pending
            print(f"[ADB] {alias}: skipped {alias_pending} Android MediaStore pending file(s)", flush=True)

    return {"files": files, "directories": sorted(set(directories)), "pending_skipped": pending_count}


def pull_adb_file(serial, remote_path, local_path, *, timeout=3600):
    """Pull one inventory-selected Android file to a caller-owned temp path."""
    device_id = _validate_serial(serial)
    remote = str(remote_path or "")
    if not remote.startswith("/") or ".." in PurePosixPath(remote).parts:
        raise AdbError(f"unsafe Android file path: {remote!r}")
    if any(ord(char) < 32 for char in remote):
        raise AdbError("Android paths containing control characters are unsupported")
    if not shutil.which("adb"):
        raise AdbError("ADB is not installed. Install Android platform-tools first.")
    target = Path(local_path)
    if target.is_symlink():
        raise AdbError("download target must not be a symbolic link")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    command = ["adb", "-s", device_id, "pull", "-a", "-p", remote, str(target)]
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
    except OSError as exc:
        raise AdbError(f"cannot start ADB transfer for {remote}: {exc}") from exc
    reader, output = _read_pull_output(process, remote)
    try:
        returncode = _wait_for_pull(process, reader, timeout, command)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    if returncode != 0 or not target.is_file():
        target.unlink(missing_ok=True)
        raise AdbError("; ".join(output[-3:]) or f"ADB failed to pull {remote}")
    return target
