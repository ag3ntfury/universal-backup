import argparse
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

from .theme import banner, paint, GREEN, AMBER, RED
from .config import load_job, discover_jobs
from .devices import DeviceInventory
from .device_monitor import DeviceMonitor, format_device
from .scheduler import SchedulerState
from .manager import JobManager
from .devices import match_destination, match_android_source
from .resource_limits import run_limited
from .desktop_prompt import ask as desktop_ask, notify as desktop_notify
from .connection_prompts import ConnectionPromptState, launch_terminal_prompt, prompt_terminal
from .engine import rebuild_index, restore as restore_backup, verify as verify_backup
from . import __version__


EXIT_DISABLED = 4
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
DEFAULT_JOB_DIR = CONFIG_HOME / "universal-backup" / "jobs"
DEFAULT_PROMPT_STATE = STATE_HOME / "universal-backup" / "device-prompts.json"


def _state(path):
    return SchedulerState(Path(path).expanduser())

def _execute(config_path, state_path):
    job = load_job(config_path)
    if not job["enabled"]:
        print(paint(f"[DISABLED] {job['name']} is disabled; worker will not run.", AMBER), flush=True)
        return EXIT_DISABLED
    state = _state(state_path)
    devices = DeviceInventory().all()
    destination = match_destination(job, devices)
    source_device = match_android_source(job, devices) if job["source"]["type"] == "android" else True
    missing = []
    if destination is None:
        missing.append("destination")
    if source_device is None:
        missing.append("source")
    if job["source"]["type"] in ("local", "termux"):
        for entry in job["source"]["entries"]:
            source_path = Path(entry["path"]).expanduser()
            if not source_path.is_dir() or source_path.is_symlink():
                missing.append("source:" + entry["name"])
    if missing:
        state.failure(job["id"], "Worker could not find required " + ", ".join(missing))
        print(paint("[WAIT] Required " + ", ".join(missing) + " unavailable", AMBER))
        return 3
    decision = {"job": job, "status": "ready", "destination": destination}
    try:
        version = JobManager(state).run(decision)
        print(paint(f"[SUCCESS] {job['name']}: {version}", GREEN))
        return 0
    except Exception as exc:
        print(paint(f"[FAILED] {job['name']}: {exc}", RED), file=sys.stderr)
        return 2

def _reload_jobs(config_dir, current_jobs):
    """Load current profiles, retaining the last valid set on parse errors."""
    try:
        return discover_jobs(config_dir)
    except Exception as exc:
        print(paint(f"[CONFIG] Could not reload job profiles: {exc}. Keeping the last valid configuration.", AMBER), flush=True)
        return current_jobs


