import unittest
from unittest.mock import patch
from types import SimpleNamespace

from universal_backup.android import (
    AdbError,
    list_adb_directories,
    make_android_entries,
    validate_android_source_paths,
)


class AndroidSourceBrowserHelperTests(unittest.TestCase):
    def test_validates_android_shared_storage_paths(self):
        paths = validate_android_source_paths([
            "/storage/emulated/0/DCIM",
            "/storage/emulated/0/Pictures",
        ])
        self.assertEqual(paths, [
            "/storage/emulated/0/DCIM",
            "/storage/emulated/0/Pictures",
        ])

    def test_rejects_paths_outside_shared_storage(self):
        with self.assertRaises(AdbError):
            validate_android_source_paths(["/data/data"])

    def test_legacy_external_storage_paths_remain_valid(self):
        paths = validate_android_source_paths(
            ["/storage/1234-5678/DCIM"], root="/"
        )
        self.assertEqual(paths, ["/storage/1234-5678/DCIM"])

    def test_rejects_parent_child_overlap(self):
        with self.assertRaises(AdbError):
            validate_android_source_paths([
                "/storage/emulated/0/DCIM",
                "/storage/emulated/0/DCIM/Camera",
            ])

    def test_rejects_traversal(self):
        with self.assertRaises(AdbError):
            validate_android_source_paths(["/storage/emulated/0/../data"])

    def test_creates_unique_android_aliases(self):
        entries = make_android_entries([
            "/storage/emulated/0/DCIM/Camera",
            "/storage/emulated/0/Pictures/Camera",
        ])
        self.assertEqual([entry["name"] for entry in entries], ["Camera", "Camera-2"])
        self.assertEqual(entries[0]["path"], "/storage/emulated/0/DCIM/Camera")

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_lists_only_immediate_directories(self, _which):
        def runner(args, **kwargs):
            self.assertEqual(args[:4], ["adb", "-s", "USB123", "shell"])
            return SimpleNamespace(
                returncode=0,
                stdout="Android/\nDCIM/\nDownload/\nnotes.txt\n",
                stderr="",
            )

        result = list_adb_directories("USB123", "/storage/emulated/0", runner=runner)
        self.assertEqual(result, [
            "/storage/emulated/0/Android",
            "/storage/emulated/0/DCIM",
            "/storage/emulated/0/Download",
        ])

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_reports_adb_listing_errors(self, _which):
        def runner(_args, **_kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="Permission denied")

        with self.assertRaisesRegex(AdbError, "Permission denied"):
            list_adb_directories("USB123", "/storage/emulated/0", runner=runner)

    @patch("universal_backup.android.shutil.which", return_value="/usr/bin/adb")
    def test_quotes_remote_path_before_shell_execution(self, _which):
        called = {}

        def runner(args, **kwargs):
            called["command"] = args[-1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        list_adb_directories(
            "USB123", "/storage/emulated/0/My Folder", runner=runner
        )
        self.assertIn("'/storage/emulated/0/My Folder'", called["command"])


if __name__ == "__main__":
    unittest.main()
