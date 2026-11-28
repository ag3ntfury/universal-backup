# Upgrade Universal Backup to v0.6.0

This is an overlay source update for an existing `~/universal-backup` checkout. It does not contain user job profiles, scheduler state, prompt state, backup repositories or backup data. It does not delete old source files or backup versions.

## Before extracting

Keep the existing project directory and backup repositories. For an extra source-code rollback point:

```bash
cd ~
tar -czf universal-backup-project-before-v0.6.0.tar.gz \
  --exclude='universal-backup/.venv' \
  --exclude='universal-backup/.git' \
  universal-backup
```

The archive does not touch `~/.config/universal-backup`, `~/.local/state/universal-backup`, or any destination drive.

## Apply the ZIP

Assuming the ZIP was downloaded to `~/Downloads`:

```bash
cd ~/universal-backup && \
unzip -o ~/Downloads/universal-backup-v0.6.0.zip -d .
```

The ZIP contains complete `universal_backup/` and `tests/` trees plus `pyproject.toml`, README, license, documentation and service-install helpers. It is structured for extraction directly over the project root. Existing unrelated files such as your `install.sh`, `uninstall.sh`, `.git/`, configuration examples or local notes are not removed.

## Reinstall into the runtime virtual environment

Your project `.venv` and the installed application runtime may be separate environments. Reinstall into the same venv that owns the CLI used by your services:

```bash
cd ~/universal-backup && \
~/.local/share/universal-backup/venv/bin/python -m pip install -e .
```

If your installed runtime venv is in another location, substitute that Python executable. Do not assume that running `pip install -e .` inside the project `.venv` updates a different installed application venv.

## Compile and run tests

From the existing project venv:

```bash
cd ~/universal-backup && \
python -m compileall -q universal_backup tests && \
python -m unittest discover -s tests -q
```

The v0.6.0 source package test run completed with **136 tests passing**. These are automated tests with local fixtures and mocked ADB interactions; they are not a substitute for a live-device test of the new Android remote inventory script.

Verify the installed runtime version:

```bash
~/.local/share/universal-backup/venv/bin/universal-backup --version
```

Expected:

```text
Universal Backup 0.6.0
```

## Validate current job profiles

```bash
~/.local/share/universal-backup/venv/bin/universal-backup validate \
  ~/.config/universal-backup/jobs/your-job.yaml
```

Repeat for the profiles you use. Existing `interval`, source, UUID and destination fields remain supported. The shared repository defaults to `.universal-backup/repository` relative to the configured destination filesystem.

## Install background desktop services

After reinstalling the runtime venv:

```bash
cd ~/universal-backup && ./packaging/install-user-services.sh
```

Then enable both the Android connection monitor and recurring scheduler:

```bash
systemctl --user enable --now universal-backup-monitor.service universal-backup.service
```

Or use `./packaging/install-user-services.sh --enable` to do both. These are user services, not root services. The terminal popup requires an active desktop session and a supported terminal emulator. Scheduler prompt mode uses `zenity` when available.

## First backup after upgrade

For a job with historical v0.5.x objects, the first successful run using the shared repository may:

- register the job in `backup-sets.json`;
- import old content objects into `.universal-backup/repository/Objects` (hard-linking when possible);
- create one new manifest version pointing at the shared repository;
- create `Latest` as a read-only hard-link view where supported.

Existing historical version manifests and old per-job `Objects` are preserved. The old and new object locations may temporarily share the same disk blocks through hard links. If hard links are not possible, the import uses a verified copy.

Do not delete the old `Objects` folders, `Versions`, `Latest`, or database files during migration. v0.6.0 does not implement automatic pruning or garbage collection.

## Test the actual Android device before relying on full backups

The Pixel 6a session preceding this package manually confirmed these device commands work:

```bash
adb shell sha256sum /storage/emulated/0/DCIM/Camera/example.jpg
adb shell 'stat -c "%s:%Y:%a" /storage/emulated/0/DCIM/Camera/example.jpg'
```

However, the new multi-directory inventory shell script has not been run against the physical device as part of this package build. Start with a small Android source folder, inspect the job log and manifest, run the verifier and restore a sample file. Do not assume the scanner works on every Android vendor until it has passed that device's test.

## Rollback

If the update does not behave as expected:

1. Stop the user services:
   ```bash
   systemctl --user disable --now universal-backup-monitor.service universal-backup.service
   ```
2. Restore the source backup archive or use Git to restore the project files.
3. Reinstall the prior source into the runtime venv.
4. Keep all backup repositories and version data untouched.

The new shared repositories are additive. Do not remove them as part of a source-code rollback.
