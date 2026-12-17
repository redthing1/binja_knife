from __future__ import annotations

import os
import tarfile
import zipfile
from pathlib import Path
from typing import Annotated, Never

import typer

from bnk.client import BnkError
from bnk.runtime.paths import log_path, runtime_dir, state_dir

app = typer.Typer(
    help="Install and manage the local Binary Ninja runtime.",
    no_args_is_help=True,
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)

plugins_app = typer.Typer(
    help="Install, update, and inspect runtime plugins.",
    invoke_without_command=True,
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(plugins_app, name="plugins")


def _fail(error: Exception) -> Never:
    typer.echo(f"error: {error}", err=True)
    raise typer.Exit(1)


@app.command()
def install(
    archive: Annotated[Path, typer.Argument(help="Your Binja archive or a prepared runtime bundle.")],
    plugins: Annotated[Path | None, typer.Option(help="Plugin manifest to install alongside Knife.")] = None,
    license_file: Annotated[Path | None, typer.Option(help="License file if absent from the archive.")] = None,
) -> None:
    """Install, check, and start a local runtime."""
    from bnk.runtime.install import install as install_runtime
    try:
        destination = install_runtime(archive, plugins=plugins, license_file=license_file,
                                      report=lambda text: typer.echo(text, err=True))
        typer.echo(f"Runtime ready at {destination}")
    except (BnkError, OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        _fail(error)


@app.command()
def status() -> None:
    """Show installation and process state without starting anything."""
    from bnk.runtime.process import probe, supervisor_pid
    if not (runtime_dir() / "runtime.json").is_file():
        typer.echo("No local runtime installed. Use bnk runtime install ARCHIVE.")
        return
    pid = supervisor_pid(state_dir())
    state = "stopped" if pid is None else "ready" if probe() else "starting or restarting"
    typer.echo(f"runtime  {runtime_dir()}\nstate    {state}\nlog      {log_path()}")
    if pid is not None:
        typer.echo(f"pid      {pid}")


def _tail_lines(path: Path, count: int, chunk_size: int = 65536) -> str:
    """Read the last `count` LF-delimited lines from `path` in fixed-size chunks from EOF."""
    if count <= 0:
        return ""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        if position == 0:
            return ""
        chunks: list[bytes] = []
        newline_count = 0
        # Need count + 1 newlines when the file ends with '\n' so all `count` trailing lines are complete.
        needed = count + 1
        while position > 0 and newline_count < needed:
            step = min(chunk_size, position)
            position -= step
            handle.seek(position)
            chunk = handle.read(step)
            chunks.append(chunk)
            newline_count += chunk.count(b"\n")
        data = b"".join(reversed(chunks))
    parts = data.split(b"\n")
    if parts[-1] == b"":
        raw_lines = [part + b"\n" for part in parts[:-1]]
    else:
        raw_lines = [part + b"\n" for part in parts[:-1]] + [parts[-1]]
    return b"".join(raw_lines[-count:]).decode("utf-8", errors="replace")


@app.command()
def logs(
    lines: Annotated[int, typer.Option("--lines", "-n", min=1, help="Number of recent lines.")] = 80,
) -> None:
    """Show recent runtime output."""
    try:
        typer.echo(_tail_lines(log_path(), lines), nl=False)
    except FileNotFoundError:
        typer.echo("No runtime log yet.")
    except OSError as error:
        _fail(error)


@app.command()
def start(
    debug: Annotated[bool, typer.Option("--debug", help="Enable Binary Ninja debug logging.")] = False,
) -> None:
    """Start the local runtime."""
    from bnk.runtime.process import lock, read_manifest, start as start_runtime, supervisor_pid
    try:
        runtime, state = runtime_dir(), state_dir()
        with lock(state):
            read_manifest(runtime, require_python=True)
            already = supervisor_pid(state) is not None
            start_runtime(runtime, state, debug=debug)
        typer.echo("Runtime is already running." if already else "Runtime started.")
    except (BnkError, OSError, ValueError) as error:
        _fail(error)


@app.command()
def stop() -> None:
    """Stop the runtime, discarding its in-memory sessions."""
    from bnk.runtime.process import lock, stop as stop_runtime
    try:
        with lock(state_dir()):
            stopped = stop_runtime()
        typer.echo("Runtime stopped." if stopped else "Runtime is already stopped.")
    except (BnkError, OSError) as error:
        _fail(error)


@app.command()
def uninstall() -> None:
    """Stop and remove the local runtime."""
    from bnk.runtime.install import uninstall as uninstall_runtime
    try:
        removed = uninstall_runtime()
        typer.echo("Runtime uninstalled." if removed else "No local runtime installed.")
    except (BnkError, OSError) as error:
        _fail(error)


@app.command()
def pack(
    archive: Annotated[Path, typer.Argument(help="Destination .tar.zst (includes the bundled license).")],
    include_plugins: Annotated[
        bool,
        typer.Option("--include-plugins", help="Include extra installed plugins and their dependencies."),
    ] = False,
) -> None:
    """Package the base runtime for offline installation elsewhere."""
    from bnk.runtime.install import pack as pack_runtime
    try:
        pack_runtime(archive, include_plugins=include_plugins)
        typer.echo(f"Packed {archive}")
    except (BnkError, OSError, ValueError, tarfile.TarError) as error:
        _fail(error)


@app.command()
def link() -> None:
    """Symlink ~/binaryninja and ~/.binaryninja to the local runtime."""
    from bnk.runtime.install import link as link_runtime
    try:
        for link_path, target in link_runtime():
            typer.echo(f"{link_path} -> {target}")
    except (BnkError, OSError, ValueError) as error:
        _fail(error)


@app.command()
def unlink() -> None:
    """Remove ~/binaryninja and ~/.binaryninja runtime symlinks."""
    from bnk.runtime.install import unlink as unlink_runtime
    try:
        removed = unlink_runtime()
        if not removed:
            typer.echo("No runtime links to remove.")
            return
        for link_path in removed:
            typer.echo(f"Removed {link_path}")
    except (BnkError, OSError) as error:
        _fail(error)


@app.command()
def sdk() -> None:
    """Ensure the matching binaryninja-api checkout exists and print its path."""
    from bnk.runtime.install import sdk as ensure_runtime_sdk
    try:
        typer.echo(ensure_runtime_sdk())
    except (BnkError, OSError, ValueError) as error:
        _fail(error)


@plugins_app.callback()
def plugins(context: typer.Context) -> None:
    """Show desired sources, installed versions, and current load state."""
    if context.invoked_subcommand:
        return
    from bnk.runtime.plugins import health, running
    from bnk.runtime.process import read_manifest, supervisor_pid, validate_plugin_receipts
    try:
        metadata = read_manifest(runtime_dir(), require_plugins=True)
        receipts = validate_plugin_receipts(metadata["plugins"], require_source=True, require_commit=True)
        loaded = health() if supervisor_pid(state_dir()) is not None else None
        for item in receipts:
            state = "stopped"
            if loaded is not None:
                state = "running" if running(item, loaded) else "failed or unrecognized"
            typer.echo(f"{item['name']}  {state}")
            typer.echo(f"  source  {item['repo']} @ {item['ref']}")
            typer.echo(f"  commit  {item['commit']} ({item['build']})")
            if item.get("api_commit"):
                typer.echo(f"  api     {item['api_commit']}")
            typer.echo("  files   " + ", ".join(item["artifacts"]))
    except (BnkError, OSError, ValueError) as error:
        _fail(error)


@plugins_app.command("add")
def plugins_add(
    repo: Annotated[str, typer.Argument(help="Plugin Git repository.")],
    ref: Annotated[str, typer.Option(help="Git ref to resolve.")] = "main",
    build: Annotated[str, typer.Option(help="Build method: python, cmake, or cargo.")] = "python",
    deps: Annotated[list[str] | None, typer.Option("--dep", help="Additional Python dependency; repeatable.")] = None,
) -> None:
    """Install and validate a plugin."""
    from bnk.runtime.plugins import PluginSpec
    from bnk.runtime.install import change_plugins
    try:
        change_plugins(spec=PluginSpec(repo, ref, deps or [], build), report=lambda text: typer.echo(text, err=True))
        typer.echo("Plugin ready.")
    except (BnkError, OSError, ValueError) as error:
        _fail(error)


@plugins_app.command("update")
def plugins_update(name: Annotated[str | None, typer.Argument(help="Installed name; omit to update all.")] = None) -> None:
    """Update one plugin or all configured refs."""
    from bnk.runtime.install import change_plugins
    try:
        change_plugins(name=name, report=lambda text: typer.echo(text, err=True))
        typer.echo("Plugins ready.")
    except (BnkError, OSError, ValueError) as error:
        _fail(error)


@plugins_app.command("remove")
def plugins_remove(name: Annotated[str, typer.Argument(help="Installed plugin name to remove.")]) -> None:
    """Remove an installed plugin."""
    from bnk.runtime.install import change_plugins
    try:
        change_plugins(remove=name, report=lambda text: typer.echo(text, err=True))
        typer.echo("Plugin removed.")
    except (BnkError, OSError, ValueError) as error:
        _fail(error)