def _launch_worker(job, state_path):
    """Serialize all worker launches, persist intent, and reconcile worker state."""
    state_path = Path(state_path).expanduser()
    lock_path = state_path.with_suffix(state_path.suffix + ".worker.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(paint("[BUSY] Another Universal Backup worker is already running.", AMBER), flush=True)
            return 75

        config_path = job.get("_config_path")
        if not config_path:
            print(paint("[ERROR] Worker job has no configuration path.", RED), file=sys.stderr, flush=True)
            return 2
        current_job = load_job(config_path)
        if current_job["id"] != job["id"]:
            print(paint("[BLOCKED] Job identity changed after it was selected; reload the scheduler.", AMBER), flush=True)
            return 2
        if not current_job["enabled"]:
            print(paint(f"[DISABLED] {current_job['name']} was disabled before worker launch.", AMBER), flush=True)
            return EXIT_DISABLED
        job = current_job

        state = _state(state_path)
        state.begin(job["id"])
        env = dict(os.environ)
        env["UNIVERSAL_BACKUP_WORKER"] = "1"
        command = [
            sys.executable, "-m", "universal_backup.cli", "execute",
            job["_config_path"], "--state-file", str(state_path),
        ]
        code = run_limited(command, job.get("resources"), env=env)
        state.reload()
        if code == EXIT_DISABLED:
            # The profile may have been disabled after the parent preflight but
            # before the child loaded it. Clear the running marker without
            # converting an intentional disable into a failed backup.
            state.disabled(job["id"])
        elif code != 0:
            state.failure(job["id"], f"Worker exited with status {code}")
        return code


def _monitor_devices(args):
    prompt_state = ConnectionPromptState(args.prompt_state)
    # Existing enabled Android profiles mean first-time setup is complete.
    # Their recurring or one-time cadence is handled by the job scheduler.
    try:
        for configured_job in discover_jobs(args.config_dir):
            if configured_job["source"]["type"] == "android":
                prompt_state.mark_configured(
                    configured_job["source"]["device_id"], configured_job["id"]
                )
    except Exception as exc:
        print(paint(f"[CONFIG] Could not inspect configured Android jobs: {exc}", AMBER), flush=True)

    def report(event, device):
        color = AMBER if event == "disconnected" else GREEN
        print(paint(f"[{event.upper()}] {format_device(device)}", color), flush=True)

    def prompt_connected(devices):
        if not args.prompt:
            return
        for device in devices:
            if device.kind != "android":
                continue
            if not prompt_state.claim(device.identifier, device.label):
                continue
            try:
                if os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
                    choice = prompt_terminal(
                        device.identifier, device.label, args.prompt_state,
                        args.decline_reminder, args.skip_duration,
                    )
                    if choice == "yes":
                        print(paint("[CLI] Termux has no desktop GUI. Create a YAML job and use 'universal-backup run' or 'daemon'.", AMBER))
                else:
                    launch_terminal_prompt(
                        device.identifier, device.label, args.prompt_state,
                        args.decline_reminder, args.skip_duration,
                    )
                    print(paint(f"[PROMPT] Opened Android backup prompt for {device.label}.", GREEN), flush=True)
            except Exception as exc:
                prompt_state.release_claim(device.identifier)
                print(paint(f"[PROMPT] Could not open prompt for {device.label}: {exc}", AMBER), flush=True)

    print(paint("[MONITOR] Watching supported storage and authorised Android devices. Ctrl+C to stop."))
    if args.prompt:
        print(paint(
            f"[PROMPT] Android connection prompts enabled; NO reminder {args.decline_reminder}, "
            f"SKIP duration {args.skip_duration}.", GREEN
        ))
    DeviceMonitor(interval=args.interval).watch(
        report, emit_initial=not args.no_initial, tick_callback=prompt_connected
    )
    return 0


def _daemon(config_dir, state_path, poll_interval):
    # Stay alive when no profiles exist yet. This is important for the user
    # service: a job created later in the desktop GUI is picked up on reload.
    jobs = discover_jobs(config_dir)
    if not jobs:
        print(paint(f"[IDLE] No enabled YAML jobs in {config_dir}; waiting for profiles.", AMBER))
    state = _state(state_path)
    # Prevent two scheduler daemons from processing the same profile set.
    lock_path = Path(state_path).with_suffix(Path(state_path).suffix + ".daemon.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    daemon_lock = lock_path.open("a+")
    try:
        fcntl.flock(daemon_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        daemon_lock.close()
        raise RuntimeError("another Universal Backup scheduler is already running")

    recovered = state.recover_interrupted()
    if recovered:
        print(paint(f"[RECOVERY] Interrupted jobs returned to pending: {', '.join(recovered)}", AMBER))
    manager = JobManager(state)
    waiting_reported = set()
    print(paint(f"[SCHEDULER] Loaded {len(jobs)} enabled job(s). Polling every {poll_interval:g}s. Ctrl+C to stop."))
    try:
        while True:
            state.reload()
            # Reload desktop-managed profiles without restarting the daemon.
            # A malformed edit never replaces the last known-good job set.
            jobs = _reload_jobs(config_dir, jobs)
            devices = DeviceInventory().all()
            decisions = manager.evaluate(jobs, devices)
            for decision in decisions:
                job = decision["job"]
                if decision["status"] != "ready":
                    signature = (job["id"], tuple(decision["missing"]))
                    if signature not in waiting_reported:
                        print(paint(f"[WAIT] {job['name']}: {', '.join(decision['missing'])}", AMBER), flush=True)
                        waiting_reported.add(signature)
                    continue
                waiting_reported = {x for x in waiting_reported if x[0] != job["id"]}
                mode = job["schedule"]["mode"]
                if mode == "prompt":
                    if os.environ.get("UNIVERSAL_BACKUP_DESKTOP") == "1":
                        answer = desktop_ask(job["name"])
                    else:
                        answer = input(paint(f"[DUE] {job['name']} — [Y]es / [N]o / [S]kip: ", AMBER)).strip().lower()
                    if answer in ("s", "skip"):
                        until = state.skipped(job["id"], job["schedule"].get("skip_reminder", "15m"))
                        print(paint(f"[SKIPPED] Reminder after {until.isoformat()}", AMBER))
                        desktop_notify("Backup postponed", f"{job['name']} will be checked again later.")
                        continue
                    if answer not in ("y", "yes"):
                        state.denied(job["id"], job["schedule"].get("decline_reminder", "1d"))
                        print(paint(f"[DECLINED] {job['name']}; reconsider after its interval.", AMBER))
                        desktop_notify("Backup not started", f"{job['name']} was declined.")
                        continue
                print(paint(f"[START] {job['name']} ({mode})", GREEN), flush=True)
                code = _launch_worker(job, state_path)
                state.reload()
                if code == 0:
                    print(paint(f"[DONE] {job['name']}", GREEN), flush=True)
                    desktop_notify("Backup completed", f"{job['name']} finished successfully.")
                elif code == EXIT_DISABLED:
                    print(paint(f"[DISABLED] {job['name']} was disabled before backup execution.", AMBER), flush=True)
                else:
                    state.failure(job["id"], f"Worker exited with status {code}")
                    print(paint(f"[ERROR] {job['name']} worker exited with status {code}; job remains pending.", RED), flush=True)
                    desktop_notify("Backup failed", f"{job['name']} failed (exit {code}). It remains pending for retry.", "critical")
                # Enforce a single worker at a time and refresh due decisions
                # before another job is considered.
                break
            time.sleep(poll_interval)
    finally:
        fcntl.flock(daemon_lock.fileno(), fcntl.LOCK_UN)
        daemon_lock.close()

def main(argv=None):
    parser = argparse.ArgumentParser(prog="universal-backup")
    parser.add_argument("--version", action="version", version=f"Universal Backup {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices")
    validate = sub.add_parser("validate")
    validate.add_argument("config")
    run = sub.add_parser("run")
    run.add_argument("config")
    run.add_argument("--state-file", default=str(Path.home()/".local/state/universal-backup/state.json"))
    run.add_argument("--force", action="store_true", help="manually run even when the configured schedule is not due")
    run.add_argument("--yes", action="store_true", help="confirm the prompt automatically (used by the desktop dashboard)")
    tick = sub.add_parser("tick")
    tick.add_argument("--config-dir", default="config")
    tick.add_argument("--state-file", default="state/scheduler.json")
    daemon = sub.add_parser("daemon", help="run persistent multi-job scheduler")
    daemon.add_argument("--config-dir", default="config")
    daemon.add_argument("--state-file", default=str(Path.home()/".local/state/universal-backup/state.json"))
    daemon.add_argument("--poll-interval", type=float, default=5.0)
    ui = sub.add_parser("ui", help="open the desktop dashboard")
    monitor = sub.add_parser("monitor", help="watch supported device connections")
    monitor.add_argument("--interval", type=float, default=2.0)
    monitor.add_argument("--no-initial", action="store_true")
    monitor.add_argument("--prompt", action="store_true", help="open a small terminal prompt when an Android device is connected")
    monitor.add_argument("--prompt-state", default=str(DEFAULT_PROMPT_STATE))
    monitor.add_argument("--config-dir", default=str(DEFAULT_JOB_DIR), help="job directory used to recognize already-configured Android devices")
    monitor.add_argument("--decline-reminder", default="1d", help="re-prompt delay after NO (for example 30m, 6h, 1d)")
    monitor.add_argument("--skip-duration", default="15m", help="temporary prompt delay after SKIP")
    device_prompt = sub.add_parser("device-prompt", help=argparse.SUPPRESS)
    device_prompt.add_argument("--serial", required=True)
    device_prompt.add_argument("--label", default="Android device")
    device_prompt.add_argument("--state-file", required=True)
    device_prompt.add_argument("--decline-reminder", default="1d")
    device_prompt.add_argument("--skip-duration", default="15m")
    prompt_reset = sub.add_parser("prompt-reset", help="allow the Android setup prompt for a device again")
    prompt_reset.add_argument("--serial", required=True)
    prompt_reset.add_argument("--state-file", default=str(DEFAULT_PROMPT_STATE))
    index_rebuild = sub.add_parser("index-rebuild", help="rebuild a repository SQLite index from its manifests")
    index_rebuild.add_argument("repository")
    verify_cmd = sub.add_parser("verify", help="verify every object referenced by a backup set")
    verify_cmd.add_argument("backup_set")
    restore_cmd = sub.add_parser("restore", help="restore a version into a new directory without overwriting")
    restore_cmd.add_argument("backup_set")
    restore_cmd.add_argument("version")
    restore_cmd.add_argument("destination")
    execute = sub.add_parser("execute", help=argparse.SUPPRESS)
    execute.add_argument("config")
    execute.add_argument("--state-file", required=True)

    args = parser.parse_args(argv)
    banner()
    try:
        if args.cmd == "ui":
            if os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
                print(paint("[UNAVAILABLE] The desktop GUI is not supported in Termux. Use the CLI commands instead.", AMBER))
                return 2
            from .desktop import main as desktop_main
            return desktop_main()

        if args.cmd == "devices":
            devices = DeviceInventory().all()
            for index, device in enumerate(devices, 1):
                print(paint(f"[{index}] {format_device(device)}"))
            if not devices:
                print(paint("[WAIT] No supported devices detected", AMBER))
            return 0

        if args.cmd == "monitor":
            from .scheduler import parse_interval
            parse_interval(args.decline_reminder, 60)
            parse_interval(args.skip_duration, 60)
            return _monitor_devices(args)

        if args.cmd == "prompt-reset":
            ConnectionPromptState(args.state_file).reset(args.serial)
            print(paint(f"[OK] Automatic setup prompts re-enabled for {args.serial}", GREEN))
            return 0

        if args.cmd == "index-rebuild":
            result = rebuild_index(Path(args.repository).expanduser())
            print(paint("[OK] Repository index rebuilt from version manifests", GREEN))
            for key, value in result.items():
                print(f"{key}: {value}")
            return 0

        if args.cmd == "verify":
            result = verify_backup(Path(args.backup_set).expanduser())
            print(paint("[OK] Backup objects verified", GREEN))
            for key, value in result.items():
                print(f"{key}: {value}")
            return 0

        if args.cmd == "restore":
            restore_backup(
                Path(args.backup_set).expanduser(), args.version,
                Path(args.destination).expanduser(),
            )
            print(paint(f"[OK] Restored {args.version} to {Path(args.destination).expanduser()}", GREEN))
            return 0

        if args.cmd == "device-prompt":
            from .scheduler import parse_interval
            parse_interval(args.decline_reminder, 60)
            parse_interval(args.skip_duration, 60)
            choice = prompt_terminal(
                args.serial, args.label, args.state_file,
                args.decline_reminder, args.skip_duration,
            )
            if choice == "yes":
                if os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
                    print(paint("[CLI] Desktop GUI is intentionally unavailable in Termux. Use the CLI to create and run a YAML job.", AMBER))
                    return 0
                env = dict(os.environ)
                env["UNIVERSAL_BACKUP_ANDROID_DEVICE"] = args.serial
                subprocess.Popen(
                    [sys.executable, "-m", "universal_backup.cli", "ui"],
                    env=env, start_new_session=True,
                )
            return 0

        if args.cmd == "validate":
            job = load_job(args.config)
            print(paint(f"[OK] {job['name']} configuration valid", GREEN))
            return 0

        if args.cmd == "execute":
            return _execute(args.config, args.state_file)

        if args.cmd == "daemon":
            if args.poll_interval < 1:
                raise ValueError("poll interval must be at least 1 second")
            return _daemon(args.config_dir, Path(args.state_file).expanduser(), args.poll_interval)

        if args.cmd == "run":
            job = load_job(args.config)
            if not job["enabled"]:
                print(paint(f"[DISABLED] {job['name']} is disabled; refusing to start.", AMBER), flush=True)
                return EXIT_DISABLED
            state = _state(args.state_file)
            decision = JobManager(state).evaluate([job], DeviceInventory().all(), force=args.force)
            if not decision or decision[0]["status"] != "ready":
                print(paint("[WAIT] Job is not due or required devices are unavailable", AMBER))
                return 3
            if job["schedule"]["mode"] == "prompt" and not args.yes:
                answer = input(paint("Start backup? [y/N]: ", AMBER)).strip().lower()
                if answer not in ("y", "yes"):
                    state.denied(job["id"], job["schedule"].get("decline_reminder", "1d"))
                    return 1
            return _launch_worker(job, Path(args.state_file).expanduser())

        if args.cmd == "tick":
            jobs = discover_jobs(args.config_dir)
            state = _state(args.state_file)
            decisions = JobManager(state).evaluate(jobs, DeviceInventory().all())
            for decision in decisions:
                job = decision["job"]
                if decision["status"] != "ready":
                    print(paint(f"[WAIT] {job['name']}: {', '.join(decision['missing'])}", AMBER))
                else:
                    print(paint(f"[DUE] {job['name']} ({job['schedule']['mode']})", GREEN))
            if not decisions:
                print(paint("[IDLE] No due jobs", AMBER))
            return 0
    except KeyboardInterrupt:
        print(paint("\\n[STOP] Universal Backup stopped", AMBER))
        return 130
    except Exception as exc:
        print(paint(f"[ERROR] {exc}", RED), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
