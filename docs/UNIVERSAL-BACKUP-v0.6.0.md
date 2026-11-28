# Universal Backup v0.6.0 — Architecture, setup and operations

## 1. Product scope agreed for this release

- **Desktop Linux:** Tk desktop dashboard plus the full command-line interface.
- **Termux:** command-line only. The desktop GUI entry points explicitly refuse to launch in Termux.
- **Android native app:** not included and not required for this release.
- **Android over USB:** ADB is used as a source provider from the desktop Linux machine.

The source list is user-configurable. Examples such as `/home/fury/Downloads` are examples only; no source path is hard-coded in the product.

## 2. How incremental content backup works

Every provider reports an inventory of logical paths and metadata. The common engine compares SHA-256 values against the destination repository's object store and legacy objects:

1. Inventory the selected source(s).
2. For Android ADB, run `find`, `stat` and `sha256sum` on the phone and return only the inventory over USB.
3. For local desktop / Termux paths, read and hash the files locally.
4. Check whether each unique SHA-256 object already exists and is valid in the selected repository.
5. Fetch only content whose object is absent. When several logical paths have the same hash, fetch/store that content once.
6. Verify the fetched bytes against the expected size and SHA-256.
7. Write a versioned manifest with every original path and per-path metadata.
8. Reuse the previous version if the inventory, directory structure, source mapping and repository are unchanged.

This reduces **content transfer** for Android: existing bytes are hashed on the phone but are not pulled over USB. It does not eliminate the source read required to compute remote SHA-256. Local files are also re-read for hashing on each inventory scan; their unchanged content is not copied into the repository again.

The index and manifests are shared across jobs that use the same repository path. Different destination filesystems have separate object repositories. The content-addressed object is keyed by SHA-256; the manifest stores each logical path independently. Thus, two files with different names or source folders but identical bytes consume one object and restore to both original paths.

## 3. Repository and restore model

Default repository relative path on a selected destination mount:

```text
.universal-backup/repository/
  .universal-backup-repository.json
  backup-index.sqlite3
  backup-sets.json
  Objects/<first-two-hash-chars>/<remaining-hash>
```

Each backup job owns its own destination path and version history:

```text
<destination.path>/
  Versions/V000001/manifest.json
  Versions/V000002/manifest.json
  Latest/...
```

- `Objects` stores each unique content object once per repository.
- `Versions` stores historical manifests. A manifest is the authority for what belongs in that snapshot.
- `backup-index.sqlite3` is a rebuildable lookup index. It is not the only source of truth.
- `backup-sets.json` records backup-set locations for index recovery.
- `Latest` is a convenient read-only view. It uses hard links to immutable object files where possible. Do not edit `Latest`; edit the source and back it up again. Restore creates independent files at every original path.

When an old per-job backup is first moved into this shared-repository model, its original manifests and `Objects` are retained. Existing object files are imported into the shared object store by hard link when the same filesystem permits it; otherwise a verified copy is used. The first new-format snapshot for that job may therefore create one additional version. This migration does not delete old versions.

Verify the object bytes referenced by every version in a backup set with:

```bash
universal-backup verify /absolute/path/to/backup-set
```

Restore a selected version to a new, non-existing directory with:

```bash
universal-backup restore /absolute/path/to/backup-set V000001 /absolute/path/to/restore-output
```

The restore command refuses to overwrite an existing destination and verifies copied content against each manifest hash.

If the SQLite file is lost or corrupt, rebuild it using:

```bash
universal-backup index-rebuild /absolute/path/to/.universal-backup/repository
```

The rebuild creates a separate temporary database and promotes it only after the registered manifests and referenced objects have been validated. If it fails before promotion, the existing index remains in place. A previous index is retained with a `.previous-...` suffix after a successful promotion.

## 4. Android connection prompt and schedule behaviour

Run the background device monitor on Desktop Linux with `monitor --prompt`. When an authorised ADB device appears, the monitor opens a terminal popup:

