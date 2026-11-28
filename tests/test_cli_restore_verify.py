import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from universal_backup.cli import main
from universal_backup.engine import backup


class CliRestoreVerifyTests(unittest.TestCase):
    def test_verify_and_restore_commands(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            source = base / "source"
            source.mkdir()
            (source / "same.txt").write_text("content")
            dataset = base / "backup-set"
            backup([("source", source)], dataset, "cli-test")
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["verify", str(dataset)]), 0)
            self.assertIn("objects_checked: 1", output.getvalue())
            restored = base / "restore"
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["restore", str(dataset), "V000001", str(restored)]), 0)
            self.assertEqual((restored / "source/same.txt").read_text(), "content")

    def test_restore_command_refuses_existing_destination(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            source = base / "source"
            source.mkdir()
            (source / "one.txt").write_text("one")
            dataset = base / "backup-set"
            backup([("source", source)], dataset, "cli-test")
            destination = base / "existing"
            destination.mkdir()
            self.assertEqual(main(["restore", str(dataset), "V000001", str(destination)]), 2)


if __name__ == "__main__":
    unittest.main()
