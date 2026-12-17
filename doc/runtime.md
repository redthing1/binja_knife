# Local runtime

```sh
bnk runtime install ./binaryninja-linux.tar.zst
bnk open ./program
```

Supply a Linux Binary Ninja ZIP or tar archive with bundled Python. Setup requires x86-64 or AArch64, glibc 2.39+, `sh`, Git, zstd, and network access.

Use `--license-file PATH` if the archive lacks a license. `BN_LICENSE` overrides it at startup without being saved.

## Operation

```sh
bnk runtime status
bnk runtime logs
bnk runtime start
bnk runtime stop
bnk runtime uninstall
```

Ordinary commands start the runtime as needed. Binary Ninja runs headlessly against an embedded Wayland server and restarts after crashes. Save before stopping; shutdown discards in-memory sessions. Stop the runtime before reinstalling.

`runtime.log` uses `InfoLog` by default and rotates to `runtime.log.1` at 10 MiB on startup. Pass `bnk runtime start --debug` (or set `BNK_RUNTIME_DEBUG=1`) to launch Binary Ninja with `--debug` and `DebugLog`, or set `BNK_LOG_LEVEL` (`DebugLog`, `InfoLog`, `WarningLog`, `ErrorLog`, `AlertLog`).

Use `bnk open PATH --list-views` to inspect view types and `--view NAME` to choose one. Saved databases retain that choice.

`bnk runtime link` symlinks `~/binaryninja` and `~/.binaryninja` for direct Python or CMake use (`bnk runtime unlink` removes them); `bnk runtime sdk` prints the matching `binaryninja-api` path.

## Plugins

```sh
bnk runtime plugins
bnk runtime plugins add REPO
bnk runtime plugins add REPO --build cmake
bnk runtime plugins add REPO --build cargo
bnk runtime plugins update NAME
bnk runtime plugins remove NAME
```

`REPO` accepts a Git URL or local checkout. Inventory shows installed names, sources, commits, and load state. Omit `NAME` to update all plugins. Close all sessions before changing plugins; replacements are validated before activation.

Installation includes only Knife; startup preserves installed versions. Use `--ref REF` to pin an added plugin. See [Plugins](../README.md#plugins) for common companion plugins.

Python plugins install as directories. Their `requirements.txt` files and any `--dep PACKAGE` options resolve together with `uv` in the bundled Python environment.

Native builds use the SDK selected by the runtime's `api_REVISION.txt`.

- **CMake** uses the project's compilers and dependencies. Bnk sets `BN_API_PATH`,
  `BN_INSTALL_DIR`, and `BN_USER_PLUGINS_DIR`. Install rules target
  `BN_USER_PLUGINS_DIR`, which Binary Ninja's `bn_install_plugin` helper supports.
- **Cargo** requires a Rust toolchain supported by the SDK and libclang. The repository
  root contains `Cargo.toml` declaring a `cdylib` library and a committed `Cargo.lock`.
  Bnk redirects the Vector35 Rust SDK dependencies to the runtime's SDK in the
  temporary checkout.

To customize initial setup, pass `--plugins FILE` with manifest entries:

```text
<repo> [ref] [deps=a,b] [build=python|cmake|cargo]
```

Blank lines and comments are ignored.

## Bundles and storage

```sh
bnk runtime pack ./runtime.tar.zst
bnk runtime pack ./runtime-full.tar.zst --include-plugins
bnk runtime install ./runtime.tar.zst
```

Bundles install offline on compatible systems of the same architecture. By default, `pack` includes Binary Ninja, Knife, native libraries, and any stored license; pass `--include-plugins` to also include extra installed plugins and dependencies. Logs and analysis sessions are excluded.

| Default path | Contents | Override |
| --- | --- | --- |
| `~/.local/share/bnk/runtime` | Application and plugins | `XDG_DATA_HOME` |
| `~/.local/state/bnk` | Profile, logs, process state | `XDG_STATE_HOME` |
| `~/.cache/bnk` | Native library bundles and SDKs | `XDG_CACHE_HOME` |

## Existing installations

Link or copy [`plugin/`](../plugin/) into Binary Ninja's plugin directory as `knife_server`; the server starts automatically.

Use `--connect HOST:PORT` or `BNK_CONNECT` for another endpoint. These bypass local startup. When filesystems differ, `--server-path` accepts an absolute path visible to the plugin.
