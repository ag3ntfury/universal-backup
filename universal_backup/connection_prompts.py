"""Per-device connection prompt cooldown state and terminal popup launcher."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile

from .scheduler import parse_interval


def _utcnow():
    return datetime.now(timezone.utc)


def _parse(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


class ConnectionPromptState:
    """Atomic per-device reminder state used by the desktop monitor service."""

    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.lock_path.open("a+")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        return lock

    def _load(self):
        if not self.path.exists():
            return {"schema": 1, "devices": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot read device prompt state: {exc}") from exc
        if data.get("schema") != 1 or not isinstance(data.get("devices"), dict):
            raise RuntimeError("invalid device prompt state")
        return data

    def _save(self, data):
        fd, temporary = tempfile.mkstemp(prefix=".device-prompts-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def claim(self, serial, label, *, at=None, stale_after=timedelta(minutes=20)):
        now = at or _utcnow()
        lock = self._locked()
        try:
            data = self._load()
            record = data["devices"].setdefault(serial, {})
            if record.get("configured") is True:
                return False
            next_prompt = _parse(record.get("next_prompt_at"))
            if next_prompt and now < next_prompt:
                return False
            opened = _parse(record.get("prompt_open_since"))
            if opened and now - opened < stale_after:
                return False
            record["prompt_open_since"] = now.isoformat()
            record["label"] = label
            data["devices"][serial] = record
            self._save(data)
            return True
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def release_claim(self, serial):
        lock = self._locked()
        try:
            data = self._load()
            record = data["devices"].setdefault(serial, {})
            record.pop("prompt_open_since", None)
            self._save(data)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()


    def mark_configured(self, serial, job_id=None):
        """Stop showing first-time setup prompts after an Android job is saved."""
        lock = self._locked()
        try:
            data = self._load()
            record = data["devices"].setdefault(serial, {})
            record["configured"] = True
            if job_id:
                record["job_ids"] = sorted(set(record.get("job_ids", [])) | {str(job_id)})
            record.pop("prompt_open_since", None)
            record.pop("next_prompt_at", None)
            record["configured_at"] = _utcnow().isoformat()
            self._save(data)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def reset(self, serial):
        """Allow first-time setup prompts for a device again."""
        lock = self._locked()
        try:
            data = self._load()
            if serial is None:
                data["devices"] = {}
            else:
                data["devices"].pop(serial, None)
            self._save(data)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def respond(self, serial, choice, *, decline_reminder="1d", skip_duration="15m", at=None):
        now = at or _utcnow()
        if choice == "no":
            delay = parse_interval(decline_reminder, 60)
        elif choice == "skip":
            delay = parse_interval(skip_duration, 60)
        elif choice == "yes":
            # The desktop editor opens next. Avoid prompting repeatedly while
            # the user is selecting folders and destination.
            delay = timedelta(days=1)
        else:
            raise ValueError("choice must be yes, no, or skip")
        lock = self._locked()
        try:
            data = self._load()
            record = data["devices"].setdefault(serial, {})
            record.pop("prompt_open_since", None)
            record["last_choice"] = choice
            record["last_response_at"] = now.isoformat()
            record["next_prompt_at"] = (now + delay).isoformat()
            self._save(data)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()


def launch_terminal_prompt(serial, label, state_file, decline_reminder="1d", skip_duration="15m"):
    """Open a small terminal window for YES / NO / SKIP 15 MIN."""
    module_command = [
        sys.executable, "-m", "universal_backup.cli", "device-prompt",
        "--serial", serial, "--label", label,
        "--state-file", str(Path(state_file).expanduser()),
        "--decline-reminder", decline_reminder,
        "--skip-duration", skip_duration,
    ]
    title = "Universal Backup — Android connected"
    terminal = shutil.which("gnome-terminal")
    if terminal:
        command = [terminal, "--window", f"--title={title}", "--geometry=76x22", "--", *module_command]
    else:
        terminal = shutil.which("ptyxis")
        if terminal:
            command = [terminal, "--new-window", f"--title={title}", "--", *module_command]
        else:
            terminal = shutil.which("kgx")
            if terminal:
                command = [terminal, f"--title={title}", "--", *module_command]
            else:
                terminal = shutil.which("x-terminal-emulator") or shutil.which("xterm")
                if not terminal:
                    raise RuntimeError("no supported terminal emulator found (gnome-terminal, ptyxis, kgx, x-terminal-emulator, or xterm)")
                command = [terminal, "-T", title, "-geometry", "76x22", "-e", *module_command]
    return subprocess.Popen(command, start_new_session=True)


def prompt_terminal(serial, label, state_file, decline_reminder="1d", skip_duration="15m", input_fn=input):
    """Render and collect a connection prompt; return the selected action."""
    print("\033[2J\033[H\033[40;32m", end="")
    print("+------------------------------------------------------------------+")
    print("|                         UNIVERSAL BACKUP                          |")
    print("+------------------------------------------------------------------+")
    print(f"|  ANDROID DEVICE DETECTED: {label[:38]:<38}|")
    print(f"|  ADB SERIAL: {serial[:49]:<49}|")
    print("|                                                                  |")
    print("|  Start backup setup now?                                         |")
    print("|                                                                  |")
    print("|  [Y] YES     [N] NO     [S] SKIP 15 MIN                           |")
    print("+------------------------------------------------------------------+")
    print("\033[0m", end="", flush=True)
    while True:
        answer = input_fn("Select YES / NO / SKIP 15 MIN [Y/N/S]: ").strip().casefold()
        if answer in ("y", "yes"):
            choice = "yes"
            break
        if answer in ("n", "no"):
            choice = "no"
            break
        if answer in ("s", "skip", "15"):
            choice = "skip"
            break
        print("Enter Y, N, or S.")
    state = ConnectionPromptState(state_file)
    state.respond(serial, choice, decline_reminder=decline_reminder, skip_duration=skip_duration)
    print({"yes": "Opening desktop backup setup…", "no": f"Cancelled. Ask again after {decline_reminder}.",
           "skip": f"Postponed for {skip_duration}."}[choice])
    return choice
