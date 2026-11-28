# Android ADB staging on the backup destination

## Decision

Android shared-storage backups are staged on the selected destination filesystem, in a hidden temporary workspace separate from the configured backup tree. The workspace is removed after the transfer and backup run completes or raises an ordinary exception.

Example layout:

```text
<destination-filesystem>/
├── .universal-backup-staging/       # temporary ADB transfer workspace
│   └── transfer-<random>/           # one run; removed afterwards
└── Backups/
    └── <job-destination>/           # versioned backup store
        ├── Objects/
        ├── Versions/
        └── Latest/
```

The staging parent is created only for Android jobs and only after the destination has been rediscovered and its filesystem UUID revalidated. The manager verifies that the staging directory is a real directory directly below the selected mountpoint, is owned by the current user with mode `0700`, has the same device identity, is mounted on the expected filesystem UUID, and is not intercepted by a nested mount. The ADB helper also rejects symlink components, unsafe remote paths, and unsafe source aliases. Each unique transfer workspace is also created with private directory permissions.

## Why the original implementation used `/tmp`

The initial `stage_adb_sources()` called `tempfile.mkdtemp()` without a `dir=` argument. Python therefore selected its default temporary directory, normally `/tmp` on Ubuntu. This was a simple first implementation: it avoided writing incomplete transfers inside the backup archive, relied on standard temporary-directory cleanup, and kept ADB staging independent of any particular destination filesystem.

That default was unsuitable for this deployment. Ubuntu commonly mounts `/tmp` as a size-limited `tmpfs`, so the staged Android data consumes memory-backed temporary capacity rather than the large persistent storage volume. In the observed run, the temporary filesystem was 7.5 GiB and the transfer had already staged 5.4 GiB, leaving only 2.1 GiB. The ADB pull was copying `/storage/emulated/0` when the job was stopped. No complete backup version had been committed by that transfer.

## Why staging is not placed inside `Objects`, `Versions`, or `Latest`

The backup engine expects each source to be a normal directory tree that it can scan and hash. ADB can fail partway through a folder transfer, a cable can disconnect, or the worker can be interrupted. Keeping the transfer in a distinct hidden directory prevents partial source data from appearing as a committed backup version or mixing with the engine's content-addressed object store and browsable `Latest` tree. Only after the staging copy is complete does the existing backup engine process it using the unchanged SHA-256/versioning workflow.

The staging workspace is still on the destination filesystem; it is not the final backup directory. This also means staged files and committed backup data temporarily coexist on the destination volume. ADB's `pull -p` progress output is streamed to the worker log with the source alias and remote path so the transfer can be monitored while it runs.

## Space planning

For a first full backup, peak free-space demand can exceed the phone's used storage: the staging tree exists while the engine writes content-addressed objects and creates the materialized `Latest` tree. The exact amount depends on file sizes, duplicate content, metadata, and the backup already present. Ensure substantial free capacity before starting a whole-phone shared-storage backup. A practical conservative estimate for a first run is up to roughly three times the selected source data size plus filesystem and safety headroom; this is a planning estimate, not a guaranteed upper bound.

## Lifecycle and failure handling

1. The manager re-discovers the destination by filesystem UUID and verifies the mount before creating staging data.
2. It creates `.universal-backup-staging` at the selected filesystem root and validates the directory's path and filesystem identity.
3. The ADB helper creates a unique `transfer-*` child and pulls each configured Android folder there.
4. If a pull fails, the helper removes its incomplete workspace and raises an error.
5. If the pull succeeds, the existing backup engine scans, hashes, stores, and verifies the staged sources.
6. The manager removes its transfer workspace in `finally`, whether the backup succeeds or raises, and removes the parent directory when it is empty.

A forced process kill, power loss, or kernel crash can bypass Python cleanup. In that case a `transfer-*` directory may remain below `.universal-backup-staging`. Do not remove it while a backup worker is running. After confirming all Universal Backup workers have stopped, inspect the directory and remove only abandoned staging data. Never delete `Objects`, `Versions`, or `Latest` as part of staging cleanup.

## Monitoring

The ADB helper invokes `adb pull -p` and streams its progress output to the worker's standard output, prefixed with the configured source alias and Android path. For a scheduler-managed job, follow the user service log:

```bash
journalctl --user -u universal-backup.service -f
```

This exposes transfer progress from ADB. The desktop dashboard does not yet aggregate that output into a unified job percentage, file count, or ETA; those remain separate UI work.

## Tests

The regression suite covers staging under the supplied destination parent, streamed ADB progress output, cleanup after failed ADB pulls, rejection of path traversal and unsafe aliases, symlink staging-parent rejection, wrong staging-filesystem UUID rejection, and manager-level routing of Android staging to the selected destination filesystem. Existing destination UUID, nested-mount, and backup-engine tests remain in force.

## Current scope and limitations

- This changes temporary staging placement; it does not add resumable ADB transfer.
- ADB transfer progress is streamed from `adb pull -p` into the worker logs, but it is not yet rendered as a percentage in the desktop dashboard.
- Android sources remain limited to paths exposed through authorized ADB shared storage. Private application data and full-device images are not included.
- The configured backup destination retains the existing versioned layout and SHA-256 verification behavior.
