from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from bnk.client import BnkError, request
from bnk.endpoint import Endpoint
from bnk.runtime.native import check_platform, install_libraries, library_path, machine
from bnk.runtime.paths import data_dir, runtime_dir, state_dir
from bnk.runtime.process import (
    PORT, debug_enabled, lock, log_level, prepare_profile, read_manifest, start, stop, supervisor_pid,
    validate_plugin_receipts,
)
from bnk.runtime.plugins import PluginSpec, dependencies, ensure_sdk, prepare, provision, run, validate_plugins


RUNTIME_FORMAT = 3

_TRIM_PATHS = (
    # Offline docs, examples, and crash reporter
    "api-docs",
    "docs",
    "scc-docs",
    "examples",
    "crashpad_handler",
    # Debugger, Ghidra GraalVM importer, SCC CLI, and pure-UI plugins
    "plugins/lldb",
    "plugins/libdebuggercore.so",
    "plugins/libdebuggerui.so",
    "plugins/Vector35_snippets",
    "plugins/libtriage.so",
    "plugins/libdatabase_viewer.so",
    "plugins/libtarchive_viewer.so",
    "plugins/libghidra.so",
    "plugins/libghidra_import_core.so",
    "plugins/libghidra_import_ui.so",
    "plugins/scc",
    # Unused Qt6 GUI/QML/X11/EglFS/PySide6/translations (headless Wayland uses libqwayland + libxdg-shell)
    "python3/PySide6",
    "python3/shiboken6",
    "python3/PySide2",
    "python/binaryninjaui",
    "qt/translations",
    "qt/imageformats",
    "qt/egldeviceintegrations",
    "qt/xcbglintegrations",
    "qt/wayland-graphics-integration-client",
    "qt/wayland-decoration-client",
    "qt/iconengines",
    "qt/platformthemes",
    "qt/platforminputcontexts",
    "qt/generic",
    "qt/networkinformation",
    "qt/platforms/libqxcb.so",
)

