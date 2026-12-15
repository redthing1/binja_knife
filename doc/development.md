# Development

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --locked
uv run --locked bnk -h
uv run --locked python -m unittest discover -s tests -t . -v
```

The pure suite tests client, transport, and session behavior without importing Binary Ninja. Check API semantics in a matching Binary Ninja environment, including complete edit/save/reopen workflows.

## Runtime checks

With port 18812 free:

```sh
uv run --locked python scripts/check-runtime ./binaryninja-linux.tar.zst
```

The check uses temporary XDG directories and tests analysis, persistence, plugin updates, native load rejection, process recovery, and offline bundles. It requires Git, CMake, and C/C++ compilers. Original archives and prepared bundles are accepted.

`KNIFE_REPO` selects the Git repository used for Knife; setup resolves its `main` branch.

## Build

```sh
uv build
```

## Native dependencies

`src/bnk/runtime/defaults/libraries.json` pins the prebuilt Ubuntu 24.04 shared library bundles and checksums for each supported architecture. Rebuild with Docker or Podman:

```sh
./scripts/build-native-libs --tag TAG
```

Publish the resulting archives in `dist/native-libs/` to the matching release, review the manifest diff, and run the runtime check. Binary Ninja supplies Qt and Python; the host supplies glibc; `bnk` provides the headless Wayland server. Use `BNK_NATIVE_LIBS=PATH` to test a local bundle.
