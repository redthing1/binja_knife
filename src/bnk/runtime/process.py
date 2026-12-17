from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bnk.client import BnkError, request
from bnk.endpoint import Endpoint
from bnk.protocol import API_VERSION
from bnk.runtime.native import library_path
from bnk.runtime.paths import runtime_dir, state_dir
from bnk.runtime.wayland import HeadlessWaylandServer

PORT = 18812
DEFAULT_LOG_LEVEL = "InfoLog"
MAX_LOG_BYTES = 10 * 1024 * 1024
_LOG_LEVELS = {
    "debug": "DebugLog",
    "debuglog": "DebugLog",
    "info": "InfoLog",
    "infolog": "InfoLog",
    "warn": "WarningLog",
    "warning": "WarningLog",
    "warninglog": "WarningLog",
    "error": "ErrorLog",
    "errorlog": "ErrorLog",
    "alert": "AlertLog",
    "alertlog": "AlertLog",
}
_BN_LOG_LEVEL_ENV = {
    "DebugLog": "debug",
    "InfoLog": "info",
    "WarningLog": "warning",
    "ErrorLog": "error",
    "AlertLog": "alert",
}


def read_manifest(runtime: Path, *, require_python: bool = False, require_plugins: bool = False) -> dict:
    """Read and validate runtime.json for a managed runtime directory."""
    manifest = runtime / "runtime.json"
    if not manifest.is_file():
        raise BnkError("no local runtime; use bnk runtime install ARCHIVE", kind="runtime")
    try:
        metadata = json.loads(manifest.read_text())
    except ValueError as error:
        raise ValueError("invalid runtime manifest") from error
    if not isinstance(metadata, dict):
        raise ValueError("invalid runtime manifest")
    if require_python:
        python_ver = metadata.get("python")
        if not isinstance(python_ver, str) or not python_ver or not python_ver.isascii() or not python_ver.isdigit():
            raise ValueError("invalid runtime manifest")
    if require_plugins:
        plugins = metadata.get("plugins")
        if not isinstance(plugins, list) or not all(isinstance(item, dict) for item in plugins):
            raise ValueError("invalid runtime manifest")
    return metadata


_PLUGIN_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_PLUGIN_BUILDS = frozenset({"python", "cmake", "cargo"})


def validate_plugin_receipts(receipts: object, *, require_source: bool = False,
                             require_commit: bool = False, require_deps: bool = False) -> list[dict]:
    """Validate plugin receipt entries from runtime.json."""
    if not isinstance(receipts, list):
        raise ValueError("invalid runtime manifest")
    for item in receipts:
        if not isinstance(item, dict):
            raise ValueError("invalid runtime manifest")
        name = item.get("name")
        build = item.get("build")
        artifacts = item.get("artifacts")
        if not (isinstance(name, str) and _PLUGIN_NAME_RE.fullmatch(name)
                and isinstance(build, str) and build in _PLUGIN_BUILDS
                and isinstance(artifacts, list)
                and all(isinstance(artifact, str) for artifact in artifacts)):
            raise ValueError("invalid runtime manifest")
        if require_source and not (isinstance(item.get("repo"), str) and item["repo"]
                                   and isinstance(item.get("ref"), str) and item["ref"]):
            raise ValueError("invalid runtime manifest")
        if require_commit and not (isinstance(item.get("commit"), str) and item["commit"]):
            raise ValueError("invalid runtime manifest")
        if require_deps:
            deps = item.get("deps")
            if not (isinstance(deps, list) and all(isinstance(dep, str) for dep in deps)):
                raise ValueError("invalid runtime manifest")
            if build != "python" and deps:
                raise ValueError("invalid runtime manifest")
    return receipts