_TRIM_QT_GLOBS = (
    "libQt6Qml.so*",
    "libQt6XcbQpa.so*",
    "libQt6OpenGL.so*",
    "libQt6Svg.so*",
    "libQt6PrintSupport.so*",
    "libQt6EglFS*.so*",
    "libQt6EglFs*.so*",
    "libQt6WlShellIntegration.so*",
    "libxcb-cursor.so*",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _strip_unneeded(paths: list[Path]) -> None:
    strip_bin = shutil.which("strip")
    targets = [str(p) for p in paths if p.is_file() and not p.is_symlink()]
    if strip_bin and targets:
        subprocess.run([strip_bin, "--strip-unneeded", *targets], stderr=subprocess.DEVNULL)


def trim_binaryninja(bn_root: Path) -> None:
    """Remove headless-unused files, deduplicate bundled Python, and strip debug info."""
    for rel in _TRIM_PATHS:
        _remove_path(bn_root / rel)

    shell_dir = bn_root / "qt/wayland-shell-integration"
    if shell_dir.is_dir():
        for entry in shell_dir.iterdir():
            if entry.name != "libxdg-shell.so":
                _remove_path(entry)

    for pattern in _TRIM_QT_GLOBS:
        for path in bn_root.glob(pattern):
            _remove_path(path)

    _strip_unneeded([p for p in bn_root.glob("libQt6*.so.*") if p.is_file() and not p.is_symlink()])

    py_root = bn_root / "plugins/python"
    bundled_lib = py_root / "bundled-python3/lib"
    if bundled_lib.is_dir():
        zips = sorted(p for p in bundled_lib.glob("python*.zip") if p.is_file() and not p.is_symlink())
        if zips:
            canonical = min(zips, key=lambda p: (len(p.name), p.name))
            canonical_hash = _sha256_file(canonical)
            duplicates = [p for p in zips if p != canonical and _sha256_file(p) == canonical_hash]
            if zipfile.is_zipfile(canonical):
                tmp_zip = canonical.with_suffix(".zip.tmp")
                try:
                    with zipfile.ZipFile(canonical, "r") as zin, zipfile.ZipFile(
                        tmp_zip, "w", compression=zipfile.ZIP_DEFLATED
                    ) as zout:
                        for info in zin.infolist():
                            top = info.filename.split("/", 1)[0]
                            if top.startswith("config-") or top in {"lib-dynload", "ensurepip"}:
                                continue
                            zout.writestr(info, zin.read(info.filename))
                    tmp_zip.replace(canonical)
                finally:
                    tmp_zip.unlink(missing_ok=True)
            for dup in duplicates:
                dup.unlink()
                dup.symlink_to(canonical.name)

        for dynload in bundled_lib.glob("python*/lib-dynload"):
            for test_so in dynload.glob("_test*.so"):
                _remove_path(test_so)
            _strip_unneeded(list(dynload.glob("*.so")))

    py_lib = py_root / "lib"
    if py_lib.is_dir():
        for full_so in sorted(py_lib.glob("libpython3.*.so.1.0")):
            if not full_so.is_file() or full_so.is_symlink():
                continue
            short_so = py_lib / full_so.name.removesuffix(".1.0")
            is_dup = short_so.is_file() and not short_so.is_symlink() and _sha256_file(short_so) == _sha256_file(full_so)
            _strip_unneeded([full_so])
            if is_dup:
                short_so.unlink()
                short_so.symlink_to(full_so.name)

    if (bn_root / "python").is_dir():
        for pycache in (bn_root / "python").rglob("__pycache__"):
            _remove_path(pycache)


def _pack_filter(*, include_plugins: bool) -> Callable[[tarfile.TarInfo], tarfile.TarInfo | None]:
    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = Path(info.name).parts
        if "__pycache__" in parts or info.name.endswith(".pyc"):
            return None
        if parts == ("runtime", "runtime.json"):
            return None
        if not include_plugins and len(parts) >= 3:
            if parts[1] == "plugins" and parts[2] != "knife_server":
                return None
            if parts[1] == "python" and (
                len(parts) >= 4 or parts[2] != "site-packages" or not info.isdir()
            ):
                return None
        return info
    return keep


def unpack(source: Path, destination: Path) -> None:
    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as archive:
            for item in archive.infolist():
                path = destination / item.filename
                if not path.resolve().is_relative_to(destination.resolve()):
                    raise ValueError("archive contains a path outside its destination")
                mode = item.external_attr >> 16
                if stat.S_ISLNK(mode):
                    target = archive.read(item).decode()
                    if Path(target).is_absolute() or not (path.parent / target).resolve().is_relative_to(destination.resolve()):
                        raise ValueError("archive contains a link outside its destination")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.symlink_to(target)
                    continue
                archive.extract(item, destination)
                if mode & 0o111 and path.is_file():
                    path.chmod(0o755)
        return
    with source.open("rb") as handle:
        is_zstd = handle.read(4) == b"\x28\xb5\x2f\xfd"
    if is_zstd:
        if not shutil.which("zstd"):
            raise BnkError("zstd is needed to read this archive", kind="runtime")
        with subprocess.Popen(["zstd", "-dc", "--", str(source)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as child:
            try:
                with tarfile.open(fileobj=child.stdout, mode="r|") as archive:
                    archive.extractall(destination, filter="data")
            except BaseException:
                child.terminate()
                raise
            finally:
                child.stdout.close()
            if child.wait():
                raise ValueError("could not decompress archive")
    else:
        with tarfile.open(source) as archive:
            archive.extractall(destination, filter="data")


def _prepare_python(runtime: Path) -> tuple[Path, Path, str]:
    prefix = runtime / "binaryninja/plugins/python"
    python = prefix / "bin/python3"
    if not python.is_file():
        python = next((p for p in sorted((prefix / "bin").glob("python3.*")) if p.is_file()), python)
    if not python.is_file():
        raise ValueError("this runtime requires a Binja archive with bundled Python")

    # Relative links join Binja's split Python layout for isolated uv queries
    # and remain valid when the installation moves.
    bundled = prefix / "bundled-python3"
    if (bundled / "lib").is_dir():
        for entry in (bundled / "lib").iterdir():
            link = prefix / "lib" / entry.name
            if not link.exists():
                link.symlink_to(os.path.relpath(entry, link.parent), target_is_directory=entry.is_dir())
        if not (prefix / "include").exists():
            (prefix / "include").symlink_to("bundled-python3/include", target_is_directory=True)

    libraries = sorted((prefix / "lib").glob("libpython3.*.so.1.0"))
    if not libraries:
        raise ValueError("archive has no bundled libpython")
    version = run(
        [str(python), "-c", "import sys; print(f'{sys.version_info.major}{sys.version_info.minor}')"],
        env={**os.environ, "LD_LIBRARY_PATH": library_path(runtime)},
    )
    return python, libraries[0], version


def install(source: Path, *, plugins: Path | None = None, license_file: Path | None = None,
            report: Callable[[str], None] = print) -> Path:
    check_platform()
    log_level(debug=debug_enabled())
    source = source.expanduser().resolve()
    if not source.is_file():
        raise BnkError(f"archive not found: {source}", kind="runtime")
    runtime, state = runtime_dir(), state_dir()
    data_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock(state):
        if supervisor_pid(state) is not None:
            raise BnkError("runtime is running; use bnk runtime stop before replacing it", kind="runtime")
        with tempfile.TemporaryDirectory(prefix=".install-", dir=data_dir()) as directory:
            work = Path(directory)
            extracted = work / "archive"
            extracted.mkdir()
            report("Extracting archive")
            unpack(source, extracted)
            roots = [extracted, *[p for p in extracted.iterdir() if p.is_dir()]]
            prepared = next((p for p in roots if (p / "runtime.json").is_file()), None)
            staged = work / "runtime"
            if prepared is not None:
                if plugins is not None:
                    raise ValueError("--plugins applies to original Binja archives, not prepared bundles")
                prepared.rename(staged)
                metadata = read_manifest(staged, require_python=True)
                if metadata.get("format") != RUNTIME_FORMAT:
                    raise ValueError("unsupported runtime bundle format")
                bundle_arch = metadata.get("arch")
                if bundle_arch is not None and not isinstance(bundle_arch, str):
                    raise ValueError("invalid runtime manifest")
                if bundle_arch and bundle_arch != machine():
                    raise BnkError(f"bundle is for {bundle_arch}, not {machine()}", kind="runtime")
                validate_plugin_receipts(metadata.get("plugins", []))
            else:
                bn_root = next((p for p in roots if (p / "binaryninja").is_file()), None)
                if bn_root is None:
                    raise ValueError("archive contains neither a Binary Ninja installation nor a runtime bundle")
                for command in ("git", "zstd"):
                    if not shutil.which(command):
                        raise BnkError(f"{command} is needed to prepare a runtime", kind="runtime")
                staged.mkdir()
                bn_root.rename(staged / "binaryninja")
                report("Trimming headless runtime")
                trim_binaryninja(staged / "binaryninja")
                install_libraries(staged / "native", report)
                python, library, version = _prepare_python(staged)
                metadata = {"format": RUNTIME_FORMAT, "arch": machine(), "python": version,
                            "python_binary": str(python.relative_to(staged)),
                            "python_library": str(library.relative_to(staged)), "plugins": []}
                (staged / "runtime.json").write_text(json.dumps(metadata, indent=2) + "\n")
                metadata["plugins"] = provision(staged, plugins, report)
                (staged / "runtime.json").write_text(json.dumps(metadata, indent=2) + "\n")
            if license_file is not None:
                shutil.copyfile(license_file.expanduser(), staged / "binaryninja/license.dat")
                (staged / "binaryninja/license.dat").chmod(0o600)
            validate(staged, work / "validation", state, report)
            activate(staged, runtime, state)
    return runtime


def validate(staged: Path, validation: Path, state: Path, report=print) -> None:
    report("Checking Binary Ninja and plugin startup")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    failed = False
    try:
        start(staged, validation, port)
        validate_plugins(staged, port)
        (state / "install.log").unlink(missing_ok=True)
    except BnkError as error:
        failed = True
        target = state / "install.log"
        state.mkdir(parents=True, exist_ok=True)
        if (validation / "runtime.log").exists():
            shutil.copyfile(validation / "runtime.log", target)
            raise BnkError(f"plugin startup check failed: {error}; see {target}", kind="runtime") from error
        target.unlink(missing_ok=True)
        raise BnkError(f"plugin startup check failed: {error}", kind="runtime") from error
    except BaseException:
        failed = True
        raise
    finally:
        try:
            stop(validation)
        except (BnkError, OSError):
            if not failed:
                raise


def activate(staged: Path, runtime: Path, state: Path) -> None:
    previous = runtime.with_name(runtime.name + ".previous")
    if previous.exists():
        raise BnkError(f"previous installation needs recovery: {previous}", kind="runtime")
    if runtime.exists():
        runtime.rename(previous)
    try:
        staged.rename(runtime)
        start(runtime, state)
        validate_plugins(runtime, PORT)
    except BaseException as error:
        try:
            stop(state)
            if runtime.exists():
                shutil.rmtree(runtime)
            if previous.exists():
                previous.rename(runtime)
        except Exception as recovery_error:
            backup = f"; previous installation retained at {previous}" if previous.exists() else ""
            raise BnkError(f"runtime recovery failed: {recovery_error}{backup}", kind="runtime") from error
        raise
    if previous.exists():
        shutil.rmtree(previous)


def change_plugins(*, spec: PluginSpec | None = None, name: str | None = None,
                   remove: str | None = None, report=print) -> None:
    runtime, state = runtime_dir(), state_dir()
    with lock(state):
        metadata = read_manifest(runtime, require_python=True, require_plugins=True)
        if metadata.get("format") != RUNTIME_FORMAT:
            raise ValueError("unsupported runtime format")
        receipts = validate_plugin_receipts(metadata["plugins"], require_source=True, require_deps=True)
        for item in receipts:
            for artifact in item["artifacts"]:
                parts = Path(artifact).parts
                if len(parts) != 2 or parts[0] != "plugins" or parts[1] in {".", ".."}:
                    raise ValueError(f"invalid plugin artifact: {artifact}")
        if spec is not None:
            name = spec.name
            if name == "knife_server" or any(item["name"] == name for item in receipts):
                raise ValueError(f"plugin already installed: {name}")
            selected = [{"name": name, **asdict(spec)}]
        elif remove is not None:
            if remove == "knife_server":
                raise ValueError("cannot remove knife_server")
            selected = [item for item in receipts if item["name"] == remove]
            if not selected:
                raise ValueError(f"plugin not installed: {remove}")
        else:
            selected = [item for item in receipts if name is None or item["name"] == name]
            if not selected:
                raise ValueError(f"plugin not installed: {name}")
        log_level(debug=debug_enabled())
        was_running = supervisor_pid(state) is not None
        if was_running:
            request(Endpoint("127.0.0.1", PORT), "maintenance")
        try:
            if was_running:
                stop(state)
            with tempfile.TemporaryDirectory(prefix=".plugins-", dir=data_dir()) as directory:
                work = Path(directory)
                staged = work / "runtime"
                shutil.copytree(runtime, staged, symlinks=True)
                for item in selected:
                    for artifact in item.get("artifacts", []):
                        path = staged / artifact
                        if path.is_dir() and not path.is_symlink():
                            shutil.rmtree(path)
                        else:
                            path.unlink(missing_ok=True)
                    if remove is not None:
                        report(f"Removing {item['name']}")
                        receipts = [r for r in receipts if r["name"] != item["name"]]
                    else:
                        desired = spec or PluginSpec(item["repo"], item["ref"], item["deps"], item["build"])
                        receipt = prepare(staged, desired, item["name"], report)
                        receipts = [r for r in receipts if r["name"] != item["name"]] + [receipt]
                if any(item["build"] == "python" for item in selected):
                    dependencies(staged, receipts)
                metadata["plugins"] = receipts
                (staged / "runtime.json").write_text(json.dumps(metadata, indent=2) + "\n")
                validate(staged, work / "validation", state, report)
                activate(staged, runtime, state)
        except BaseException:
            if runtime.with_name(runtime.name + ".previous").exists():
                raise
            if supervisor_pid(state) is not None:
                try:
                    request(Endpoint("127.0.0.1", PORT), "maintenance", {"enabled": False})
                except Exception:
                    pass
            try:
                start(runtime, state)
            except Exception:
                pass
            raise


def uninstall() -> bool:
    """Stop the runtime, unlink standard paths, and remove installed files and state."""
    runtime, state = runtime_dir(), state_dir()
    with lock(state):
        if not runtime.exists() and not (state / "profile").exists():
            return False
        stop(state)
        unlink()
        for path in (runtime, runtime.with_name(runtime.name + ".previous"), state / "profile"):
            if path.exists():
                shutil.rmtree(path)
        for name in ("runtime.log", "runtime.log.1", "install.log", "process.json"):
            (state / name).unlink(missing_ok=True)
        return True


def pack(destination: Path, *, include_plugins: bool = False) -> None:
    if not shutil.which("zstd"):
        raise BnkError("zstd is needed to create a runtime bundle", kind="runtime")
    expanded = destination.expanduser()
    destination = expanded.parent.resolve() / expanded.name if expanded.name else expanded.resolve()
    with lock(state_dir()):
        runtime = runtime_dir()
        metadata = read_manifest(runtime, require_python=True)
        if destination.is_relative_to(runtime.resolve()):
            raise ValueError("bundle destination must be outside the runtime directory")
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"destination already exists: {destination}")
        plugins_list = validate_plugin_receipts(metadata.get("plugins", []))
        if not include_plugins:
            metadata["plugins"] = [
                item for item in plugins_list if item.get("name") == "knife_server"
            ]
        metadata.setdefault("arch", machine())
        packed_meta = (json.dumps(metadata, indent=2) + "\n").encode()
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".bnk-pack-", delete=False) as output:
            temporary = Path(output.name)
            try:
                with subprocess.Popen(["zstd", "-T0", "-6", "-c"], stdin=subprocess.PIPE,
                                      stdout=output, stderr=subprocess.DEVNULL) as child:
                    try:
                        with tarfile.open(fileobj=child.stdin, mode="w|") as archive:
                            archive.add(runtime, arcname="runtime", filter=_pack_filter(include_plugins=include_plugins))
                            info = tarfile.TarInfo("runtime/runtime.json")
                            info.size = len(packed_meta)
                            info.mode = 0o644
                            archive.addfile(info, io.BytesIO(packed_meta))
                    finally:
                        child.stdin.close()
                    if child.wait():
                        raise ValueError("bundle compression failed")
                try:
                    os.link(temporary, destination)
                except OSError as error:
                    if error.errno not in {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS}:
                        raise
                    if destination.exists() or destination.is_symlink():
                        raise FileExistsError(f"destination already exists: {destination}") from error
                    temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)