- **YES:** stores a short cooldown and opens the desktop GUI editor with that device serial preselected. Choose source folders and a destination, review the job and save it.
- **NO:** cancels setup and asks again after the monitor's `--decline-reminder` interval.
- **SKIP 15 MIN:** suppresses the setup popup for 15 minutes by default.

After an Android job is saved, its device serial is marked configured. The setup popup will not repeat for that serial. Recurring backups then use the job scheduler, not the first-time setup popup.

Each job has its own `schedule`:

```yaml
schedule:
  interval: 1d          # 30m, 6h, 1d, 7d, or once
  mode: prompt          # prompt or auto
  skip_reminder: 15m
  decline_reminder: 1d
```

- `mode: prompt` asks when the job is due. NO declines until `decline_reminder`; SKIP defers until `skip_reminder`.
- `mode: auto` runs when due without asking.
- `interval: once` runs once successfully, then remains not due. A failed or interrupted one-time job remains pending for retry. A manually triggered run is still possible.
- A one-time job that is declined before its first success can be offered again after its configured decline reminder. After a successful one-time backup, the scheduler will not ask again unless a manual run is requested.

To show the first-time setup prompt again for a device:

```bash
universal-backup prompt-reset --serial DEVICE_SERIAL
```

Use `--state-file /path/to/device-prompts.json` if the monitor was started with a custom prompt-state file.

## 5. Desktop user services

The ZIP includes two user-level systemd units:

- `universal-backup-monitor.service`: watches device connections and launches the Android first-time setup terminal popup.
- `universal-backup.service`: runs the recurring multi-job scheduler. It stays running even before any YAML jobs exist and reloads profiles as they are added in the desktop GUI.

After installing the project into its runtime environment, install the units:

```bash
cd ~/universal-backup
./packaging/install-user-services.sh
```

Enable and start both:

```bash
systemctl --user enable --now universal-backup-monitor.service universal-backup.service
```

Or install and enable in one step:

```bash
./packaging/install-user-services.sh --enable
```

Check status and logs:

```bash
systemctl --user status universal-backup-monitor.service universal-backup.service
journalctl --user -u universal-backup-monitor.service -f
journalctl --user -u universal-backup.service -f
```

The terminal popup needs a logged-in graphical Desktop session and one of GNOME Terminal, Ptyxis, kgx, x-terminal-emulator or xterm. The scheduler's graphical confirmation uses `zenity` if available. Without a graphical confirmation helper, prompt-mode jobs fail closed rather than starting unexpectedly.

To remove the user services (job profiles and backup data are not touched):

```bash
./packaging/uninstall-user-services.sh
```

## 6. Termux CLI-only operation

There is no desktop UI in Termux. Use YAML profiles and the CLI. For example:

```bash
universal-backup validate ./termux-job.yaml
universal-backup run ./termux-job.yaml --force
universal-backup daemon --config-dir ./jobs --state-file "$HOME/.local/state/universal-backup/state.json"
```

When `source.type: termux` is used, configuration validation requires a Termux environment. A `source.type: local` profile automatically uses the Termux filesystem provider if Universal Backup detects Termux.

**Destination limitation in v0.6.0:** destination selection still requires an eligible mounted filesystem reported by `lsblk` with a filesystem UUID. This release does not introduce arbitrary path-only destinations for Android shared storage. If Termux cannot see the target filesystem as an eligible UUID-backed mount, it cannot use that target as a destination in this release. Do not weaken this check by writing to an arbitrary mountpoint.

## 7. Configuration examples

### Local desktop / Termux filesystem job

