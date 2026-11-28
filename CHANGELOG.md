# Changelog

## 0.6.0

### Added
- Shared source-provider interface for local Linux paths, Android ADB shared storage and Termux CLI filesystem paths.
- Remote Android SHA-256 inventory to transfer only content objects missing from the selected repository.
- Shared SQLite content index and content-addressed object store per destination repository.
- Cross-source, cross-path and cross-job deduplication when jobs use the same repository.
- Per-path manifests and metadata so identical content referenced from different locations restores to every original path.
- Reusable snapshot detection, one-time (`once`) scheduling and configurable NO/SKIP reminder intervals.
- Android connection prompt state with YES / NO / SKIP 15 MIN and a `prompt-reset` command.
- User-level systemd monitor and scheduler service templates.
- CLI `verify`, `restore` and `index-rebuild` commands.
- Atomic SQLite index rebuild from registered version manifests.

### Fixed and hardened
- Preserve Android timestamps and permissions with `adb pull -a -p`.
- Exclude Android MediaStore `.pending-<number>-...` files.
- Add a compatibility full-folder pull fallback when Android inventory tools are unavailable.
- Enforce timeouts for individual ADB file pulls and remove partial output on failure.
- Recheck stored object availability before reusing an unchanged snapshot.
- Rebuild a missing `Latest` view without creating another version; reject a symlinked `Latest` target.
- Include source mapping in snapshot identity.
- Correct Termux source-type validation and block desktop GUI startup in Termux.
- Keep the scheduler alive while there are no profiles so newly-created GUI jobs are picked up.
- Correct Zenity extra-button handling so Skip cannot be mistaken for YES.
- Retain layered disabled-job execution guards.

### Deliberate limitations
- Termux is CLI-only; no desktop GUI or native Android app.
- Termux destination selection still requires a mounted filesystem with a filesystem UUID visible to `lsblk`.
- Android remote inventory has not yet been live-tested on every vendor/device. Start with a small source on the Pixel 6a after installation.
- No automatic object garbage collection or version pruning is included.
