# Universal Backup

Universal Backup is a Linux desktop and command-line backup tool built around a shared SHA-256 content-addressed repository. The desktop edition provides a GUI **and** the CLI. Termux runs the CLI only; the desktop GUI is intentionally disabled there. A native Android app is not part of this release.

## Core behaviour in v0.6.0

- Local Linux folders and Android shared storage through ADB use the same inventory and backup engine.
- Termux uses a CLI-only filesystem provider and the same backup engine.
- A repository-level SQLite index accelerates lookup, while versioned JSON manifests remain the restore authority and can rebuild the index.
- Identical content is stored once per repository, even when referenced by different filenames, source folders, jobs or supported devices.
- Each manifest retains every original path and file metadata, so restore recreates duplicate paths as separate files.
- Android devices with `find`, `stat`, `sha256sum` and `mktemp` are inventoried on-device. Only content missing from the destination repository is pulled over ADB.
- Older Android shells without the required inventory commands use a safe full-folder ADB pull fallback; the common object engine still deduplicates the resulting content.
- ADB pulls preserve source timestamps and permissions. Android MediaStore `.pending-<number>-...` files are excluded.
- Unchanged snapshots are reused instead of creating a new version. A changed source mapping, path, content, directory structure or relevant metadata produces a new snapshot.
- Backup objects are immutable and read-only. `Latest` is a hard-link view where supported, reducing duplicate storage.
- Destination filesystem UUID checks, nested-mount checks, worker locking and disabled-job guards are retained.

## Desktop and Termux interfaces

### Desktop Linux

Use the desktop GUI:

```bash
universal-backup ui
```

The desktop app also supports the full CLI:

```bash
universal-backup --help
universal-backup devices
universal-backup validate /path/to/job.yaml
universal-backup run /path/to/job.yaml
universal-backup daemon
universal-backup monitor --prompt
universal-backup verify /path/to/backup-set
universal-backup restore /path/to/backup-set V000001 /path/to/new-restore-directory
```

The Android connection prompt opens a small terminal window with **YES / NO / SKIP 15 MIN**. YES opens the desktop job editor with the detected Android serial selected. NO cancels setup and uses the configured decline reminder. SKIP suppresses the prompt for the configured skip duration (15 minutes by default). Once an Android job is saved, first-time setup prompts stop for that serial; recurring backup prompts are handled by the scheduler.

### Termux

Termux is CLI-only in this release:

```bash
universal-backup --help
universal-backup devices
universal-backup validate ./phone-job.yaml
universal-backup run ./phone-job.yaml
```

There is no Termux dashboard and no native Android app. A job with `source.type: termux` is accepted only when the command is running inside Termux. A `source.type: local` job also selects the Termux filesystem provider automatically when it detects the Termux environment.

Termux destination discovery still uses the project's filesystem-UUID destination model. The destination must appear as an eligible mounted filesystem to `lsblk`; path-only Android shared-storage destinations that do not expose a filesystem UUID are not supported by this release. Use a mounted, identifiable backup filesystem. This restriction is explicit rather than silently treating an arbitrary directory as a safe removable destination.

## Repository layout

Each destination filesystem has one default shared repository, configured relative to the mountpoint:

```text
<destination-mount>/
├── .universal-backup/
│   └── repository/
│       ├── .universal-backup-repository.json
│       ├── backup-index.sqlite3
│       ├── backup-sets.json
│       └── Objects/
│           ├── 1a/
│           └── ...
└── <destination.path>/
    ├── Versions/
    │   ├── V000001/manifest.json
    │   └── ...
    └── Latest/   # read-only browseable hard-link view where supported
```

Jobs on the same destination filesystem share the same default repository and can reuse identical content. Separate destination filesystems have separate repositories. The SQLite database is an index, not the only copy of backup metadata. Manifests are authoritative; `backup-sets.json` registers the manifests needed to rebuild the index.

`Latest` is read-only. Do not edit files inside it. Edit the original source and make another backup. Restores create normal independent files with the recorded paths and metadata.

## Example job

```yaml
id: documents-backup
name: Documents Backup
enabled: true
source:
  type: local
  entries:
    - name: documents
      path: /path/to/your/Documents
    - name: downloads
      path: /path/to/your/Downloads
destination:
  device:
    type: storage
    identifier_type: filesystem_uuid
    uuid: REPLACE_WITH_DESTINATION_FILESYSTEM_UUID
  path: Backups/Documents
  repository: .universal-backup/repository
schedule:
  interval: 1d       # examples: 30m, 6h, 1d, 7d, once
  mode: prompt       # prompt or auto
  skip_reminder: 15m
  decline_reminder: 1d
backup:
  integrity: sha256
  verify_after_backup: true
  automatic_pruning: false
```

For one-time scheduling use `interval: once`. After the first successful backup, the scheduler does not automatically prompt or run that job again. A manual run remains possible with `--force` or the desktop **Run now** action. A declined one-time job can be offered again after `decline_reminder` until it has completed once.

For Android, set `source.type: android`, `source.device_id` to the ADB serial, and provide `entries` containing unique names and absolute shared-storage paths, for example `/storage/emulated/0/DCIM/Camera`. Android private app data is not accessible through this ADB shared-storage provider.

## Install or upgrade

The ZIP supplied with this release is an overlay update. It contains the complete `universal_backup/` package, tests, packaging helpers and documentation. It does not delete your existing project files or backup data.

1. Extract the ZIP into your existing project directory so the included files replace their old counterparts.
2. Reinstall the project into the same virtual environment used by your installed CLI. For the common user installation layout:

   ```bash
   cd ~/universal-backup
   ~/.local/share/universal-backup/venv/bin/pip install -e .
   ```

   This matters when the project `.venv` and the installed application venv are different environments.
3. Compile and run the regression suite:

   ```bash
   python -m compileall -q universal_backup tests
   python -m unittest discover -s tests -q
   ```
4. Validate your existing job YAML files before running any backup.

See [`docs/UNIVERSAL-BACKUP-v0.6.0.md`](docs/UNIVERSAL-BACKUP-v0.6.0.md) for the full upgrade and operational guide.
