"""Subprocess helpers, binary resolution, and logging shared by adapters."""
import datetime
import fcntl
import json
import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path


class MissingBinary(RuntimeError):
    pass


def _resolve(name, env_var, install_hint):
    """Find a required binary: explicit env override, then PATH.

    launchd does not inherit a login shell's PATH, so the LaunchAgent plist sets
    PATH explicitly (or you can pin the absolute path via the env var).
    """
    override = os.environ.get(env_var)
    if override:
        if not Path(override).exists():
            raise MissingBinary(f"{env_var}={override} does not exist")
        return override
    found = shutil.which(name)
    if not found:
        raise MissingBinary(
            f"required binary '{name}' not found on PATH. {install_hint} "
            f"Or set {env_var} to its absolute path."
        )
    return found


def gws_bin():
    return _resolve(
        "gws", "WORKSPACE_DAEMON_GWS_BIN",
        "Install workspace-cli (https://github.com/omriariav/workspace-cli) "
        "and run `gws auth login`.",
    )


def yoetz_bin():
    return _resolve(
        "yoetz", "WORKSPACE_DAEMON_YOETZ_BIN",
        "Install yoetz: `brew install avivsinai/tap/yoetz`.",
    )


def claude_bin():
    """Claude Code CLI; the native installer's ~/.local/bin is not on launchd's PATH."""
    try:
        return _resolve(
            "claude", "WORKSPACE_DAEMON_CLAUDE_BIN",
            "Install Claude Code and log in with `claude`.",
        )
    except MissingBinary:
        if os.environ.get("WORKSPACE_DAEMON_CLAUDE_BIN"):
            raise
        fallback = Path.home() / ".local" / "bin" / "claude"
        if fallback.exists():
            return str(fallback)
        raise


_OPTIONAL_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def optional_bin(name, env_var):
    """An optional local tool, or None when it is not installed.

    Same order as the required binaries (explicit env override, then PATH,
    which the LaunchAgent sets), plus the two Homebrew prefixes so a job
    started without them on PATH still finds the tool. An override that
    points nowhere counts as missing: callers degrade instead of failing.
    """
    override = os.environ.get(env_var)
    if override:
        return override if Path(override).is_file() else None
    found = shutil.which(name)
    if found:
        return found
    for directory in _OPTIONAL_BIN_DIRS:
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def ada_bin():
    return _resolve(
        "ada", "WORKSPACE_DAEMON_ADA_BIN",
        "Install and authenticate the Ada CLI.",
    )


def npx_bin():
    return _resolve(
        "npx", "WORKSPACE_DAEMON_NPX_BIN",
        "Install Node.js 20 or newer and ensure its bin directory is on PATH.",
    )


_log_file = None
LOG_ROTATE_BYTES = 20 * 1024 * 1024
LOG_BACKUPS = 5


@contextmanager
def _log_guard(path):
    """Serialize rotation and appends across the two LaunchAgents."""
    lock_path = path.with_name(f"{path.name}.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as handle:
        os.chmod(lock_path, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _rotate_log(path):
    try:
        if not path.exists() or path.stat().st_size < LOG_ROTATE_BYTES:
            return
        oldest = path.with_name(f"{path.name}.{LOG_BACKUPS}")
        if oldest.exists():
            oldest.unlink()
        for index in range(LOG_BACKUPS - 1, 0, -1):
            source = path.with_name(f"{path.name}.{index}")
            if source.exists():
                destination = path.with_name(f"{path.name}.{index + 1}")
                source.replace(destination)
                destination.chmod(0o600)
        destination = path.with_name(f"{path.name}.1")
        path.replace(destination)
        destination.chmod(0o600)
    except OSError:
        # Logging must remain best-effort; the console still carries the run.
        return


def set_log_file(path):
    global _log_file
    _log_file = Path(path)
    _log_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(_log_file.parent, 0o700)
    with _log_guard(_log_file):
        if _log_file.exists():
            os.chmod(_log_file, 0o600)
        for index in range(1, LOG_BACKUPS + 1):
            backup = _log_file.with_name(f"{_log_file.name}.{index}")
            if backup.exists():
                os.chmod(backup, 0o600)
        _rotate_log(_log_file)
        if _log_file.exists():
            os.chmod(_log_file, 0o600)
        # Under the same lock: concurrent jobs rotate the same files.
        rotate_launchd_logs(_log_file.parent)


def rotate_launchd_logs(directory):
    """Rotate logs/launchd.*.log, the stderr files of the LaunchAgents.

    launchd never rotates what it writes and opens the file again for each job
    spawn. The rename is therefore right: a job that is running keeps writing
    to the renamed `.1` file until its next spawn. Same size cap and backups as
    run.log. Only regular files are touched (a symlink is skipped). Best
    effort: it never raises.
    """
    try:
        paths = list(Path(directory).glob("launchd.*.log"))
    except OSError:
        return
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            os.chmod(path, 0o600)
        except OSError:
            continue
        _rotate_log(path)


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    line = f"{utc_now_iso()} {msg}"
    print(line, flush=True)
    if _log_file:
        with _log_guard(_log_file):
            fd = os.open(
                _log_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
            )
            with os.fdopen(fd, "a") as f:
                f.write(line + "\n")


def run(cmd, timeout=120, check=True):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(
            f"command failed: {' '.join(cmd[:3])}... -> {result.stderr.strip()[:400]}"
        )
    return result


def run_json(cmd, timeout=120):
    result = run(cmd, timeout=timeout)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"expected JSON from {' '.join(cmd[:3])}..., got: {result.stdout.strip()[:300]!r}"
        ) from exc