def debug_enabled(explicit: bool = False) -> bool:
    return explicit or os.environ.get("BNK_RUNTIME_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}


def log_level(*, debug: bool = False) -> str:
    raw = os.environ.get("BNK_LOG_LEVEL", "").strip()
    if raw:
        resolved = _LOG_LEVELS.get(raw.lower())
        if resolved is None:
            raise BnkError(f"unsupported BNK_LOG_LEVEL: {raw}", kind="runtime")
        return resolved
    return "DebugLog" if debug else DEFAULT_LOG_LEVEL


def rotate_log(path: Path, max_bytes: int = MAX_LOG_BYTES) -> bool:
    """Rotate runtime.log to runtime.log.1 once it reaches max_bytes."""
    if max_bytes <= 0:
        return False
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size < max_bytes:
        return False
    try:
        path.replace(path.with_name(path.name + ".1"))
    except FileNotFoundError:
        return False
    return True


@contextlib.contextmanager
def lock(state: Path):
    import fcntl

    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "control.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def supervisor_pid(state: Path) -> int | None:
    """Check both the lifetime lock and Linux process identity, not just a PID."""
    import fcntl

    try:
        with (state / "supervisor.lock").open("r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return None
            except BlockingIOError:
                record = json.loads((state / "process.json").read_text())
                pid = record["pid"]
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and _identity(pid) == record["identity"]:
                    return pid
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _identity(pid: int) -> str:
    # comm can contain spaces and parentheses; starttime is field 22.
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def probe(port: int = PORT) -> dict | None:
    try:
        value = request(Endpoint("127.0.0.1", port), "status",
                        connect_timeout=0.3, response_timeout=0.5)
    except BnkError:
        return None
    if isinstance(value, dict) and value.get("api") == API_VERSION and value.get("compatible"):
        return value
    return None


def ensure_started() -> None:
    runtime, state = runtime_dir(), state_dir()
    try:
        with lock(state):
            read_manifest(runtime, require_python=True)
            log_level(debug=debug_enabled())
            if supervisor_pid(state) is None:
                print("Starting local Binary Ninja...", file=sys.stderr)
            start(runtime, state)
    except (OSError, ValueError) as error:
        raise BnkError(str(error), kind="runtime") from error


def start(runtime: Path, state: Path, port: int = PORT, *, debug: bool = False) -> None:
    """Caller holds the control lock. Also used to validate staged installations."""
    read_manifest(runtime, require_python=True)
    use_debug = debug_enabled(debug)
    log_level(debug=use_debug)
    running_pid = supervisor_pid(state)
    if debug and running_pid is not None:
        raise BnkError("runtime is already running; use bnk runtime stop before starting with --debug",
                       kind="runtime")
    if probe(port) is not None:
        if running_pid is not None:
            return
        raise BnkError(f"port {port} already has a server; stop it before starting this runtime",
                       kind="runtime")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    child = None
    if running_pid is None:
        log_file = state / "runtime.log"
        rotate_log(log_file)
        command = [sys.executable, "-m", "bnk.runtime.process", str(runtime), str(state), str(port)]
        if use_debug:
            command.append("--debug")
        with log_file.open("ab") as output:
            child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if probe(port) is not None and supervisor_pid(state) is not None:
            return
        if child is not None and child.poll() is not None:
            break
        time.sleep(0.1)
    if child is not None:
        try:
            stop(state)
        except (BnkError, OSError):
            pass
        if child.poll() is None:
            try:
                child.terminate()
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            except OSError:
                pass
    raise BnkError(f"runtime did not become ready; see {state / 'runtime.log'}", kind="runtime")


def stop(state: Path | None = None) -> bool:
    state = state or state_dir()
    pid = supervisor_pid(state)
    if pid is None:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if supervisor_pid(state) != pid:
            return True
        time.sleep(0.1)
    raise BnkError(f"runtime is still stopping; see {state / 'runtime.log'}", kind="runtime")


def prepare_profile(runtime: Path, state: Path, *, port: int = PORT, debug: bool = False,
                    preserve_log_level: bool = False) -> tuple[Path, dict]:
    """Ensure the runtime profile directory, symlinks, and settings are up to date."""
    use_debug = debug_enabled(debug)
    resolved_log_level = log_level(debug=use_debug)
    metadata = read_manifest(runtime, require_python=True)
    profile = state / "profile"
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    python_link = f"python{metadata['python']}"
    for existing in profile.glob("python*"):
        suffix = existing.name[6:]
        if existing.is_symlink() and suffix.isascii() and suffix.isdigit() and existing.name != python_link:
            existing.unlink()
    for name, target in (("plugins", runtime / "plugins"),
                         (python_link, runtime / "python")):
        link = profile / name
        if link.is_symlink():
            link.unlink()
        if not link.exists():
            link.symlink_to(target, target_is_directory=True)
    license_link = profile / "license.dat"
    if license_link.is_symlink():
        license_link.unlink()
    license_file = runtime / "binaryninja/license.dat"
    if license_file.is_file() and not license_link.exists():
        license_link.symlink_to(license_file)
    settings_path = profile / "settings.json"
    settings: dict = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text())
            if isinstance(loaded, dict):
                settings = loaded
        except (OSError, ValueError):
            pass
    explicit_log_env = bool(os.environ.get("BNK_LOG_LEVEL", "").strip()) or use_debug
    updates: dict = {
        "knife_server.autostart": True,
        "knife_server.host": "127.0.0.1", "knife_server.port": port,
        "network.enableReleaseNotes": False, "network.enableUpdateChannelList": False,
        "network.enableUpdates": False,
        "corePlugins.debugger": False, "corePlugins.ghidra": False,
        "corePlugins.snippets": False, "corePlugins.triage": False,
        "corePlugins.databaseViewer": False, "corePlugins.typeArchiveViewer": False,
    }
    if not preserve_log_level or "ui.log.minLevel" not in settings or explicit_log_env:
        updates["ui.log.minLevel"] = resolved_log_level
    settings.update(updates)
    payload = json.dumps(settings, indent=2) + "\n"
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=profile,
                                         prefix=".settings-", delete=False) as handle:
            tmp = Path(handle.name)
            handle.write(payload)
            handle.flush()
        tmp.replace(settings_path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return profile, metadata


def environment(runtime: Path, state: Path, port: int, wayland: HeadlessWaylandServer,
                *, debug: bool = False) -> dict[str, str]:
    use_debug = debug_enabled(debug)
    resolved_log_level = log_level(debug=use_debug)
    profile, _ = prepare_profile(runtime, state, port=port, debug=use_debug)
    env = os.environ.copy()
    for name in ("DISPLAY", "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONNOUSERSITE",
                 "PYTHONUSERBASE", "QT_QPA_PLATFORM_PLUGIN_PATH", "QT_QPA_PLATFORMTHEME",
                 "QT_IM_MODULE", "QT_STYLE_OVERRIDE", "BN_DISABLE_USER_PLUGINS",
                 "BN_DISABLE_USER_SETTINGS", "BN_LOG_LEVEL"):
        env.pop(name, None)
    env.update({
        "BN_USER_DIRECTORY": str(profile),
        "BN_QSETTINGS_POSTFIX": "-knife-runtime",
        "BN_LOG_LEVEL": _BN_LOG_LEVEL_ENV[resolved_log_level],
        "LD_LIBRARY_PATH": library_path(runtime),
        "QT_QPA_PLATFORM": "wayland",
        "QT_WAYLAND_CLIENT_BUFFER_INTEGRATION": "shm",
        "QT_PLUGIN_PATH": str(runtime / "binaryninja/qt"),
        "XDG_RUNTIME_DIR": str(wayland.runtime_dir),
        "WAYLAND_DISPLAY": wayland.display_name,
    })
    return env


def _terminate(child: subprocess.Popen | None) -> None:
    if child is None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=5)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()


