import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from universal_backup.android import AdbError, stage_adb_sources


class AndroidStagingTests(unittest.TestCase):
    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_stages_inside_destination_and_preserves_source_timestamps(self, popen, which):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / ".universal-backup-staging"
            parent.mkdir(mode=0o700)

            def pull(command, **kwargs):
                Path(command[-1]).mkdir()
                return SimpleNamespace(stdout=__import__("io").StringIO("pulling\r100%\r"), returncode=0,
                                       wait=lambda: 0)

            popen.side_effect = pull
            stage, sources = stage_adb_sources(
                "SERIAL", [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
                staging_parent=parent,
            )
            self.assertEqual(stage.parent, parent)
            self.assertTrue(sources[0][1].is_dir())
            self.assertEqual(sources[0][0], "DCIM")
            self.assertEqual(popen.call_args.args[0][0:7], [
                "adb", "-s", "SERIAL", "pull", "-a", "-p", "/storage/emulated/0/DCIM"
            ])

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_excludes_android_mediastore_pending_files(self, popen, which):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / ".universal-backup-staging"
            parent.mkdir(mode=0o700)

            def pull(command, **kwargs):
                local = Path(command[-1])
                local.mkdir()
                (local / "photo.jpg").write_bytes(b"complete photo")
                (local / ".pending-1796500715-incomplete.jpg").write_bytes(b"")
                (local / ".pending-not-an-expiry-name.jpg").write_bytes(b"keep")
                (local / ".trashed-1796500715-deleted.jpg").write_bytes(b"keep trashed")
                nested = local / "nested"
                nested.mkdir()
                (nested / ".pending-1796500716-incomplete.mp4").write_bytes(b"partial")
                return SimpleNamespace(
                    stdout=__import__("io").StringIO("pulling\r100%\r"),
                    returncode=0,
                    wait=lambda: 0,
                )

            popen.side_effect = pull
            stage, sources = stage_adb_sources(
                "SERIAL", [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
                staging_parent=parent,
            )

            source = sources[0][1]
            self.assertFalse((source / ".pending-1796500715-incomplete.jpg").exists())
            self.assertFalse((source / "nested/.pending-1796500716-incomplete.mp4").exists())
            self.assertTrue((source / "photo.jpg").is_file())
            self.assertTrue((source / ".pending-not-an-expiry-name.jpg").is_file())
            self.assertTrue((source / ".trashed-1796500715-deleted.jpg").is_file())
            self.assertEqual(stage.parent, parent)

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_failed_pull_cleans_its_workspace(self, popen, which):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / ".universal-backup-staging"
            parent.mkdir()
            popen.return_value = SimpleNamespace(
                stdout=__import__("io").StringIO("device disconnected\r"),
                returncode=1,
                wait=lambda: 1,
            )
            with self.assertRaisesRegex(AdbError, "device disconnected"):
                stage_adb_sources(
                    "SERIAL", [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
                    staging_parent=parent,
                )
            self.assertEqual(list(parent.iterdir()), [])

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_rejects_traversal_in_remote_path_before_adb(self, popen, which):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / ".universal-backup-staging"
            parent.mkdir()
            with self.assertRaisesRegex(AdbError, "unsafe Android path"):
                stage_adb_sources(
                    "SERIAL", [{"name": "bad", "path": "/storage/emulated/0/../../data"}],
                    staging_parent=parent,
                )
            popen.assert_not_called()
            self.assertEqual(list(parent.iterdir()), [])

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_rejects_source_name_with_path_separator(self, popen, which):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / ".universal-backup-staging"
            parent.mkdir()
            with self.assertRaisesRegex(AdbError, "unsafe Android source name"):
                stage_adb_sources(
                    "SERIAL", [{"name": "../escape", "path": "/storage/emulated/0/DCIM"}],
                    staging_parent=parent,
                )
            popen.assert_not_called()
            self.assertEqual(list(parent.iterdir()), [])

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_rejects_duplicate_source_names(self, popen, which):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / ".universal-backup-staging"
            parent.mkdir()
            entries = [
                {"name": "Media", "path": "/storage/emulated/0/Movies"},
                {"name": "Media", "path": "/storage/emulated/0/Pictures"},
            ]
            with self.assertRaisesRegex(AdbError, "duplicate Android source name"):
                stage_adb_sources("SERIAL", entries, staging_parent=parent)
            popen.assert_not_called()
            self.assertEqual(list(parent.iterdir()), [])

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_rejects_symlink_staging_parent(self, which):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            real = base / "real"
            real.mkdir()
            alias = base / "alias"
            alias.symlink_to(real, target_is_directory=True)
            with self.assertRaisesRegex(AdbError, "symbolic link"):
                stage_adb_sources("SERIAL", [{"name": "DCIM", "path": "/DCIM"}], staging_parent=alias)


if __name__ == "__main__":
    unittest.main()


class AndroidInventoryTests(unittest.TestCase):
    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_remote_inventory_parses_hash_size_mtime_mode_and_paths(self, which):
        import hashlib
        from universal_backup.android import scan_adb_sources

        sha = hashlib.sha256(b"photo-bytes").hexdigest()
        output = (
            f"D\tCamera/Trips\n"
            f"F\t{sha}\t11\t1795748462\t664\tCamera/Trips/photo 1.jpg\n"
        )
        def runner(command, **kwargs):
            self.assertEqual(command[:4], ["adb", "-s", "SERIAL", "shell"])
            self.assertIn("sha256sum", command[-1])
            self.assertIn("stat -c", command[-1])
            self.assertIn(".pending-[0-9]*-*", command[-1])
            self.assertIn("printf 'P\\n'", command[-1])
            self.assertIn("[ -L \"$path\" ]", command[-1])
            return SimpleNamespace(returncode=0, stdout=output, stderr="")

        result = scan_adb_sources(
            "SERIAL", [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
            runner=runner,
        )
        self.assertEqual(result["directories"], ["DCIM/Camera/Trips"])
        self.assertEqual(result["files"]["DCIM/Camera/Trips/photo 1.jpg"], {
            "sha256": sha, "size": 11, "mtime_ns": 1795748462000000000, "mode": 0o664,
        })

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_remote_inventory_rejects_control_characters_in_paths(self, which):
        from universal_backup.android import AdbError, scan_adb_sources
        sha = "a" * 64
        output = f"F\t{sha}\t1\t100\t644\tbad\tname.jpg\n"
        with self.assertRaisesRegex(AdbError, "unrecognised Android inventory"):
            scan_adb_sources(
                "SERIAL", [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
                runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout=output, stderr=""),
            )

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_pull_adb_file_uses_timestamp_preservation_and_progress(self, popen, which):
        from universal_backup.android import pull_adb_file
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "download.tmp"
            def pull(command, **kwargs):
                self.assertEqual(command[0:6], ["adb", "-s", "SERIAL", "pull", "-a", "-p"])
                Path(command[-1]).write_bytes(b"content")
                return SimpleNamespace(
                    stdout=__import__("io").StringIO("6 bytes pulled\n"),
                    wait=lambda timeout=None: 0,
                    terminate=lambda: None,
                    kill=lambda: None,
                )
            popen.side_effect = pull
            self.assertEqual(pull_adb_file("SERIAL", "/storage/emulated/0/file.bin", target), target)
            self.assertEqual(target.read_bytes(), b"content")

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_remote_inventory_counts_pending_media_files(self, which):
        from universal_backup.android import scan_adb_sources
        output = "P\nP\n"
        result = scan_adb_sources(
            "SERIAL", [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
            runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout=output, stderr=""),
        )
        self.assertEqual(result["pending_skipped"], 2)

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_remote_inventory_raises_compatibility_signal_when_sha256sum_missing(self, which):
        from universal_backup.android import AdbInventoryUnsupported, scan_adb_sources
        def runner(*args, **kwargs):
            return SimpleNamespace(returncode=24, stdout="", stderr="/system/bin/sh: sha256sum: not found")
        with self.assertRaises(AdbInventoryUnsupported):
            scan_adb_sources(
                "SERIAL", [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
                runner=runner,
            )


class AndroidPullTimeoutTests(unittest.TestCase):
    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    @patch("universal_backup.android.subprocess.Popen")
    def test_single_file_pull_enforces_timeout_and_removes_partial_file(self, popen, which):
        import io
        import subprocess
        from universal_backup.android import AdbError, pull_adb_file
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "partial.bin"
            def wait(timeout=None):
                if timeout == 3600:
                    raise subprocess.TimeoutExpired("adb pull", timeout)
                return 0
            popen.return_value = SimpleNamespace(
                stdout=io.StringIO("starting\n"), wait=wait, terminate=lambda: None, kill=lambda: None
            )
            with self.assertRaisesRegex(AdbError, "timed out"):
                pull_adb_file("SERIAL", "/storage/emulated/0/big.bin", target)
            self.assertFalse(target.exists())


class AndroidInventoryFallbackSignalTests(unittest.TestCase):
    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_missing_find_tool_uses_compatibility_fallback_signal(self, which):
        from types import SimpleNamespace
        from universal_backup.android import AdbInventoryUnsupported, scan_adb_sources
        def runner(*args, **kwargs):
            return SimpleNamespace(returncode=22, stdout="", stderr="/system/bin/sh: find: not found")
        with self.assertRaises(AdbInventoryUnsupported):
            scan_adb_sources("SERIAL", [{"name":"DCIM", "path":"/storage/emulated/0/DCIM"}], runner=runner)
