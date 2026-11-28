import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from universal_backup.devices import Device
from universal_backup.manager import JobManager, _android_staging_parent
from universal_backup.scheduler import SchedulerState


class FakeInventory:
    def __init__(self, devices):
        self.devices = devices

    def storage(self):
        return list(self.devices)


class ManagerTests(unittest.TestCase):
    def test_local_missing_source_keeps_job_pending(self):
        with tempfile.TemporaryDirectory() as td:
            state = SchedulerState(Path(td) / "state.json")
            job = {
                "id": "missing-source",
                "source": {"type": "local", "entries": [{"name": "data", "path": str(Path(td) / "absent")}]},
                "destination": {"device": {"uuid": "USB-UUID"}, "path": "Backups"},
                "schedule": {"interval": "1d", "mode": "prompt"},
            }
            decision = JobManager(state).evaluate([job], [])
            self.assertEqual(decision[0]["status"], "waiting_for_device")
            self.assertIn("source:data", decision[0]["missing"])
            self.assertTrue(state.status(job)["pending"])

    def test_ready_local_job_matches_uuid_and_existing_source(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "source"
            mount = Path(td) / "usb"
            source.mkdir()
            mount.mkdir()
            state = SchedulerState(Path(td) / "state.json")
            job = {
                "id": "ready",
                "source": {"type": "local", "entries": [{"name": "data", "path": str(source)}]},
                "destination": {"device": {"uuid": "USB-UUID"}, "path": "Backups"},
                "schedule": {"interval": "1d", "mode": "prompt"},
            }
            device = Device("storage", "filesystem_uuid", "USB-UUID", "USB", str(mount),
                            {"system": False, "removable": True})
            decision = JobManager(state).evaluate([job], [device])
            self.assertEqual(decision[0]["status"], "ready")

    def _job_and_decision(self, td, destination_path="Backups"):
        base = Path(td)
        source = base / "source"
        mount = base / "usb"
        source.mkdir()
        mount.mkdir()
        state = SchedulerState(base / "state.json")
        job = {
            "id": "mount-check",
            "source": {"type": "local", "entries": [{"name": "data", "path": str(source)}]},
            "destination": {"device": {"uuid": "USB-UUID"}, "path": destination_path},
            "schedule": {"interval": "1d", "mode": "prompt"},
        }
        device = Device("storage", "filesystem_uuid", "USB-UUID", "USB", str(mount),
                        {"system": False, "removable": True})
        decision = {"job": job, "status": "ready", "destination": device}
        return state, job, mount, device, decision

    @staticmethod
    def _findmnt_runner(mount, uuid="USB-UUID", nested=None, submounts=()):
        def runner(args, **kwargs):
            if "--target" not in args:
                targets = [str(mount), *(str(path) for path in submounts)]
                if nested is not None:
                    targets.append(str(nested[0]))
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"filesystems": [{"target": path} for path in targets]}),
                    stderr="",
                )
            target = Path(args[args.index("--target") + 1])
            if nested is not None and target == nested[0]:
                reported_target, reported_uuid = nested
            else:
                reported_target, reported_uuid = mount, uuid
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"filesystems": [{"target": str(reported_target), "uuid": reported_uuid}]}),
                stderr="",
            )
        return runner


    def test_evaluate_skips_disabled_jobs(self):
        with tempfile.TemporaryDirectory() as td:
            state = SchedulerState(Path(td) / "state.json")
            manager = JobManager(state)
            disabled_job = {"id": "disabled", "enabled": False}
            with patch.object(state, "status", side_effect=AssertionError("disabled job was evaluated")):
                self.assertEqual(manager.evaluate([disabled_job], []), [])
            self.assertFalse(state.path.exists())

    def test_run_refuses_disabled_job_before_device_access(self):
        with tempfile.TemporaryDirectory() as td:
            state = SchedulerState(Path(td) / "state.json")
            job = {
                "id": "disabled-run",
                "enabled": False,
                "source": {"type": "local", "entries": []},
                "destination": {"device": {"uuid": "USB-UUID"}, "path": "Backups"},
            }
            decision = {"job": job, "status": "ready"}
            manager = JobManager(state, inventory=FakeInventory([]))
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "job is disabled"):
                    manager.run(decision)
            backup_call.assert_not_called()
            self.assertFalse(state.path.exists())

    def test_run_rechecks_uuid_before_calling_backup(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            manager = JobManager(
                state,
                inventory=FakeInventory([device]),
                mount_runner=self._findmnt_runner(mount, uuid="WRONG-UUID"),
            )
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "UUID does not match"):
                    manager.run(decision)
            backup_call.assert_not_called()
            self.assertFalse((mount / "Backups").exists())

    def test_run_refuses_destination_filesystem_that_is_missing(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            manager = JobManager(state, inventory=FakeInventory([]), mount_runner=self._findmnt_runner(mount))
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "not currently available"):
                    manager.run(decision)
            backup_call.assert_not_called()
            self.assertFalse((mount / "Backups").exists())

    def test_run_refuses_destination_inside_a_different_nested_mount(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            nested_mount = mount / "Backups"
            nested_mount.mkdir()
            manager = JobManager(
                state,
                inventory=FakeInventory([device]),
                mount_runner=self._findmnt_runner(mount, nested=(nested_mount, "OTHER-UUID")),
            )
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "different filesystem"):
                    manager.run(decision)
            backup_call.assert_not_called()

    def test_run_refuses_nested_mount_below_destination_root(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            nested_mount = mount / "Backups" / "mounted-subdirectory"
            nested_mount.mkdir(parents=True)
            manager = JobManager(
                state,
                inventory=FakeInventory([device]),
                mount_runner=self._findmnt_runner(mount, submounts=[nested_mount]),
            )
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "nested mountpoint"):
                    manager.run(decision)
            backup_call.assert_not_called()

    def test_run_refuses_mountpoint_at_destination_root_even_with_same_uuid(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            nested_mount = mount / "Backups"
            nested_mount.mkdir()
            manager = JobManager(
                state,
                inventory=FakeInventory([device]),
                mount_runner=self._findmnt_runner(mount, submounts=[nested_mount]),
            )
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "intersects a nested mountpoint"):
                    manager.run(decision)
            backup_call.assert_not_called()

    def test_run_refuses_intermediate_mountpoint_above_destination_root(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            job["destination"]["path"] = "Backups/Subdirectory"
            intermediate_mount = mount / "Backups"
            intermediate_mount.mkdir()
            manager = JobManager(
                state,
                inventory=FakeInventory([device]),
                mount_runner=self._findmnt_runner(mount, submounts=[intermediate_mount]),
            )
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "intersects a nested mountpoint"):
                    manager.run(decision)
            backup_call.assert_not_called()

    def test_run_uses_fresh_mountpoint_from_inventory(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, old_mount, old_device, decision = self._job_and_decision(td)
            new_mount = Path(td) / "usb-new"
            new_mount.mkdir()
            new_device = Device("storage", "filesystem_uuid", "USB-UUID", "USB", str(new_mount),
                                {"system": False, "removable": True})
            manager = JobManager(
                state,
                inventory=FakeInventory([new_device]),
                mount_runner=self._findmnt_runner(new_mount),
            )
            with patch("universal_backup.manager.backup_inventory", return_value="V000001") as backup_call:
                self.assertEqual(manager.run(decision), "V000001")
            backup_call.assert_called_once()
            self.assertEqual(backup_call.call_args.args[1], new_mount / "Backups")
            self.assertFalse((old_mount / "Backups").exists())

    def test_run_refuses_when_mountpoint_is_covered_by_another_mount(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            runner = self._findmnt_runner(mount)
            def covered_runner(args, **kwargs):
                result = runner(args, **kwargs)
                target = Path(args[args.index("--target") + 1])
                if target == mount:
                    result.stdout = json.dumps({"filesystems": [{"target": "/", "uuid": "USB-UUID"}]})
                return result
            manager = JobManager(
                state,
                inventory=FakeInventory([device]),
                mount_runner=covered_runner,
            )
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "no longer mounted"):
                    manager.run(decision)
            backup_call.assert_not_called()
            self.assertFalse((mount / "Backups").exists())

    def test_run_refuses_destination_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            state, job, mount, device, decision = self._job_and_decision(td)
            outside = Path(td) / "outside"
            outside.mkdir()
            (mount / "Backups").symlink_to(outside, target_is_directory=True)
            manager = JobManager(
                state,
                inventory=FakeInventory([device]),
                mount_runner=self._findmnt_runner(mount),
            )
            with patch("universal_backup.manager.backup_inventory") as backup_call:
                with self.assertRaisesRegex(RuntimeError, "symbolic link"):
                    manager.run(decision)
            backup_call.assert_not_called()
            self.assertEqual(list(outside.iterdir()), [])


    def test_android_incremental_inventory_uses_shared_repository_and_destination_staging(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mount = base / "usb"
            mount.mkdir()
            state = SchedulerState(base / "state.json")
            job = {
                "id": "android-job",
                "source": {
                    "type": "android",
                    "device_id": "SERIAL",
                    "entries": [{"name": "DCIM", "path": "/storage/emulated/0/DCIM"}],
                },
                "destination": {
                    "device": {"uuid": "USB-UUID"},
                    "path": "Backups/Phone",
                    "repository": ".universal-backup/repository",
                },
                "schedule": {"interval": "1d", "mode": "prompt"},
            }
            device = Device("storage", "filesystem_uuid", "USB-UUID", "USB", str(mount),
                            {"system": False, "removable": True})
            decision = {"job": job, "status": "ready", "destination": device}
            manager = JobManager(
                state, inventory=FakeInventory([device]), mount_runner=self._findmnt_runner(mount)
            )
            inventory = {
                "files": {"DCIM/photo.jpg": {
                    "sha256": "a" * 64, "size": 4, "mtime_ns": 1_000_000_000, "mode": 0o644,
                }},
                "directories": [],
            }
            expected_stage_parent = mount / ".universal-backup-staging"
            expected_repository = mount / ".universal-backup/repository"
            pulled = {}

            def fake_scan(serial, entries):
                self.assertEqual(serial, "SERIAL")
                self.assertEqual(entries, job["source"]["entries"])
                return inventory

            def fake_backup_inventory(sources, root, job_id, found, fetcher, **kwargs):
                self.assertEqual(sources, [("DCIM", "/storage/emulated/0/DCIM")])
                self.assertEqual(Path(root), mount / "Backups/Phone")
                self.assertEqual(job_id, "android-job")
                self.assertEqual(found, inventory)
                self.assertEqual(Path(kwargs["object_root"]), expected_repository)
                self.assertEqual(Path(kwargs["staging_parent"]), expected_stage_parent)
                kwargs["staging_parent"] = Path(kwargs["staging_parent"])
                target = expected_stage_parent / "one-file.tmp"
                target.write_bytes(b"")
                fetcher("DCIM/photo.jpg", inventory["files"]["DCIM/photo.jpg"], target)
                pulled["target"] = target
                target.unlink(missing_ok=True)
                return "V000001"

            with patch("universal_backup.providers.scan_adb_sources", side_effect=fake_scan) as scan_call:
                with patch("universal_backup.manager.backup_inventory", side_effect=fake_backup_inventory) as backup_call:
                    with patch("universal_backup.providers.pull_adb_file", side_effect=lambda serial, remote, target: (Path(target).write_bytes(b"file"), pulled.update(serial=serial, remote=remote, target=Path(target)))):
                        self.assertEqual(manager.run(decision), "V000001")

            scan_call.assert_called_once()
            backup_call.assert_called_once()
            self.assertEqual(pulled["serial"], "SERIAL")
            self.assertEqual(pulled["remote"], "/storage/emulated/0/DCIM/photo.jpg")
            self.assertFalse(expected_stage_parent.exists())

    def test_android_staging_rejects_symlink_parent(self):
        with tempfile.TemporaryDirectory() as td:
            mount = Path(td) / "usb"
            outside = Path(td) / "outside"
            mount.mkdir()
            outside.mkdir()
            (mount / ".universal-backup-staging").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(RuntimeError, "symbolic link"):
                _android_staging_parent(mount, "USB-UUID", self._findmnt_runner(mount))

    def test_android_staging_rejects_wrong_filesystem_uuid(self):
        with tempfile.TemporaryDirectory() as td:
            mount = Path(td) / "usb"
            mount.mkdir()
            with self.assertRaisesRegex(RuntimeError, "UUID does not match"):
                _android_staging_parent(mount, "USB-UUID", self._findmnt_runner(mount, uuid="WRONG-UUID"))
            self.assertFalse((mount / ".universal-backup-staging").exists())


if __name__ == "__main__":
    unittest.main()
