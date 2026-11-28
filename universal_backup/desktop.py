"""Tk desktop dashboard for Universal Backup.

The Add Job and Edit Job actions share one validated, multi-section editor.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import tkinter as tk
from pathlib import Path, PurePosixPath
from tkinter import messagebox, ttk

import yaml

from .config import load_job
from .devices import DeviceInventory
from .android import list_adb_directories, make_android_entries, validate_android_source_paths

APP = "Universal Backup"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "universal-backup" / "jobs"
STATE_FILE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "universal-backup" / "state.json"
REFRESH_MS = 5000
BG = "#090d0a"
PANEL = "#101710"
GREEN = "#64f078"
BLUE = "#79baff"
TEXT = "#d9f5dd"
MUTED = "#a9b9aa"


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args, "universal-backup.service"],
        text=True, capture_output=True, check=False,
    )


def _job_files():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return sorted([*CONFIG_DIR.glob("*.yaml"), *CONFIG_DIR.glob("*.yml")])


def _read_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"jobs": {}}
    except (OSError, ValueError, TypeError):
        return {"jobs": {}}


def _job_status(record: dict) -> str:
    if record.get("running"):
        return "Running"
    if record.get("pending"):
        return "Pending / retry"
    if record.get("last_result") == "success":
        return "Completed"
    if record.get("last_result") in ("failed", "interrupted"):
        return "Needs attention"
    return "Waiting for schedule"


def _safe_relative_path(value: str) -> str:
    """Normalize a destination-relative path and reject unsafe components."""
    raw = value.strip()
    if not raw:
        raise ValueError("Destination folder is required.")
    if "\x00" in raw or "\n" in raw or "\r" in raw or "\t" in raw:
        raise ValueError("Destination path cannot contain control characters.")
    # Accept either slash style, but always store POSIX-style relative paths.
    raw = raw.replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("Destination must be a relative path, not an absolute path.")
    parts = [part.strip() for part in raw.split("/") if part.strip() not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError("Destination path cannot be empty or contain '..'.")
    if any(part in (".", "..") for part in parts):
        raise ValueError("Destination path contains an unsafe component.")
    if any(any(ord(ch) < 32 for ch in part) for part in parts):
        raise ValueError("Destination path cannot contain control characters.")
    return "/".join(parts)



def _paths_overlap(left: Path, right: Path) -> bool:
    """Return True when either folder contains the other."""
    left = Path(left).resolve()
    right = Path(right).resolve()
    return left == right or left in right.parents or right in left.parents


def _validate_local_source_paths(paths):
    """Resolve local source folders and reject unsafe or overlapping selections."""
    resolved = []
    forbidden = (Path("/proc"), Path("/sys"), Path("/dev"))
    for raw_path in paths:
        candidate = Path(raw_path).expanduser()
        if not candidate.exists() or not candidate.is_dir():
            raise ValueError(f"Source folder does not exist or is not a directory:\n{candidate}")
        for component in (candidate, *candidate.parents):
            if component.is_symlink():
                raise ValueError(f"Source paths containing symbolic links are not allowed:\n{component}")
        path = candidate.resolve(strict=True)
        if path == Path("/") or any(path == blocked or blocked in path.parents for blocked in forbidden):
            raise ValueError(
                f"Select a folder below {path}, not a filesystem or virtual system root. "
                "Browse from Computer (/) and choose the specific folders to protect."
            )
        if any(_paths_overlap(path, previous) for previous in resolved):
            raise ValueError(
                f"Source folders overlap: {path}\n"
                "Choose either the parent folder or its subfolder, not both."
            )
        resolved.append(path)
    if not resolved:
        raise ValueError("Select at least one source folder.")
    return resolved


def _destination_relative_path(selected, mountpoint) -> str:
    """Return a safe destination path relative to its selected filesystem."""
    mount = Path(mountpoint).expanduser().resolve(strict=True)
    candidate = Path(selected).expanduser()
    for component in (candidate, *candidate.parents):
        if component.is_symlink():
            raise ValueError("Destination folders containing symbolic links are not allowed.")
        if component == mount:
            break
    try:
        folder = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("The selected destination folder is unavailable.") from exc
    if not folder.is_dir():
        raise ValueError("The selected destination is not a folder.")
    if folder == mount:
        raise ValueError("Choose a folder inside the destination drive, not the drive root itself.")
    if mount not in folder.parents:
        raise ValueError("The selected folder is outside the chosen destination drive.")
    return _safe_relative_path(folder.relative_to(mount).as_posix())


class FolderPicker:
    """Shared local/Android directory browser; destination mode stays local-only."""

    def __init__(self, parent, *, title, initial_path=None, devices=(), root_limit=None,
                 android_devices=()):
        self.result = None
        self.multiple = root_limit is None
        self.root_limit = Path(root_limit).expanduser().resolve(strict=True) if root_limit else None
        self.devices = list(devices or [])
        self.android_devices = list(android_devices or []) if self.multiple else []
        self.queued = []
        self.queue_backend = None
        self.queued_android_serial = None
        self._folder_rows = {}
        self._locations = {}
        self._android_locations = {}
        self.android_view = False
        self.android_serial = None
        self.android_label = None
        self.android_root = "/storage/emulated/0"
        self.android_path = self.android_root
        self.current = self._initial_directory(initial_path)

        self.window = tk.Toplevel(parent)
        self.window.title(title)
        self.window.transient(parent)
        self.window.geometry("900x620")
        self.window.minsize(760, 500)
        self.window.configure(bg=BG)
        self.window.protocol("WM_DELETE_WINDOW", self.cancel)
        self._build()
        self._build_locations()
        self._navigate(self.current)
        self.window.grab_set()
        self.window.focus_set()
        self.window.wait_window()

    def _initial_directory(self, initial_path):
        candidate = Path(initial_path or Path.home()).expanduser()
        if self.root_limit:
            try:
                resolved = candidate.resolve(strict=True)
                if resolved != self.root_limit and self.root_limit not in resolved.parents:
                    resolved = self.root_limit
                candidate = resolved
            except OSError:
                candidate = self.root_limit
        else:
            while not candidate.is_dir() and candidate != candidate.parent:
                candidate = candidate.parent
        return candidate.resolve(strict=True)

    def _build(self):
        heading = tk.Frame(self.window, bg=BG, padx=16, pady=12)
        heading.pack(fill="x")
        title = "SELECT SOURCE FOLDERS" if self.multiple else "SELECT DESTINATION FOLDER"
        accent = BLUE if self.multiple else GREEN
        tk.Label(heading, text=title, bg=BG, fg=accent,
                 font=("DejaVu Sans", 14, "bold")).pack(anchor="w")
        hint = (
            "Choose local folders or browse a connected Android device under Locations. "
            "Use Ctrl-click or Shift-click to select multiple folders; double-click to open."
            if self.multiple else
            f"Choose a folder inside {self.root_limit}. The drive root itself is not used as a backup folder."
        )
        tk.Label(heading, text=hint, bg=BG, fg=MUTED, justify="left", wraplength=850).pack(anchor="w", pady=(4, 0))

        body = tk.PanedWindow(self.window, orient="horizontal", bg=BG, sashwidth=6, relief="flat")
        body.pack(fill="both", expand=True, padx=14, pady=6)

        locations_frame = tk.LabelFrame(body, text="Locations", bg=BG, fg=accent, padx=6, pady=6)
        self.locations_tree = ttk.Treeview(locations_frame, show="tree", selectmode="browse", height=14)
        self.locations_tree.pack(fill="both", expand=True)
        self.locations_tree.bind("<<TreeviewSelect>>", self._location_selected)
        if self.multiple:
            ttk.Button(locations_frame, text="↻ Refresh Android devices",
                       command=self.refresh_android_devices).pack(fill="x", pady=(6, 0))
            self.android_status_var = tk.StringVar(value="Connect a phone with USB debugging enabled.")
            tk.Label(locations_frame, textvariable=self.android_status_var, bg=BG, fg=MUTED,
                     wraplength=195, justify="left").pack(fill="x", pady=(4, 0))
        body.add(locations_frame, minsize=185, width=220)

        folders_frame = tk.LabelFrame(body, text="Folders", bg=BG, fg=accent, padx=8, pady=6)
        toolbar = tk.Frame(folders_frame, bg=BG)
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Button(toolbar, text="↑ Up", command=self.go_up).pack(side="left")
        self.path_var = tk.StringVar(value="/")
        tk.Label(toolbar, textvariable=self.path_var, bg=BG, fg=TEXT,
                 anchor="w").pack(side="left", padx=10, fill="x", expand=True)
        columns = ("name", "path")
        self.folder_tree = ttk.Treeview(folders_frame, columns=columns, show="headings", selectmode="extended")
        self.folder_tree.heading("name", text="Folder")
        self.folder_tree.heading("path", text="Full path")
        self.folder_tree.column("name", width=210, minwidth=120, anchor="w")
        self.folder_tree.column("path", width=440, minwidth=220, anchor="w")
        self.folder_tree.pack(fill="both", expand=True)
        self.folder_tree.bind("<Double-1>", self._open_folder)
        self.status_var = tk.StringVar(value="")
        tk.Label(folders_frame, textvariable=self.status_var, bg=BG, fg=MUTED,
                 anchor="w").pack(fill="x", pady=(5, 0))
        body.add(folders_frame, minsize=470)

        footer = tk.Frame(self.window, bg=BG, padx=16, pady=10)
        footer.pack(fill="x")
        if self.multiple:
            queued_frame = tk.LabelFrame(footer, text="Selected source folders", bg=BG, fg=BLUE, padx=8, pady=6)
            queued_frame.pack(fill="x", pady=(0, 8))
            self.queued_list = tk.Listbox(queued_frame, height=4, selectmode="extended",
                                          bg=PANEL, fg=TEXT, selectbackground="#245b75",
                                          relief="flat", highlightthickness=1,
                                          highlightbackground="#44627b")
            self.queued_list.pack(fill="x", expand=True)
            actions = tk.Frame(footer, bg=BG)
            actions.pack(fill="x")
            ttk.Button(actions, text="Add highlighted", command=self.add_highlighted).pack(side="left")
            ttk.Button(actions, text="Add current folder", command=self.add_current).pack(side="left", padx=6)
            ttk.Button(actions, text="Remove selected", command=self.remove_queued).pack(side="left")
            ttk.Button(actions, text="Cancel", command=self.cancel).pack(side="right")
            ttk.Button(actions, text="Use selected folders", command=self.finish_sources).pack(side="right", padx=6)
        else:
            tk.Label(footer, text="Select a folder in the list, or use the current folder shown above.",
                     bg=BG, fg=MUTED).pack(side="left", fill="x", expand=True)
            ttk.Button(footer, text="Cancel", command=self.cancel).pack(side="right")
            ttk.Button(footer, text="Use selected folder", command=self.finish_destination).pack(side="right", padx=6)

    def _build_locations(self):
        self.locations_tree.delete(*self.locations_tree.get_children())
        self._locations.clear()
        self._android_locations.clear()
        locations = []
        if self.root_limit:
            locations.append(("Destination drive", self.root_limit))
        else:
            locations.extend((("Computer (/) ", Path("/")), ("Home", Path.home())))
            for device in self.devices:
                if device.kind != "storage" or not device.mountpoint:
                    continue
                path = Path(device.mountpoint)
                locations.append((f"{device.label} ({path})", path))
        seen = set()
        for label, path in locations:
            try:
                path = path.resolve(strict=True)
            except OSError:
                continue
            if path in seen or not path.is_dir():
                continue
            seen.add(path)
            iid = f"location-{len(self._locations)}"
            self._locations[iid] = path
            self.locations_tree.insert("", "end", iid=iid, text=label)

        if self.multiple:
            for device in self.android_devices:
                if getattr(device, "kind", None) != "android" or not getattr(device, "identifier", None):
                    continue
                serial = str(device.identifier)
                label = str(getattr(device, "label", "Android device"))
                iid = f"android-{len(self._android_locations)}"
                self._android_locations[iid] = (serial, label, self.android_root)
                self.locations_tree.insert("", "end", iid=iid,
                                           text=f"Android: {label} ({serial})")
            if not self.android_devices:
                self.android_status_var.set(
                    "No authorized Android device found. Unlock the phone, enable USB debugging, "
                    "accept the computer's RSA prompt, then refresh."
                )
            else:
                self.android_status_var.set(
                    f"{len(self._android_locations)} Android device(s) ready. Shared storage is browsable."
                )

        best = None
        for iid, path in self._locations.items():
            if self.current == path or path in self.current.parents:
                if best is None or len(path.parts) > len(self._locations[best].parts):
                    best = iid
        if best:
            self.locations_tree.selection_set(best)
            self.locations_tree.focus(best)

    def refresh_android_devices(self):
        if not self.multiple:
            return
        old_serial = self.android_serial
        old_path = self.android_path
        self.android_devices = list(DeviceInventory().android())
        self._build_locations()
        if self.android_view:
            available = next((item for item in self._android_locations.values() if item[0] == old_serial), None)
            if available:
                try:
                    self._navigate_android(old_serial, old_path, available[2])
                except Exception:
                    self._leave_android_view()
            else:
                self._leave_android_view()
                self._navigate(self.current)

    def _leave_android_view(self):
        self.android_view = False
        self.android_serial = None
        self.android_label = None

    def _location_selected(self, _event=None):
        selected = self.locations_tree.selection()
        if not selected:
            return
        iid = selected[0]
        if iid in self._android_locations:
            if self.queue_backend == "local":
                messagebox.showwarning(APP, "A job cannot mix local and Android source folders. Remove the local selections before switching source type.", parent=self.window)
                return
            serial, label, root = self._android_locations[iid]
            if self.queue_backend == "android" and serial != self.queued_android_serial:
                messagebox.showwarning(APP, "One backup job can use only one Android device. Remove the current selections before switching devices.", parent=self.window)
                return
            try:
                self._navigate_android(serial, root, root, label=label)
            except Exception as exc:
                self.status_var.set(f"Cannot open Android shared storage: {exc}")
            return

        if iid in self._locations:
            if self.queue_backend == "android":
                messagebox.showwarning(APP, "A job cannot mix Android and local source folders. Remove the Android selections before switching source type.", parent=self.window)
                return
            self._leave_android_view()
            self._navigate(self._locations[iid])

    def _navigate(self, path):
        path = Path(path).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            self.status_var.set(f"Cannot open folder: {exc}")
            return
        if not resolved.is_dir():
            self.status_var.set("The selected location is not a folder.")
            return
        if self.root_limit and resolved != self.root_limit and self.root_limit not in resolved.parents:
            self.status_var.set("Navigation cannot leave the selected destination drive.")
            return
        self.android_view = False
        self.current = resolved
        self.path_var.set(str(resolved))
        self.folder_tree.delete(*self.folder_tree.get_children())
        self._folder_rows.clear()
        try:
            entries = sorted(resolved.iterdir(), key=lambda item: (not item.is_dir(), item.name.casefold()))
            count = 0
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_dir():
                        continue
                    resolved_entry = entry.resolve(strict=True)
                    if self.multiple and any(
                        resolved_entry == blocked or blocked in resolved_entry.parents
                        for blocked in (Path("/proc"), Path("/sys"), Path("/dev"))
                    ):
                        continue
                    iid = f"folder-{count}"
                    self._folder_rows[iid] = resolved_entry
                    self.folder_tree.insert("", "end", iid=iid,
                                            values=(entry.name, str(resolved_entry)))
                    count += 1
                except OSError:
                    continue
            self.status_var.set(f"{count} folders • Double-click to open • Ctrl/Shift for multi-select")
        except OSError as exc:
            self.status_var.set(f"Cannot list this folder: {exc}")

    def _navigate_android(self, serial, path, root=None, *, label=None):
        from .android import list_adb_directories
        root = root or self.android_root
        folders = list_adb_directories(serial, path, root=root)
        self.android_view = True
        self.android_serial = serial
        self.android_label = label or self.android_label or "Android device"
        self.android_root = root
        self.android_path = path
        self.path_var.set(f"{self.android_label}: {path}")
        self.folder_tree.delete(*self.folder_tree.get_children())
        self._folder_rows.clear()
        for index, remote_path in enumerate(folders):
            name = PurePosixPath(remote_path).name
            iid = f"folder-{index}"
            self._folder_rows[iid] = remote_path
            self.folder_tree.insert("", "end", iid=iid, values=(name, remote_path))
        self.status_var.set(f"{len(folders)} folders • Android shared storage • Double-click to open")

    def _open_folder(self, event):
        iid = self.folder_tree.identify_row(event.y)
        path = self._folder_rows.get(iid)
        if path is not None:
            if self.android_view:
                try:
                    self._navigate_android(self.android_serial, path, self.android_root)
                except Exception as exc:
                    self.status_var.set(f"Cannot list Android folder: {exc}")
            else:
                self._navigate(path)

    def go_up(self):
        if self.android_view:
            current = PurePosixPath(self.android_path)
            root = PurePosixPath(self.android_root)
            if current == root or root not in current.parents:
                return
            parent = str(current.parent)
            try:
                self._navigate_android(self.android_serial, parent, self.android_root)
            except Exception as exc:
                self.status_var.set(f"Cannot open Android folder: {exc}")
            return
        if self.root_limit and self.current == self.root_limit:
            return
        parent = self.current.parent
        if parent != self.current:
            self._navigate(parent)

    def _queue_paths(self, paths):
        if self.queue_backend == "android":
            messagebox.showwarning(APP, "A job cannot mix local and Android source folders.", parent=self.window)
            return
        try:
            combined = _validate_local_source_paths([*self.queued, *paths])
        except (OSError, ValueError) as exc:
            messagebox.showwarning(APP, str(exc), parent=self.window)
            return
        self.queue_backend = "local"
        self.queued = [str(path) for path in combined]
        self._render_queue()

    def _queue_remote_paths(self, paths):
        if self.queue_backend == "local":
            messagebox.showwarning(APP, "A job cannot mix local and Android source folders.", parent=self.window)
            return
        try:
            combined = validate_android_source_paths([*self.queued, *paths], root=self.android_root)
        except (OSError, ValueError) as exc:
            messagebox.showwarning(APP, str(exc), parent=self.window)
            return
        self.queue_backend = "android"
        self.queued_android_serial = self.android_serial
        self.queued = list(combined)
        self._render_queue()

    def _render_queue(self):
        self.queued_list.delete(0, "end")
        for path in self.queued:
            self.queued_list.insert("end", path)

    def add_highlighted(self):
        paths = [self._folder_rows[iid] for iid in self.folder_tree.selection() if iid in self._folder_rows]
        if not paths:
            messagebox.showinfo(APP, "Select one or more folders first.", parent=self.window)
            return
        if self.android_view:
            self._queue_remote_paths(paths)
        else:
            self._queue_paths(paths)

    def add_current(self):
        if self.android_view:
            self._queue_remote_paths([self.android_path])
        else:
            self._queue_paths([self.current])

    def remove_queued(self):
        selected = list(self.queued_list.curselection())
        for index in reversed(selected):
            del self.queued[index]
        self._render_queue()
        if not self.queued:
            self.queue_backend = None
            self.queued_android_serial = None

    def finish_sources(self):
        if not self.queued:
            messagebox.showwarning(APP, "Add at least one source folder.", parent=self.window)
            return
        if self.queue_backend == "android":
            from .android import make_android_entries
            self.result = {
                "type": "android",
                "device_id": self.queued_android_serial,
                "entries": make_android_entries(self.queued),
            }
        else:
            self.result = list(self.queued)
        self.window.destroy()

    def finish_destination(self):
        selected = self.folder_tree.selection()
        chosen = self._folder_rows[selected[0]] if selected and selected[0] in self._folder_rows else self.current
        try:
            _destination_relative_path(chosen, self.root_limit)
        except (OSError, ValueError) as exc:
            messagebox.showwarning(APP, str(exc), parent=self.window)
            return
        self.result = str(chosen)
        self.window.destroy()

    def cancel(self):
        self.result = None
        self.window.destroy()



class JobEditor:
    """Modal editor for all supported local-job settings."""

    def __init__(self, parent, initial: dict | None = None, devices=None, preset_android_device=None):
        self.parent = parent
        self.initial = dict(initial or {})
        self.devices = list(devices or [])
        self.result = None
        self.window = tk.Toplevel(parent)
        self.window.title("Edit backup job" if initial else "Add backup job")
        self.window.transient(parent)
        self.window.geometry("780x760")
        self.window.minsize(680, 620)
        self.window.configure(bg=BG)
        self.window.protocol("WM_DELETE_WINDOW", self.cancel)

        self.name = tk.StringVar(value=self.initial.get("name", ""))
        self.enabled = tk.BooleanVar(value=self.initial.get("enabled", True))
        self.interval = tk.StringVar(value=self.initial.get("schedule", {}).get("interval", "7d"))
        self.mode = tk.StringVar(value=self.initial.get("schedule", {}).get("mode", "prompt"))
        self.skip_reminder = tk.StringVar(value=self.initial.get("schedule", {}).get("skip_reminder", "15m"))
        self.decline_reminder = tk.StringVar(value=self.initial.get("schedule", {}).get("decline_reminder", "1d"))
        self.destination_path = tk.StringVar(value=self.initial.get("destination", {}).get("path", ""))
        self.memory_high = tk.StringVar(value=str(self.initial.get("resources", {}).get("memory_high", "1G")))
        self.memory_max = tk.StringVar(value=str(self.initial.get("resources", {}).get("memory_max", "2G")))
        self.cpu_weight = tk.StringVar(value=str(self.initial.get("resources", {}).get("cpu_weight", 20)))
        self.io_weight = tk.StringVar(value=str(self.initial.get("resources", {}).get("io_weight", 20)))
        self.nice = tk.StringVar(value=str(self.initial.get("resources", {}).get("nice", 10)))
        self.ionice_class = tk.StringVar(value=str(self.initial.get("resources", {}).get("ionice_class", 3)))
        self.android_source = bool(preset_android_device) or self.initial.get("source", {}).get("type") == "android"
        self.android_device_id = preset_android_device or self.initial.get("source", {}).get("device_id")

        self.source_entries = []
        for entry in self.initial.get("source", {}).get("entries", []):
            self.source_entries.append({"name": str(entry.get("name", "")), "path": str(entry.get("path", ""))})
        if not self.source_entries and self.initial.get("source", {}).get("paths"):
            for index, path in enumerate(self.initial["source"]["paths"], 1):
                self.source_entries.append({"name": Path(str(path)).name or f"source-{index}", "path": str(path)})

        self._device_options = []
        self.device_var = tk.StringVar()
        self._prepare_devices()
        self._build()
        self.window.grab_set()
        self.window.focus_set()
        self.window.wait_window()

    def _prepare_devices(self):
        current_uuid = self.initial.get("destination", {}).get("device", {}).get("uuid")
        seen = set()
        for device in self.devices:
            if not device.mountpoint or (device.metadata or {}).get("system"):
                continue
            if not device.identifier or device.identifier in seen:
                continue
            seen.add(device.identifier)
            label = f"{device.label} — {device.mountpoint}  [UUID: {device.identifier}]"
            self._device_options.append((label, device.identifier, device.mountpoint))
        if current_uuid and current_uuid not in seen:
            label = f"Saved destination (currently unavailable)  [UUID: {current_uuid}]"
            self._device_options.append((label, current_uuid, None))
        selected = next((x[0] for x in self._device_options if x[1] == current_uuid), "")
        self.device_var.set(selected or (self._device_options[0][0] if self._device_options else ""))

    def _section(self, parent, title, subtitle=None, color=GREEN):
        frame = tk.LabelFrame(parent, text=title, bg=BG, fg=color, padx=12, pady=10)
        if subtitle:
            tk.Label(frame, text=subtitle, bg=BG, fg=MUTED, justify="left", anchor="w", wraplength=690).pack(fill="x", pady=(0, 8))
        return frame

    def _field(self, parent, label, variable, width=42):
        row = tk.Frame(parent, bg=BG)
        row.pack(fill="x", pady=4)
        tk.Label(row, text=label, bg=BG, fg=TEXT, width=23, anchor="w").pack(side="left")
        entry = ttk.Entry(row, textvariable=variable, width=width)
        entry.pack(side="left", fill="x", expand=True)
        return entry

    def _build(self):
        heading = tk.Frame(self.window, bg=BG, padx=18, pady=12)
        heading.pack(fill="x")
        tk.Label(heading, text="BACKUP JOB CONFIGURATION", bg=BG, fg=GREEN,
                 font=("DejaVu Sans", 14, "bold")).pack(anchor="w")
        tk.Label(heading, text="Configure sources, destination, schedule and resource limits.",
                 bg=BG, fg=MUTED).pack(anchor="w", pady=(3, 0))

        progress = tk.Frame(self.window, bg=BG, padx=16, pady=5)
        progress.pack(fill="x")
        self.step_titles = ("General & Schedule", "Sources", "Destination", "Resources")
        self.current_step = 0
        self.max_unlocked_step = 0
        self.step_buttons = []
        for index, title in enumerate(self.step_titles):
            button = ttk.Button(
                progress,
                text=f"{index + 1}. {title}",
                command=lambda step=index: self.show_step(step),
            )
            button.pack(side="left", padx=(0, 5))
            self.step_buttons.append(button)

        self.page_host = tk.Frame(self.window, bg=BG)
        self.page_host.pack(fill="both", expand=True, padx=14, pady=8)
        self.page_host.grid_rowconfigure(0, weight=1)
        self.page_host.grid_columnconfigure(0, weight=1)

        general = tk.Frame(self.page_host, bg=BG, padx=14, pady=12)
        sources = tk.Frame(self.page_host, bg=BG, padx=14, pady=12)
        destination = tk.Frame(self.page_host, bg=BG, padx=14, pady=12)
        advanced = tk.Frame(self.page_host, bg=BG, padx=14, pady=12)
        self.step_pages = (general, sources, destination, advanced)
        for page in self.step_pages:
            page.grid(row=0, column=0, sticky="nsew")

        box = self._section(general, "Job identity")
        box.pack(fill="x", pady=(0, 10))
        self._field(box, "Job name", self.name)
        tk.Checkbutton(box, text="Job enabled", variable=self.enabled, bg=BG, fg=TEXT,
                       activebackground=BG, activeforeground=GREEN, selectcolor=PANEL).pack(anchor="w", pady=5)

        box = self._section(general, "Backup schedule", "Intervals: 1m to 30d, or once for a single scheduled backup.")
        box.pack(fill="x")
        self._field(box, "Backup interval (e.g. 1d, 30m, once)", self.interval)
        row = tk.Frame(box, bg=BG)
        row.pack(fill="x", pady=5)
        tk.Label(row, text="When backup is due", bg=BG, fg=TEXT, width=23, anchor="w").pack(side="left")
        ttk.Combobox(row, textvariable=self.mode, values=("prompt", "auto"), state="readonly", width=18).pack(side="left")
        self._field(box, "Skip reminder", self.skip_reminder)
        self._field(box, "Ask again after NO", self.decline_reminder)

        box = self._section(
            sources, "SOURCE LOCATIONS",
            "Choose folders from this computer or one connected Android device. A job uses one source type at a time.", color=BLUE,
        )
        box.pack(fill="both", expand=True)
        source_hint = (
            "Android source: select the phone under Locations in Browse folders. Only shared storage is available; private app data is not included."
            if self.android_source else
            "Browse folders to select local directories or folders on an authorized Android device."
        )
        tk.Label(box, text=source_hint, bg=BG, fg=MUTED,
                 wraplength=680, justify="left").pack(anchor="w", pady=(0, 5))
        columns = ("alias", "path")
        self.source_tree = ttk.Treeview(box, columns=columns, show="headings", height=11, selectmode="extended")
        self.source_tree.heading("alias", text="Source name")
        self.source_tree.heading("path", text="Folder path")
        self.source_tree.column("alias", width=170, minwidth=110)
        self.source_tree.column("path", width=500, minwidth=250)
        self.source_tree.pack(fill="both", expand=True, pady=5)
        self._render_sources()
        buttons = tk.Frame(box, bg=BG)
        buttons.pack(fill="x", pady=6)
        ttk.Button(buttons, text="＋ Browse folders", command=self.add_source).pack(side="left")
        ttk.Button(buttons, text="Remove selected", command=self.remove_source).pack(side="left", padx=7)
        ttk.Button(buttons, text="Rename source", command=self.rename_source).pack(side="left")

        box = self._section(
            destination, "DESTINATION — BACKUP STORAGE",
            "Choose a mounted non-system drive and then browse to a folder on that drive. "
            "The job stores the filesystem UUID and a relative folder path.", color=GREEN,
        )
        box.pack(fill="x", pady=(0, 10))
        row = tk.Frame(box, bg=BG)
        row.pack(fill="x", pady=5)
        tk.Label(row, text="Destination drive", bg=BG, fg=TEXT, width=23, anchor="w").pack(side="left")
        choices = [item[0] for item in self._device_options]
        self.device_combo = ttk.Combobox(row, textvariable=self.device_var, values=choices,
                                         state="readonly" if choices else "disabled", width=68)
        self.device_combo.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Refresh drives", command=self.refresh_devices).pack(side="left", padx=(6, 0))
        folder_row = tk.Frame(box, bg=BG)
        folder_row.pack(fill="x", pady=5)
        tk.Label(folder_row, text="Folder on destination", bg=BG, fg=TEXT, width=23, anchor="w").pack(side="left")
        self.destination_entry = ttk.Entry(folder_row, textvariable=self.destination_path)
        self.destination_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(folder_row, text="Browse…", command=self.browse_destination).pack(side="left", padx=(6, 0))
        tk.Label(box, text="The browser stays inside the selected drive. You can also type a new relative folder name.",
                 bg=BG, fg=MUTED, wraplength=680, justify="left").pack(anchor="w", pady=(2, 0))
        if not choices:
            tk.Label(box, text="No eligible mounted destination drive detected. Connect a non-system drive and refresh.",
                     bg=BG, fg="#f0c66a", wraplength=680, justify="left").pack(anchor="w", pady=5)

        box = self._section(advanced, "Worker resource limits",
                            "Conservative defaults. These limits apply to backup workers, not the desktop dashboard.")
        box.pack(fill="x")
        self._field(box, "Memory high", self.memory_high)
        self._field(box, "Memory maximum", self.memory_max)
        self._field(box, "CPU weight (1–10000)", self.cpu_weight)
        self._field(box, "I/O weight (1–10000)", self.io_weight)
        self._field(box, "Process nice (-20–19)", self.nice)
        self._field(box, "I/O priority class (1–3)", self.ionice_class)
        tk.Label(advanced, text="SHA-256 integrity and post-backup verification are mandatory. Automatic pruning remains disabled.",
                 bg=BG, fg=MUTED, wraplength=680, justify="left").pack(anchor="w", pady=14)

        footer = tk.Frame(self.window, bg=BG, padx=18, pady=12)
        footer.pack(fill="x")
        self.error_var = tk.StringVar()
        tk.Label(footer, textvariable=self.error_var, bg=BG, fg="#ff9a8d",
                 justify="left", wraplength=520).pack(side="left", fill="x", expand=True)
        self.cancel_button = ttk.Button(footer, text="Cancel", command=self.cancel)
        self.cancel_button.pack(side="right")
        self.save_button = ttk.Button(footer, text="Save job", command=self.save)
        self.next_button = ttk.Button(footer, text="Next →", command=self.next_step)
        self.previous_button = ttk.Button(footer, text="← Previous", command=self.previous_step)
        self.step_pages[0].tkraise()
        self._update_step_navigation()

    def _update_step_navigation(self):
        """Refresh progress buttons and Previous/Next/Save visibility."""
        for index, button in enumerate(self.step_buttons):
            title = self.step_titles[index]
            prefix = "●" if index == self.current_step else str(index + 1)
            button.configure(
                text=f"{prefix} {title}",
                state="normal" if index <= self.max_unlocked_step else "disabled",
            )

        if self.current_step == 0:
            self.previous_button.pack_forget()
        else:
            if not self.previous_button.winfo_manager():
                self.previous_button.pack(side="right", padx=(0, 8))

        if self.current_step == len(self.step_pages) - 1:
            self.next_button.pack_forget()
            if not self.save_button.winfo_manager():
                self.save_button.pack(side="right", padx=(0, 8))
        else:
            self.save_button.pack_forget()
            if not self.next_button.winfo_manager():
                self.next_button.pack(side="right", padx=(0, 8))

    def show_step(self, step, *, validated=False):
        """Show an unlocked step, revalidating when the user moves forward."""
        if not isinstance(step, int) or step < 0 or step >= len(self.step_pages):
            return False
        if step > self.max_unlocked_step:
            return False
        if step > self.current_step and not validated:
            try:
                for leaving in range(self.current_step, step):
                    self._validate_step(leaving)
            except Exception as exc:
                self.error_var.set(str(exc))
                return False
        self.current_step = step
        self.step_pages[step].tkraise()
        self.error_var.set("")
        self._update_step_navigation()
        return True

    def _validate_step(self, step):
        """Validate only the fields belonging to the step being left."""
        if step == 0:
            name = self.name.get().strip()
            if not name:
                raise ValueError("Enter a job name before continuing.")
            if len(name) > 100 or any(ord(ch) < 32 for ch in name):
                raise ValueError("Job name is too long or contains control characters.")
            from .scheduler import parse_interval
            if self.interval.get().strip().casefold() != "once":
                parse_interval(self.interval.get().strip(), 60)
            parse_interval(self.skip_reminder.get().strip(), 60)
            parse_interval(self.decline_reminder.get().strip(), 60)
            if self.mode.get() not in ("prompt", "auto"):
                raise ValueError("Backup mode must be prompt or auto.")
            return

        if step == 1:
            if not self.source_entries:
                raise ValueError("Add at least one source folder before continuing.")
            names = [item["name"].strip() for item in self.source_entries]
            if any(not name for name in names) or len(names) != len(set(names)):
                raise ValueError("Source names must be non-empty and unique.")
            if self.android_source:
                if not self.android_device_id:
                    raise ValueError("Select an Android device for this source.")
                validate_android_source_paths((item["path"] for item in self.source_entries), root="/")
            else:
                paths = _validate_local_source_paths(item["path"] for item in self.source_entries)
                if len(paths) != len(self.source_entries):
                    raise ValueError("One or more source folders are invalid.")
            return

        if step == 2:
            selected = self._selected_device()
            if not selected:
                raise ValueError("Select a destination drive before continuing.")
            _label, _uuid, mountpoint = selected
            if not mountpoint:
                raise ValueError("The selected destination drive is currently unavailable.")
            mount = Path(mountpoint).expanduser().resolve(strict=True)
            if not mount.is_dir():
                raise ValueError("The selected destination drive is not a directory.")
            relative = _safe_relative_path(self.destination_path.get())
            candidate = mount / relative
            current = mount
            for part in Path(relative).parts:
                current = current / part
                if current.is_symlink():
                    raise ValueError("Destination path contains a symbolic link.")
            if self.source_entries and not self.android_source:
                destination_root = candidate.resolve(strict=False)
                for entry in self.source_entries:
                    if _paths_overlap(Path(entry["path"]), destination_root):
                        raise ValueError(
                            "A source folder overlaps the backup destination. "
                            "Choose a separate destination folder or source."
                        )
            return

        if step == 3:
            # Full resource validation is performed by _build_config() on Save.
            return

    def next_step(self):
        if self.current_step >= len(self.step_pages) - 1:
            return
        try:
            self._validate_step(self.current_step)
        except Exception as exc:
            self.error_var.set(str(exc))
            return
        self.max_unlocked_step = max(self.max_unlocked_step, self.current_step + 1)
        self.show_step(self.current_step + 1, validated=True)

    def previous_step(self):
        if self.current_step > 0:
            self.show_step(self.current_step - 1)

    def refresh_devices(self):
        current = self.device_var.get()
        self.devices = list(DeviceInventory().storage())
        self._device_options = []
        self._prepare_devices()
        values = [item[0] for item in self._device_options]
        self.device_combo.configure(values=values, state="readonly" if values else "disabled")
        if current in values:
            self.device_var.set(current)

    def add_source(self):
        """Browse local folders or folders on one authorized Android device."""
        initial_path = Path(self.source_entries[0]["path"]).parent if self.source_entries and not self.android_source else Path.home()
        try:
            android_devices = DeviceInventory().android()
        except Exception:
            android_devices = []
        picker = FolderPicker(
            self.window,
            title="Choose source folders",
            initial_path=initial_path,
            devices=self.devices,
            android_devices=android_devices,
        )
        if not picker.result:
            return

        if isinstance(picker.result, dict) and picker.result.get("type") == "android":
            serial = str(picker.result.get("device_id", ""))
            incoming = picker.result.get("entries", [])
            if self.source_entries and not self.android_source:
                messagebox.showwarning(
                    APP,
                    "This job already contains local source folders. Remove them before changing the job to an Android source.",
                    parent=self.window,
                )
                return
            if self.source_entries and self.android_device_id and serial != self.android_device_id:
                messagebox.showwarning(
                    APP,
                    "This job is already linked to a different Android device. Remove its source folders before selecting another device.",
                    parent=self.window,
                )
                return
            try:
                combined_paths = validate_android_source_paths(
                    [item["path"] for item in self.source_entries] + [item["path"] for item in incoming],
                    root="/",
                )
                incoming = make_android_entries(combined_paths[len(self.source_entries):])
            except (OSError, ValueError, KeyError) as exc:
                messagebox.showwarning(APP, str(exc), parent=self.window)
                return
            used = {item["name"] for item in self.source_entries}
            for item in incoming:
                base = item["name"]
                alias = base
                counter = 2
                while alias in used:
                    alias = f"{base}-{counter}"
                    counter += 1
                used.add(alias)
                self.source_entries.append({"name": alias, "path": item["path"]})
            self.android_source = True
            self.android_device_id = serial
        else:
            if self.source_entries and self.android_source:
                messagebox.showwarning(
                    APP,
                    "This job already contains Android source folders. Remove them before changing the job to local folders.",
                    parent=self.window,
                )
                return
            try:
                existing = [item["path"] for item in self.source_entries]
                selected = _validate_local_source_paths([*existing, *picker.result])
                new_paths = selected[len(existing):]
            except (OSError, ValueError) as exc:
                messagebox.showwarning(APP, str(exc), parent=self.window)
                return
            used = {item["name"] for item in self.source_entries}
            for path in new_paths:
                base = path.name or "source"
                alias = base
                counter = 2
                while alias in used:
                    alias = f"{base}-{counter}"
                    counter += 1
                used.add(alias)
                self.source_entries.append({"name": alias, "path": str(path)})
            self.android_source = False
            self.android_device_id = None
        self._render_sources()


    def _render_sources(self):
        for row in self.source_tree.get_children():
            self.source_tree.delete(row)
        for index, item in enumerate(self.source_entries):
            self.source_tree.insert("", "end", iid=str(index), values=(item["name"], item["path"]))

    def remove_source(self):
        selected = self.source_tree.selection()
        if not selected:
            return
        indexes = sorted((int(item) for item in selected), reverse=True)
        for index in indexes:
            del self.source_entries[index]
        self._render_sources()

    def rename_source(self):
        selected = self.source_tree.selection()
        if not selected:
            messagebox.showinfo(APP, "Select a source folder first.", parent=self.window)
            return
        index = int(selected[0])
        from tkinter import simpledialog
        name = simpledialog.askstring(APP, "Source name:", initialvalue=self.source_entries[index]["name"], parent=self.window)
        if name is None:
            return
        name = name.strip()
        if not name or any(ch in name for ch in ("/", "\\", "\x00")):
            messagebox.showerror(APP, "Enter a valid source name without path separators.", parent=self.window)
            return
        if any(i != index and item["name"] == name for i, item in enumerate(self.source_entries)):
            messagebox.showerror(APP, "Source names must be unique.", parent=self.window)
            return
        self.source_entries[index]["name"] = name
        self._render_sources()
        self.source_tree.selection_set(str(index))

    def browse_destination(self):
        selected = self._selected_device()
        if not selected:
            messagebox.showwarning(APP, "Select a destination drive first.", parent=self.window)
            return
        _, _uuid, mountpoint = selected
        if not mountpoint:
            messagebox.showwarning(APP, "The saved destination drive is currently unavailable.", parent=self.window)
            return
        mount = Path(mountpoint).resolve()
        current = mount
        raw_relative = self.destination_path.get().strip()
        if raw_relative:
            try:
                candidate = mount / _safe_relative_path(raw_relative)
                if candidate.is_dir() and not candidate.is_symlink():
                    current = candidate
                else:
                    while not candidate.is_dir() and candidate != mount:
                        candidate = candidate.parent
                    current = candidate
            except ValueError:
                current = mount
        picker = FolderPicker(
            self.window, title="Choose destination folder", initial_path=current,
            root_limit=mount,
        )
        if picker.result:
            try:
                relative = _destination_relative_path(picker.result, mount)
            except (OSError, ValueError) as exc:
                messagebox.showwarning(APP, str(exc), parent=self.window)
                return
            self.destination_path.set(relative)

    def _selected_device(self):
        return next((item for item in self._device_options if item[0] == self.device_var.get()), None)

    def _build_config(self):
        name = self.name.get().strip()
        if not name:
            raise ValueError("Enter a job name.")
        if len(name) > 100 or any(ord(ch) < 32 for ch in name):
            raise ValueError("Job name is too long or contains control characters.")

        original = self.initial
        if original:
            job_id = str(original["id"])
        else:
            job_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "backup-job"

        if not self.source_entries:
            raise ValueError("Add at least one source folder.")
        normalized = []
        names = set()
        if self.android_source:
            if not self.android_device_id:
                raise ValueError("Select an Android device and add at least one folder.")
            remote_paths = validate_android_source_paths((item["path"] for item in self.source_entries), root="/")
            for item, remote_path in zip(self.source_entries, remote_paths):
                alias = item["name"].strip()
                if not alias or alias in names:
                    raise ValueError("Source names must be non-empty and unique.")
                names.add(alias)
                normalized.append({"name": alias, "path": remote_path})
            source = {"type": "android", "device_id": self.android_device_id, "entries": normalized}
        else:
            resolved_paths = _validate_local_source_paths(item["path"] for item in self.source_entries)
            for item, path in zip(self.source_entries, resolved_paths):
                alias = item["name"].strip()
                if not alias or alias in names:
                    raise ValueError("Source names must be non-empty and unique.")
                names.add(alias)
                normalized.append({"name": alias, "path": str(path)})
            source = {"type": "local", "entries": normalized}

        selected_device = self._selected_device()
        if not selected_device:
            raise ValueError("Select a destination drive.")
        _, uuid, mountpoint = selected_device
        relative = _safe_relative_path(self.destination_path.get())

        if mountpoint and source.get("type") == "local":
            destination_root = (Path(mountpoint) / relative).resolve()
            for entry in source["entries"]:
                source_path = Path(entry["path"]).resolve()
                if _paths_overlap(source_path, destination_root):
                    raise ValueError(
                        "A source folder overlaps the backup destination. Choose a separate destination folder or source."
                    )

        try:
            cpu = int(self.cpu_weight.get())
            io_weight = int(self.io_weight.get())
            nice = int(self.nice.get())
            ionice = int(self.ionice_class.get())
        except ValueError as exc:
            raise ValueError("CPU weight, I/O weight, nice and I/O priority must be integers.") from exc
        if not 1 <= cpu <= 10000 or not 1 <= io_weight <= 10000:
            raise ValueError("CPU and I/O weights must be between 1 and 10000.")
        if not -20 <= nice <= 19:
            raise ValueError("Nice value must be between -20 and 19.")
        if ionice not in (1, 2, 3):
            raise ValueError("I/O priority class must be 1, 2 or 3.")

        config = dict(original)
        config.update({
            "id": job_id,
            "name": name,
            "enabled": bool(self.enabled.get()),
            "source": source,
            "destination": {
                "device": {"type": "storage", "identifier_type": "filesystem_uuid", "uuid": uuid},
                "path": relative,
                "repository": original.get("destination", {}).get("repository", ".universal-backup/repository"),
            },
            "schedule": {
                **dict(original.get("schedule", {})),
                "interval": self.interval.get().strip(),
                "mode": self.mode.get(),
                "skip_reminder": self.skip_reminder.get().strip(),
                "decline_reminder": self.decline_reminder.get().strip(),
            },
            "backup": {
                **dict(original.get("backup", {})),
                "integrity": "sha256",
                "verify_after_backup": True,
                "automatic_pruning": False,
            },
            "resources": {
                **dict(original.get("resources", {})),
                "memory_high": self.memory_high.get().strip(),
                "memory_max": self.memory_max.get().strip(),
                "cpu_weight": cpu,
                "io_weight": io_weight,
                "nice": nice,
                "ionice_class": ionice,
                "max_parallel_jobs": 1,
            },
        })
        return job_id, config

    def save(self):
        try:
            job_id, config = self._build_config()
            from .scheduler import parse_interval
            if config["schedule"]["interval"] != "once":
                parse_interval(config["schedule"]["interval"], 60)
            parse_interval(config["schedule"]["skip_reminder"], 60)
            parse_interval(config["schedule"]["decline_reminder"], 60)
            if config["schedule"]["mode"] not in ("prompt", "auto"):
                raise ValueError("Backup mode must be prompt or auto.")

            if not self.initial:
                existing_ids = {p.stem for p in _job_files()}
                if job_id in existing_ids:
                    raise ValueError("A job with this ID already exists. Choose a different job name.")

            # Validate with the production loader before handing it to the dashboard.
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix=".editor-check-", suffix=".yaml", dir=CONFIG_DIR)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    yaml.safe_dump(config, stream, sort_keys=False, allow_unicode=True)
                load_job(temp_path)
            finally:
                Path(temp_path).unlink(missing_ok=True)

            self.result = (job_id, config)
            self.window.destroy()
        except Exception as exc:
            self.error_var.set(str(exc))

    def cancel(self):
        """Close the editor without saving any changes."""
        self.result = None
        self.window.destroy()


class Dashboard:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP)
        self.root.geometry("1180x760")
        self.root.minsize(900, 600)
        self.root.configure(bg=BG)
        self.jobs_by_id: dict[str, dict] = {}
        self.files_by_id: dict[str, Path] = {}
        self.state_data: dict = {"jobs": {}}
        self.refresh_after = None
        self._configure_style()
        self._build()
        self.refresh()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        preset_device = os.environ.pop("UNIVERSAL_BACKUP_ANDROID_DEVICE", None)
        if preset_device:
            self.root.after(650, lambda serial=preset_device: self._open_editor(preset_android_device=serial))

    def _configure_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background=PANEL, foreground=TEXT, fieldbackground=PANEL, rowheight=30)
        style.configure("Treeview.Heading", background="#1a2b1c", foreground="#a5f3ad", padding=6)
        style.map("Treeview", background=[("selected", "#245b31")], foreground=[("selected", "#ffffff")])
        style.configure("TButton", padding=7)
        style.configure("TLabel", background=BG, foreground=TEXT)

    def _build(self):
        header = tk.Frame(self.root, bg=BG, padx=20, pady=16)
        header.pack(fill="x")
        tk.Label(header, text="UNIVERSAL BACKUP", bg=BG, fg=GREEN, font=("DejaVu Sans", 20, "bold")).pack(anchor="w")
        tk.Label(header, text="Scheduled • Verified • Recoverable", bg=BG, fg=MUTED, font=("DejaVu Sans", 10)).pack(anchor="w", pady=(3, 0))

        status_bar = tk.Frame(self.root, bg=BG, padx=20, pady=6)
        status_bar.pack(fill="x")
        self.scheduler_status = tk.StringVar(value="Checking scheduler…")
        self.status_label = tk.Label(status_bar, textvariable=self.scheduler_status, bg=BG, fg="#f0c66a", font=("DejaVu Sans", 10, "bold"))
        self.status_label.pack(side="left")
        ttk.Button(status_bar, text="Refresh now", command=self.refresh).pack(side="right")
        ttk.Button(status_bar, text="Open jobs folder", command=self.open_jobs).pack(side="right", padx=8)

        device_frame = tk.LabelFrame(self.root, text="Connected devices", bg=BG, fg="#a5f3ad", padx=10, pady=8)
        device_frame.pack(fill="x", padx=20, pady=(8, 10))
        self.devices_text = tk.StringVar(value="Scanning for storage drives and authorised Android devices…")
        tk.Label(device_frame, textvariable=self.devices_text, bg=BG, fg="#c5d5c7", justify="left", anchor="w", wraplength=1080).pack(fill="x")

        jobs_frame = tk.Frame(self.root, bg=BG, padx=20, pady=4)
        jobs_frame.pack(fill="both", expand=True)
        tk.Label(jobs_frame, text="BACKUP JOBS", bg=BG, fg=GREEN, font=("DejaVu Sans", 11, "bold")).pack(anchor="w", pady=(0, 8))
        columns = ("name", "enabled", "mode", "interval", "last", "status")
        self.tree = ttk.Treeview(jobs_frame, columns=columns, show="headings", selectmode="browse")
        definitions = [
            ("name", "Backup job", 220), ("enabled", "Enabled", 70),
            ("mode", "Mode", 85), ("interval", "Frequency", 90),
            ("last", "Last successful backup", 190), ("status", "Status", 150),
        ]
        for col, title, width in definitions:
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, minwidth=60, anchor="w")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.show_job_details)
        self.tree.bind("<Double-1>", lambda _event: self.edit_job())

        details = tk.LabelFrame(self.root, text="Selected job details", bg=BG, fg="#a5f3ad", padx=10, pady=7)
        details.pack(fill="x", padx=20, pady=(8, 4))
        self.details_text = tk.StringVar(value="Select a job to see its recent activity and any error details.")
        tk.Label(details, textvariable=self.details_text, bg=BG, fg="#c5d5c7", justify="left", anchor="w", wraplength=1080).pack(fill="x")

        controls = tk.Frame(self.root, bg=BG, padx=20, pady=12)
        controls.pack(fill="x")
        ttk.Button(controls, text="＋ Add job", command=self.add_job).pack(side="left")
        ttk.Button(controls, text="Run selected now", command=self.run_selected_now).pack(side="left", padx=7)
        ttk.Button(controls, text="Edit selected", command=self.edit_job).pack(side="left", padx=(7, 0))
        ttk.Button(controls, text="Enable / disable job", command=self.toggle_job).pack(side="left", padx=7)
        ttk.Button(controls, text="Remove selected", command=self.remove_job).pack(side="right")
        ttk.Button(controls, text="Pause scheduler", command=self.stop_scheduler).pack(side="right", padx=7)
        ttk.Button(controls, text="Enable scheduler", command=self.start_scheduler).pack(side="right")

        tk.Label(self.root, text="SHA-256 verification  •  One backup at a time  •  No automatic retention deletion", bg=BG, fg="#718273", pady=8).pack(fill="x")

    def refresh(self):
        if self.refresh_after is not None:
            try:
                self.root.after_cancel(self.refresh_after)
            except tk.TclError:
                pass
            self.refresh_after = None
        selected = self.tree.selection()
        selected_id = selected[0] if selected else None
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.jobs_by_id.clear()
        self.files_by_id.clear()
        self.state_data = _read_state()
        errors = []
        for path in _job_files():
            try:
                job = load_job(path)
                job_id = job["id"]
                if job_id in self.jobs_by_id:
                    errors.append(f"Duplicate job ID: {job_id}")
                    continue
                self.jobs_by_id[job_id] = job
                self.files_by_id[job_id] = path
                record = self.state_data.get("jobs", {}).get(job_id, {})
                last = record.get("last_success") or "Never"
                self.tree.insert("", "end", iid=job_id, values=(
                    job["name"], "Yes" if job["enabled"] else "No",
                    job["schedule"]["mode"], job["schedule"]["interval"],
                    last, _job_status(record),
                ))
            except Exception as exc:
                errors.append(f"{path.name}: {exc}")
        if selected_id and selected_id in self.jobs_by_id:
            self.tree.selection_set(selected_id)
            self.tree.focus(selected_id)
            self.show_job_details()
        elif not selected_id:
            self.details_text.set("Select a job to see its recent activity and any error details.")

        service = _systemctl("is-active")
        active = service.returncode == 0 and service.stdout.strip() == "active"
        self.scheduler_status.set("● Scheduler running" if active else "○ Scheduler paused")
        self.status_label.configure(fg="#65ed7c" if active else "#f0c66a")
        self._refresh_devices()
        if errors:
            self.details_text.set("Profile warnings: " + " | ".join(errors[:3]))
        self.refresh_after = self.root.after(REFRESH_MS, self.refresh)

    def _refresh_devices(self):
        try:
            devices = DeviceInventory().all()
            if not devices:
                self.devices_text.set("No mounted storage drives or authorised Android devices detected.")
                return
            lines = []
            for device in devices:
                if device.kind == "android":
                    lines.append(f"Android • {device.label} • ADB authorised")
                else:
                    meta = device.metadata or {}
                    flags = []
                    if meta.get("removable"):
                        flags.append("removable")
                    if meta.get("system"):
                        flags.append("system drive — not eligible as destination")
                    location = device.mountpoint or "not mounted"
                    lines.append(f"Storage • {device.label} • {location} • UUID {device.identifier} • {', '.join(flags) or 'fixed drive'}")
            self.devices_text.set("\n".join(lines[:8]))
        except Exception as exc:
            self.devices_text.set(f"Device scan unavailable: {exc}")

    def _selected_id(self):
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo(APP, "Select a backup job first.")
            return None
        return selected[0]

    def show_job_details(self, _event=None):
        selected = self.tree.selection()
        if not selected:
            return
        job_id = selected[0]
        job = self.jobs_by_id.get(job_id)
        if not job:
            return
        record = self.state_data.get("jobs", {}).get(job_id, {})
        source_type = job["source"]["type"]
        if source_type in ("local", "termux"):
            source_text = ", ".join(entry["path"] for entry in job["source"]["entries"])
        else:
            source_text = f"Android device {job['source'].get('device_id')} • " + ", ".join(entry["path"] for entry in job["source"]["entries"])
        lines = [f"Source: {source_text}",
                 f"Destination: UUID {job['destination']['device']['uuid']} → {job['destination']['path']}",
                 f"Last attempt: {record.get('last_attempt') or 'Never'}  |  Attempts: {record.get('attempt_count', 0)}",
                 f"Last result: {record.get('last_result') or 'Not run yet'}"]
        if record.get("last_error"):
            lines.append(f"Last error: {record['last_error']}")
        if record.get("running"):
            lines.append("A worker is marked as running. Detailed percentage progress is not available in this release.")
        self.details_text.set("\n".join(lines))

    def open_jobs(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(["xdg-open", str(CONFIG_DIR)])
        except OSError as exc:
            messagebox.showerror(APP, f"Could not open the jobs folder: {exc}")

    def _save_profile(self, job_id: str, config: dict):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        path = self.files_by_id.get(job_id, CONFIG_DIR / f"{job_id}.yaml")
        fd, temporary = tempfile.mkstemp(prefix=f".{job_id}-", suffix=".yaml", dir=CONFIG_DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                yaml.safe_dump(config, stream, sort_keys=False, allow_unicode=True)
                stream.flush()
                os.fsync(stream.fileno())
            load_job(temporary)
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except Exception as exc:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            messagebox.showerror(APP, f"The job profile was not saved because validation failed:\n{exc}")
            return False
        if config.get("source", {}).get("type") == "android":
            try:
                from .connection_prompts import ConnectionPromptState
                prompt_state_path = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "universal-backup" / "device-prompts.json"
                ConnectionPromptState(prompt_state_path).mark_configured(
                    config["source"]["device_id"], job_id
                )
            except Exception as exc:
                messagebox.showwarning(APP, f"Job saved, but the connection prompt state could not be updated: {exc}")
        service = _systemctl("is-active")
        if service.returncode == 0 and service.stdout.strip() == "active":
            messagebox.showinfo(APP, "Backup job saved. The running scheduler will load this profile automatically. No running backup was interrupted.")
        else:
            messagebox.showinfo(APP, "Backup job saved. No backup has started. Enable the scheduler when you are ready.")
        self.refresh()
        return True

    def _open_editor(self, job_id=None, preset_android_device=None):
        initial = None
        if job_id:
            try:
                raw = yaml.safe_load(self.files_by_id[job_id].read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("Job profile must contain a YAML mapping.")
                initial = raw
            except Exception as exc:
                messagebox.showerror(APP, f"Could not read the selected job profile:\n{exc}")
                return
        devices = DeviceInventory().storage()
        editor = JobEditor(
            self.root, initial=initial, devices=devices,
            preset_android_device=preset_android_device,
        )
        if editor.result is None:
            return
        new_id, config = editor.result
        if not initial:
            existing_ids = {job["id"] for job in self.jobs_by_id.values()}
            if new_id in existing_ids:
                messagebox.showerror(APP, "A job with this ID already exists. Choose a different name.")
                return
        self._save_profile(new_id, config)

    def add_job(self):
        self._open_editor()

    def run_selected_now(self):
        job_id = self._selected_id()
        if not job_id:
            return
        job = self.jobs_by_id[job_id]
        if not job["enabled"]:
            messagebox.showwarning(APP, "This backup job is disabled. Enable it before running manually.")
            return
        if not messagebox.askyesno(APP, f"Start a manual backup of '{job['name']}' now?", parent=self.root):
            return
        log_dir = STATE_FILE.parent / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{job_id}-manual.log"
        command = [
            sys.executable, "-m", "universal_backup.cli", "run",
            str(self.files_by_id[job_id]), "--state-file", str(STATE_FILE),
            "--force", "--yes",
        ]
        try:
            with log_path.open("a", encoding="utf-8") as stream:
                subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            messagebox.showinfo(APP, f"Manual backup started. Output log:\n{log_path}", parent=self.root)
        except OSError as exc:
            messagebox.showerror(APP, f"Could not start the backup worker:\n{exc}", parent=self.root)

    def edit_job(self):
        job_id = self._selected_id()
        if job_id:
            record = self.state_data.get("jobs", {}).get(job_id, {})
            if record.get("running"):
                messagebox.showwarning(APP, "This job is currently marked as running. Wait until it finishes before editing its profile.")
                return
            self._open_editor(job_id)

    def toggle_job(self):
        job_id = self._selected_id()
        if not job_id:
            return
        job = self.jobs_by_id[job_id]
        config = yaml.safe_load(self.files_by_id[job_id].read_text(encoding="utf-8"))
        config["enabled"] = not bool(job["enabled"])
        if self._save_profile(job_id, config):
            messagebox.showinfo(APP, f"Job '{job['name']}' is now {'enabled' if config['enabled'] else 'disabled'}.")

    def start_scheduler(self):
        if not any(job["enabled"] for job in self.jobs_by_id.values()):
            messagebox.showwarning(APP, "Enable at least one backup job before enabling the scheduler.")
            return
        result = _systemctl("enable", "--now")
        if result.returncode:
            messagebox.showerror(APP, result.stderr.strip() or "Could not enable the scheduler. Check the systemd user service installation.")
        self.refresh()

    def stop_scheduler(self):
        result = _systemctl("disable", "--now")
        if result.returncode:
            messagebox.showerror(APP, result.stderr.strip() or "Could not pause the scheduler.")
        self.refresh()

    def remove_job(self):
        job_id = self._selected_id()
        if not job_id:
            return
        record = self.state_data.get("jobs", {}).get(job_id, {})
        if record.get("running"):
            messagebox.showwarning(APP, "This job is marked as running. Wait for it to finish before removing its profile.")
            return
        job = self.jobs_by_id[job_id]
        if not messagebox.askyesno(APP, f"Remove the profile '{job['name']}'?\n\nThis does not delete any backup data or existing backup versions.", parent=self.root):
            return
        self.files_by_id[job_id].unlink(missing_ok=True)
        self.refresh()

    def close(self):
        if self.refresh_after is not None:
            try:
                self.root.after_cancel(self.refresh_after)
            except tk.TclError:
                pass
        self.root.destroy()


def main():
    if os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
        print("The Universal Backup desktop GUI is not available in Termux. Use the CLI commands.", file=sys.stderr)
        return 2
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Cannot open the desktop interface: {exc}", file=sys.stderr)
        return 2
    Dashboard(root)
    root.mainloop()
    return 0
