from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

from bnk.client import BnkError
from bnk.runtime.paths import cache_dir

DEFAULTS = Path(__file__).with_name("defaults")
MANIFEST_PATH = DEFAULTS / "libraries.json"

MACHINE_ALIASES = {"amd64": "x86_64", "arm64": "aarch64"}


def machine() -> str:
    """Return the architecture name used by runtime manifests."""
    name = platform.machine()
    return MACHINE_ALIASES.get(name, name)


def load_manifest(name: str | None = None) -> tuple[Path, dict]:
    """Return the native library manifest path and architecture entry."""
    architecture = name or machine()
    data = json.loads(MANIFEST_PATH.read_text())
    architectures = data.get("architectures", {})
    if architecture not in architectures:
        supported = ", ".join(sorted(architectures))
        raise BnkError(
            f"unsupported architecture {architecture}; supported: {supported or 'none'}",
            kind="runtime",
        )
    return MANIFEST_PATH, architectures[architecture]


def check_platform() -> None:
    if platform.system() != "Linux":
        raise BnkError("local runtimes require Linux", kind="runtime")
    _, manifest = load_manifest()
    libc, version = platform.libc_ver()
    minimum = tuple(map(int, manifest["glibc"].split(".")))
    if libc != "glibc" or tuple(map(int, version.split(".")[:2])) < minimum:
        raise BnkError(
            f"local runtimes require glibc {manifest['glibc']} or newer", kind="runtime"
        )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _extract_tar_zst(source: Path, destination: Path) -> None:
    if not shutil.which("zstd"):
        raise BnkError("zstd is needed to extract native runtime libraries", kind="runtime")
    with subprocess.Popen(
        ["zstd", "-dc", "--", str(source)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            with tarfile.open(fileobj=child.stdout, mode="r|") as archive:
                archive.extractall(destination, filter="data")
        except BaseException:
            child.terminate()
            raise
        finally:
            assert child.stdout is not None
            child.stdout.close()
        if child.wait():
            raise ValueError("could not decompress native library bundle")


def _fetch_bundle(manifest: dict, report: Callable[[str], None]) -> Path:
    override = os.environ.get("BNK_NATIVE_LIBS")
    if override:
        path = Path(override).expanduser().resolve()
        if not path.is_file():
            raise BnkError(f"native library bundle not found: {path}", kind="runtime")
        return path

    cache = cache_dir() / "native"
    cache.mkdir(parents=True, exist_ok=True)
    cached = cache / f"{manifest['sha256']}.tar.zst"
    if cached.is_file() and _sha256_file(cached) == manifest["sha256"]:
        return cached

    report(f"Downloading native runtime libraries for {manifest['platform']}")
    req = urllib.request.Request(manifest["url"], headers={"User-Agent": "bnk"})
    with tempfile.NamedTemporaryFile(dir=cache, prefix=".native-", delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            with urllib.request.urlopen(req, timeout=120) as response:
                shutil.copyfileobj(response, tmp)
            tmp.flush()
            if _sha256_file(temporary) != manifest["sha256"]:
                raise ValueError(f"checksum mismatch for {manifest['platform']} native library bundle")
            temporary.replace(cached)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    return cached


def install_libraries(destination: Path, report: Callable[[str], None]) -> None:
    _, manifest = load_manifest()
    report(f"Preparing native runtime libraries for {manifest['platform']}")
    bundle = _fetch_bundle(manifest, report)
    destination.mkdir(parents=True)
    _extract_tar_zst(bundle, destination)
    if not (destination / "lib").is_dir():
        raise ValueError("native library bundle is missing lib/")


def library_path(runtime: Path) -> str:
    """Return the library search path for an installed or staged runtime."""
    return f"{runtime / 'binaryninja'}:{runtime / 'native/lib'}"