def _standard_links(runtime: Path, state: Path) -> list[tuple[Path, Path]]:
    home = Path.home()
    return [
        (home / "binaryninja", runtime / "binaryninja"),
        (home / ".binaryninja", state / "profile"),
    ]


def _points_to(link_path: Path, target: Path) -> bool:
    if not link_path.is_symlink():
        return False
    raw = Path(os.readlink(link_path))
    if raw == target:
        return True
    try:
        return link_path.resolve() == target.resolve()
    except OSError:
        return False


def link() -> list[tuple[Path, Path]]:
    """Symlink ~/binaryninja and ~/.binaryninja to the managed runtime."""
    runtime, state = runtime_dir(), state_dir()
    with lock(state):
        read_manifest(runtime, require_python=True)
        pairs = _standard_links(runtime, state)
        for link_path, target in pairs:
            if _points_to(link_path, target):
                continue
            if link_path.is_symlink() or link_path.exists():
                raise BnkError(f"{link_path} already exists; move or remove it first", kind="runtime")
        prepare_profile(runtime, state, preserve_log_level=True)
        for link_path, target in pairs:
            if not link_path.is_symlink():
                link_path.symlink_to(target, target_is_directory=True)
        return pairs


def unlink() -> list[Path]:
    """Remove ~/binaryninja and ~/.binaryninja symlinks owned by this runtime."""
    removed = []
    for link_path, target in _standard_links(runtime_dir(), state_dir()):
        if _points_to(link_path, target):
            link_path.unlink()
            removed.append(link_path)
    return removed


def sdk() -> Path:
    """Ensure the matching binaryninja-api checkout exists and return its path."""
    runtime = runtime_dir()
    read_manifest(runtime)
    path, _ = ensure_sdk(runtime)
    return path
