import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from universal_backup.providers import (
    AndroidAdbProvider,
    LocalFilesystemProvider,
    TermuxFilesystemProvider,
    provider_for_source,
)
from universal_backup.android import AdbInventoryUnsupported


class ProviderTests(unittest.TestCase):
    def test_local_provider_inventories_and_fetches_shared_files(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "source"
            source.mkdir()
            (source / "file.txt").write_text("payload")
            provider = LocalFilesystemProvider([{"name": "docs", "path": str(source)}])
            inventory = provider.inventory()
            self.assertIn("docs/file.txt", inventory["files"])
            target = Path(td) / "fetched"
            provider.fetch_file("docs/file.txt", inventory["files"]["docs/file.txt"], target)
            self.assertEqual(target.read_text(), "payload")
            self.assertFalse(provider.remote)

    @patch.dict("os.environ", {"TERMUX_VERSION": "0.118", "PREFIX": "/data/data/com.termux/files/usr"})
    def test_local_source_uses_cli_termux_provider_when_running_in_termux(self):
        provider = provider_for_source({"type": "local", "entries": []}, staging_parent="/tmp")
        self.assertIsInstance(provider, TermuxFilesystemProvider)

    def test_android_provider_falls_back_to_full_pull_when_remote_hash_commands_missing(self):
        with tempfile.TemporaryDirectory() as td:
            stage_parent = Path(td) / "stage"
            stage_parent.mkdir()
            staging = stage_parent / "transfer-test"
            camera = staging / "Camera"
            camera.mkdir(parents=True)
            (camera / "photo.jpg").write_bytes(b"photo")
            inventory = {"files": {"Camera/photo.jpg": {
                "sha256": "b" * 64, "size": 5, "mtime_ns": 0, "mode": 0o644,
            }}, "directories": []}
            with patch("universal_backup.providers.scan_adb_sources", side_effect=AdbInventoryUnsupported("unsupported")), \
                 patch("universal_backup.providers.stage_adb_sources", return_value=(staging, [("Camera", camera)])):
                provider = AndroidAdbProvider("SERIAL", [{"name": "Camera", "path": "/storage/emulated/0/DCIM/Camera"}], stage_parent)
                # The real scanner is not needed; staged scan computes the local hash.
                found = provider.inventory()
                self.assertEqual(found["files"]["Camera/photo.jpg"]["size"], 5)
                destination = Path(td) / "new-object"
                provider.fetch_file("Camera/photo.jpg", found["files"]["Camera/photo.jpg"], destination)
                self.assertEqual(destination.read_bytes(), b"photo")
                provider.close()
                self.assertFalse(staging.exists())

    def test_provider_rejects_unknown_source_type(self):
        with self.assertRaisesRegex(RuntimeError, "unsupported source provider"):
            provider_for_source({"type": "unknown", "entries": []})