def supervise(runtime: Path, state: Path, port: int, *, debug: bool = False) -> None:
    import fcntl

    use_debug = debug_enabled(debug)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "supervisor.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        record = {"pid": os.getpid(), "identity": _identity(os.getpid())}
        (state / "process.json").write_text(json.dumps(record))
        stopping = False

        def on_signal(signum, frame):
            nonlocal stopping
            stopping = True

        prev_term = signal.signal(signal.SIGTERM, on_signal)
        prev_int = signal.signal(signal.SIGINT, on_signal)
        attempts = 0
        try:
            with HeadlessWaylandServer() as wayland:
                env = environment(runtime, state, port, wayland, debug=use_debug)
                command = [str(runtime / "binaryninja/binaryninja")]
                if use_debug:
                    command.append("--debug")
                command.append("-e")
                while not stopping:
                    bn = None
                    started = time.monotonic()
                    try:
                        print("Starting Binary Ninja (headless Wayland)", flush=True)
                        bn = subprocess.Popen(
                            command,
                            env=env, cwd=runtime / "binaryninja",
                            start_new_session=True,
                        )
                        while not stopping and bn.poll() is None:
                            time.sleep(0.1)
                        if stopping or bn.poll() == 0:
                            break
                        print(f"Runtime exited (Binja={bn.poll()})", flush=True)
                    except Exception as error:
                        print(f"Runtime failed: {error}", flush=True)
                    finally:
                        _terminate(bn)
                    attempts = 0 if time.monotonic() - started > 60 else attempts + 1
                    if attempts >= 5:
                        print("Runtime stopped after five startup failures", flush=True)
                        break
                    delay = min(2 ** attempts, 30)
                    print(f"Restarting in {delay}s; in-memory sessions were lost", flush=True)
                    until = time.monotonic() + delay
                    while not stopping and time.monotonic() < until:
                        time.sleep(0.1)
        finally:
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGINT, prev_int)
            (state / "process.json").unlink(missing_ok=True)


if __name__ == "__main__":
    supervise(
        Path(sys.argv[1]).resolve(),
        Path(sys.argv[2]).resolve(),
        int(sys.argv[3]),
        debug="--debug" in sys.argv[4:],
    )