```yaml
id: workstation-files
name: Workstation Files
enabled: true
source:
  type: local
  entries:
    - name: documents
      path: /your/own/Documents
    - name: downloads
      path: /your/own/Downloads
destination:
  device:
    type: storage
    identifier_type: filesystem_uuid
    uuid: REPLACE_WITH_FILESYSTEM_UUID
  path: Backups/Workstation
  repository: .universal-backup/repository
schedule:
  interval: 1d
  mode: prompt
  skip_reminder: 15m
  decline_reminder: 1d
backup:
  integrity: sha256
  verify_after_backup: true
  automatic_pruning: false
```

Remove the accidental leading space before `enabled` if copying manually; the correct field is `enabled: true` at the YAML root.

### Android ADB job

```yaml
id: android-phone
name: Android Phone
enabled: true
source:
  type: android
  device_id: REPLACE_WITH_ADB_SERIAL
  entries:
    - name: camera
      path: /storage/emulated/0/DCIM/Camera
    - name: pictures
      path: /storage/emulated/0/Pictures
destination:
  device:
    type: storage
    identifier_type: filesystem_uuid
    uuid: REPLACE_WITH_FILESYSTEM_UUID
  path: Backups/Android-Phone
  repository: .universal-backup/repository
schedule:
  interval: 1d
  mode: prompt
  skip_reminder: 15m
  decline_reminder: 1d
backup:
  integrity: sha256
  verify_after_backup: true
  automatic_pruning: false
```

The Android provider is limited to shared storage exposed through ADB. It does not read private application data.

## 8. Current safety and operational behaviour

- Disabled jobs are refused by direct run, worker, scheduler manager and backup manager checks.
- Destination UUID and mountpoint are rechecked immediately before execution. Nested mounts and symbolic-link destination paths are refused.
- A private staging directory is created on the selected destination filesystem rather than relying on `/tmp`.
- Existing content is reused only if the object is present and considered valid by the repository index; newly transferred content is independently checked for size and SHA-256 before it is committed.
- ADB remote inventory checks size/time/mode before and after hashing to detect files changing during inventory. Pulled bytes are checked against the expected remote hash; a change between scan and transfer therefore fails safely instead of silently creating a mismatched snapshot.
- ADB single-file transfers have a timeout and partial downloaded files are removed on failure.
- Pending Android MediaStore files matching `.pending-<number>-...` are excluded. Other hidden/trashed files are not globally excluded.
- Local symlinks and Android symlinks are refused. Android paths with newline/tab/control characters are unsupported and rejected rather than being silently misparsed.
- If Android lacks `find`, `mktemp`, `stat` or `sha256sum`, the provider attempts a safe full-folder ADB pull fallback and computes hashes locally. The fallback preserves timestamps with `adb pull -a -p` and removes recognized pending MediaStore files.
- No automatic pruning/garbage collection is implemented. Old versions and unreferenced objects are retained. This is deliberate for data safety; disk cleanup should not be improvised until a verified retention/GC design is added.

## 9. Known limitations / live test boundary

The automated suite uses controlled fixtures and mocked ADB command results. It does not prove that the new full remote-inventory shell script works on every phone/vendor. Before relying on it for a large first backup, test on the actual phone with a small source folder, verify the output manifest, run `universal-backup verify` (or the Python engine verifier) and restore a sample.

The Pixel 6a in the preceding development session was manually confirmed to support `sha256sum`, `stat -c`, ADB `pull -a -p`, and ordinary shared-storage reads. The new full remote scanner itself has **not** been executed against that physical phone in this packaged build. Older Android devices use the full-pull fallback when the scanner detects missing `stat`/`sha256sum`, but other shell differences may need device-specific testing.

Other limitations:

- SHA-256 inventory still reads all source bytes on the source device each run, although unchanged content is not transferred over USB.
- Local filesystem inventory reads and hashes local files on each scan; only missing object data is copied into the repository.
- SQLite reference counts support future maintenance but this release intentionally does not garbage-collect objects.
- Desktop GUI layout is the existing dashboard with the new profile/schedule fields; visual polish and richer progress reporting are future work.
- Native Android app development is out of scope.
