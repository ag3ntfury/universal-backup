import unittest
from unittest.mock import patch
from types import SimpleNamespace

from universal_backup.desktop import (
    JobEditor, _job_status, _systemctl, _validate_local_source_paths,
    _destination_relative_path,
)


class DesktopDashboardHelperTests(unittest.TestCase):
    def test_job_status_prioritizes_running(self):
        self.assertEqual(_job_status({"running": {"pid": 1}, "pending": True}), "Running")

    def test_job_status_pending(self):
        self.assertEqual(_job_status({"pending": True}), "Pending / retry")

    def test_job_status_success(self):
        self.assertEqual(_job_status({"last_result": "success"}), "Completed")

    def test_job_status_failure(self):
        self.assertEqual(_job_status({"last_result": "failed"}), "Needs attention")

    @patch("universal_backup.desktop.subprocess.run")
    def test_systemctl_uses_user_service(self, run):
        run.return_value = SimpleNamespace(returncode=0, stdout="active", stderr="")
        result = _systemctl("is-active")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(run.call_args.args[0], ["systemctl", "--user", "is-active", "universal-backup.service"])


    def test_wizard_next_moves_forward_after_validation(self):
        class DummyValue:
            def __init__(self):
                self.value = ""
            def set(self, value):
                self.value = value

        class DummyWidget:
            def __init__(self):
                self.manager = ""
                self.config = {}
                self.raised = False
            def configure(self, **kwargs):
                self.config.update(kwargs)
            def pack(self, **kwargs):
                self.manager = "pack"
            def pack_forget(self):
                self.manager = ""
            def winfo_manager(self):
                return self.manager
            def tkraise(self):
                self.raised = True

        editor = JobEditor.__new__(JobEditor)
        editor.step_titles = ("General & Schedule", "Sources", "Destination", "Resources")
        editor.step_pages = tuple(DummyWidget() for _ in range(4))
        editor.step_buttons = [DummyWidget() for _ in range(4)]
        editor.previous_button = DummyWidget()
        editor.next_button = DummyWidget()
        editor.save_button = DummyWidget()
        editor.error_var = DummyValue()
        editor.current_step = 0
        editor.max_unlocked_step = 0
        editor._validate_step = lambda _step: None

        editor.next_step()

        self.assertEqual(editor.current_step, 1)
        self.assertEqual(editor.max_unlocked_step, 1)
        self.assertTrue(editor.step_pages[1].raised)

    def test_wizard_next_stays_on_step_when_validation_fails(self):
        class DummyValue:
            def __init__(self):
                self.value = ""
            def set(self, value):
                self.value = value

        class DummyWidget:
            def __init__(self):
                self.manager = ""
                self.config = {}
            def configure(self, **kwargs):
                self.config.update(kwargs)
            def pack(self, **kwargs):
                self.manager = "pack"
            def pack_forget(self):
                self.manager = ""
            def winfo_manager(self):
                return self.manager
            def tkraise(self):
                pass

        editor = JobEditor.__new__(JobEditor)
        editor.step_titles = ("General & Schedule", "Sources", "Destination", "Resources")
        editor.step_pages = tuple(DummyWidget() for _ in range(4))
        editor.step_buttons = [DummyWidget() for _ in range(4)]
        editor.previous_button = DummyWidget()
        editor.next_button = DummyWidget()
        editor.save_button = DummyWidget()
        editor.error_var = DummyValue()
        editor.current_step = 0
        editor.max_unlocked_step = 0
        def invalid(_step):
            raise ValueError("Job name is required")
        editor._validate_step = invalid

        editor.next_step()

        self.assertEqual(editor.current_step, 0)
        self.assertEqual(editor.max_unlocked_step, 0)
        self.assertEqual(editor.error_var.value, "Job name is required")

    def test_wizard_revalidates_when_clicking_an_unlocked_future_step(self):
        class DummyValue:
            def __init__(self):
                self.value = ""
            def set(self, value):
                self.value = value
        class DummyWidget:
            def __init__(self):
                self.manager = ""
                self.config = {}
                self.raised = False
            def configure(self, **kwargs):
                self.config.update(kwargs)
            def pack(self, **kwargs):
                self.manager = "pack"
            def pack_forget(self):
                self.manager = ""
            def winfo_manager(self):
                return self.manager
            def tkraise(self):
                self.raised = True

        editor = JobEditor.__new__(JobEditor)
        editor.step_titles = ("General & Schedule", "Sources", "Destination", "Resources")
        editor.step_pages = tuple(DummyWidget() for _ in range(4))
        editor.step_buttons = [DummyWidget() for _ in range(4)]
        editor.previous_button = DummyWidget()
        editor.next_button = DummyWidget()
        editor.save_button = DummyWidget()
        editor.error_var = DummyValue()
        editor.current_step = 0
        editor.max_unlocked_step = 1
        def invalid(_step):
            raise ValueError("Schedule is invalid")
        editor._validate_step = invalid

        self.assertFalse(editor.show_step(1))
        self.assertEqual(editor.current_step, 0)
        self.assertEqual(editor.error_var.value, "Schedule is invalid")

    def test_wizard_cannot_skip_unvalidated_steps(self):
        class DummyValue:
            def set(self, _value):
                pass
        class DummyWidget:
            def __init__(self):
                self.manager = ""
                self.config = {}
                self.raised = False
            def configure(self, **kwargs):
                self.config.update(kwargs)
            def pack(self, **kwargs):
                self.manager = "pack"
            def pack_forget(self):
                self.manager = ""
            def winfo_manager(self):
                return self.manager
            def tkraise(self):
                self.raised = True

        editor = JobEditor.__new__(JobEditor)
        editor.step_titles = ("General & Schedule", "Sources", "Destination", "Resources")
        editor.step_pages = tuple(DummyWidget() for _ in range(4))
        editor.step_buttons = [DummyWidget() for _ in range(4)]
        editor.previous_button = DummyWidget()
        editor.next_button = DummyWidget()
        editor.save_button = DummyWidget()
        editor.error_var = DummyValue()
        editor.current_step = 0
        editor.max_unlocked_step = 0

        self.assertFalse(editor.show_step(2))
        self.assertEqual(editor.current_step, 0)
        self.assertTrue(editor.show_step(0))

    def test_wizard_previous_returns_to_prior_step(self):
        class DummyValue:
            def set(self, _value):
                pass
        class DummyWidget:
            def __init__(self):
                self.manager = ""
                self.config = {}
                self.raised = False
            def configure(self, **kwargs):
                self.config.update(kwargs)
            def pack(self, **kwargs):
                self.manager = "pack"
            def pack_forget(self):
                self.manager = ""
            def winfo_manager(self):
                return self.manager
            def tkraise(self):
                self.raised = True

        editor = JobEditor.__new__(JobEditor)
        editor.step_titles = ("General & Schedule", "Sources", "Destination", "Resources")
        editor.step_pages = tuple(DummyWidget() for _ in range(4))
        editor.step_buttons = [DummyWidget() for _ in range(4)]
        editor.previous_button = DummyWidget()
        editor.next_button = DummyWidget()
        editor.save_button = DummyWidget()
        editor.error_var = DummyValue()
        editor.current_step = 2
        editor.max_unlocked_step = 2

        editor.previous_step()

        self.assertEqual(editor.current_step, 1)
        self.assertTrue(editor.step_pages[1].raised)

    def test_editor_cancel_discards_changes(self):
        class DummyWindow:
            def __init__(self):
                self.destroyed = False

            def destroy(self):
                self.destroyed = True

        editor = JobEditor.__new__(JobEditor)
        editor.result = ("unsaved-job", {"name": "Unsaved"})
        editor.window = DummyWindow()

        editor.cancel()

        self.assertIsNone(editor.result)
        self.assertTrue(editor.window.destroyed)


    def test_local_source_picker_accepts_independent_folders(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            first = base / "Documents"
            second = base / "Pictures"
            first.mkdir()
            second.mkdir()
            result = _validate_local_source_paths([first, second])
            self.assertEqual(result, [first, second])

    def test_local_source_picker_rejects_parent_and_child(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / "Media"
            child = parent / "Movies"
            child.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "overlap"):
                _validate_local_source_paths([parent, child])

    def test_local_source_picker_rejects_duplicate_folder(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "Documents"
            folder.mkdir()
            with self.assertRaisesRegex(ValueError, "overlap"):
                _validate_local_source_paths([folder, folder])

    def test_local_source_picker_rejects_filesystem_root(self):
        with self.assertRaisesRegex(ValueError, "filesystem or virtual system root"):
            _validate_local_source_paths(["/"])

    def test_local_source_picker_rejects_symlinked_folder(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "real"
            link = Path(td) / "linked"
            target.mkdir()
            link.symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symbolic links"):
                _validate_local_source_paths([link])

    def test_destination_picker_returns_path_relative_to_selected_drive(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            mount = Path(td) / "drive"
            folder = mount / "Backups" / "Documents"
            folder.mkdir(parents=True)
            self.assertEqual(_destination_relative_path(folder, mount), "Backups/Documents")

    def test_destination_picker_rejects_symlinked_folder(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            mount = Path(td) / "drive"
            target = mount / "real"
            link = mount / "linked"
            target.mkdir(parents=True)
            link.symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symbolic links"):
                _destination_relative_path(link, mount)

    def test_destination_picker_rejects_drive_root(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            mount = Path(td) / "drive"
            mount.mkdir()
            with self.assertRaisesRegex(ValueError, "drive root"):
                _destination_relative_path(mount, mount)

    def test_destination_picker_rejects_folder_outside_selected_drive(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            mount = Path(td) / "drive"
            outside = Path(td) / "outside"
            mount.mkdir()
            outside.mkdir()
            with self.assertRaisesRegex(ValueError, "outside"):
                _destination_relative_path(outside, mount)


if __name__ == "__main__":
    unittest.main()


class TermuxDesktopBoundaryTests(unittest.TestCase):
    def test_gui_entrypoint_refuses_termux_environment(self):
        from unittest.mock import patch
        from universal_backup.desktop import main
        with patch.dict("os.environ", {"TERMUX_VERSION":"0.118", "PREFIX":"/data/data/com.termux/files/usr"}):
            with patch("universal_backup.desktop.tk.Tk") as tk_root:
                self.assertEqual(main(), 2)
                tk_root.assert_not_called()
