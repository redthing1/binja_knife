from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import signal
import socket
import stat
import struct
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from bnk.cli import app
from bnk.client import BnkError
from bnk.runtime.install import (
    RUNTIME_FORMAT, activate, change_plugins, install, link, pack, trim_binaryninja, uninstall, unlink, unpack,
    validate,
)
from bnk.runtime.plugins import PluginSpec, plugin_spec
from bnk.runtime.native import library_path, load_manifest
from bnk.runtime.process import (
    DEFAULT_LOG_LEVEL, ensure_started, environment, log_level, prepare_profile, rotate_log, start as start_runtime,
    stop, supervise,
)
from bnk.runtime.wayland import HeadlessWaylandServer


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.env = patch.dict(os.environ, {
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_STATE_HOME": str(self.root / "state"),
        })
        self.env.start()
        os.environ.pop("BNK_RUNTIME_DEBUG", None)
        os.environ.pop("BNK_LOG_LEVEL", None)
        self.addCleanup(self.env.stop)
        self.runtime = self.root / "data/bnk/runtime"
        self.runtime.mkdir(parents=True)
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313"}))
        self.runner = CliRunner()

    def test_default_connection_starts_once_before_retry(self):
        error = BnkError("refused", kind="connection", details={"connect_failed": True})
        with patch("bnk.cli.request", side_effect=[error, {"items": []}]) as remote, \
             patch("bnk.runtime.process.ensure_started") as start:
            result = self.runner.invoke(app, ["sessions"])
        self.assertEqual(result.exit_code, 0, result.output)
        start.assert_called_once_with()
        self.assertEqual(remote.call_count, 2)

    def test_explicit_endpoint_and_environment_never_start_a_runtime(self):
        error = BnkError("refused", kind="connection", details={"connect_failed": True})
        for args, env in ((["--connect", "127.0.0.1:18812", "sessions"], {}),
                          (["sessions"], {"BNK_CONNECT": "127.0.0.1:18812"})):
            with self.subTest(args=args, env=env), \
                 patch("bnk.cli.request", side_effect=error) as remote, \
                 patch("bnk.runtime.process.ensure_started") as start:
                result = self.runner.invoke(app, args, env=env)
                self.assertEqual(result.exit_code, 1)
                start.assert_not_called()
                remote.assert_called_once()

    def test_lost_response_does_not_retry_an_edit(self):
        with patch("bnk.cli.request", side_effect=BnkError("lost", kind="connection")) as remote, \
             patch("bnk.runtime.process.ensure_started") as start:
            result = self.runner.invoke(app, ["patch", "0x1000", "90"])
        self.assertEqual(result.exit_code, 1)
        start.assert_not_called()
        remote.assert_called_once()

    def test_uninstalled_client_keeps_existing_connection_behavior(self):
        (self.runtime / "runtime.json").unlink()
        error = BnkError("refused", kind="connection", details={"connect_failed": True})
        with patch("bnk.cli.request", side_effect=error), \
             patch("bnk.runtime.process.ensure_started") as start:
            result = self.runner.invoke(app, ["sessions"])
        self.assertEqual(result.exit_code, 1)
        start.assert_not_called()

    def test_runtime_status_and_logs_do_not_start_server(self):
        with patch("bnk.runtime.process.ensure_started") as start:
            status = self.runner.invoke(app, ["runtime", "status"])
            logs = self.runner.invoke(app, ["runtime", "logs"])
        self.assertEqual(status.exit_code, 0, status.output)
        self.assertIn("stopped", status.output)
        self.assertEqual(logs.exit_code, 0, logs.output)
        start.assert_not_called()

    def test_stale_pid_record_never_signals_an_unowned_process(self):
        state = self.root / "state/bnk"
        state.mkdir(parents=True)
        (state / "supervisor.lock").touch()
        (state / "process.json").write_text(json.dumps({"pid": os.getpid(), "identity": "old"}))
        with patch("bnk.runtime.process.os.kill") as kill:
            self.assertFalse(stop(state))
        kill.assert_not_called()

    def archive(self, name, *, link=None):
        source = self.root / "input.tar"
        with tarfile.open(source, "w") as archive:
            item = tarfile.TarInfo(name)
            if link is not None:
                item.type = tarfile.SYMTYPE
                item.linkname = link
                archive.addfile(item)
            else:
                item.mode = 0o755
                item.size = 5
                archive.addfile(item, io.BytesIO(b"hello"))
        return source

    def test_archive_rejects_path_and_symlink_escape(self):
        for name, link in (("../escaped", None), ("bin/link", "../../escaped")):
            with self.subTest(name=name):
                destination = self.root / "extracted"
                destination.mkdir(exist_ok=True)
                with self.assertRaises(tarfile.FilterError):
                    unpack(self.archive(name, link=link), destination)
                self.assertFalse((self.root / "escaped").exists())

    def test_archive_preserves_executable_permissions(self):
        destination = self.root / "extracted"
        destination.mkdir()
        unpack(self.archive("binaryninja/binaryninja"), destination)
        self.assertTrue(os.access(destination / "binaryninja/binaryninja", os.X_OK))

    def test_zip_rejects_path_escape(self):
        source = self.root / "input.zip"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("../escaped", "bad")
        with self.assertRaises(ValueError):
            unpack(source, self.root / "extracted")
        self.assertFalse((self.root / "escaped").exists())

    def test_zip_preserves_relative_links_and_rejects_external_links(self):
        for target in ("binaryninja", "../../escaped"):
            with self.subTest(target=target):
                source = self.root / "links.zip"
                with zipfile.ZipFile(source, "w") as archive:
                    archive.writestr("bin/binaryninja", "sample")
                    link = zipfile.ZipInfo("bin/link")
                    link.create_system = 3
                    link.external_attr = (stat.S_IFLNK | 0o777) << 16
                    archive.writestr(link, target)
                destination = self.root / ("safe" if target == "binaryninja" else "unsafe")
                if target == "binaryninja":
                    unpack(source, destination)
                    self.assertTrue((destination / "bin/link").is_symlink())
                    self.assertEqual((destination / "bin/link").read_text(), "sample")
                else:
                    with self.assertRaises(ValueError):
                        unpack(source, destination)

    def test_native_manifests_cover_both_runtime_architectures(self):
        for name in ("x86_64", "aarch64"):
            with self.subTest(name=name):
                path, manifest = load_manifest(name)
                self.assertEqual(path.name, "libraries.json")
                self.assertEqual(manifest["platform"], f"linux-{name}")
                self.assertEqual(manifest["glibc"], "2.39")
                self.assertTrue(manifest["url"].endswith(f"bnk-native-linux-{name}.tar.zst"))
                self.assertEqual(len(manifest["sha256"]), 64)

    def test_unknown_architecture_is_rejected_clearly(self):
        with self.assertRaises(BnkError) as error:
            load_manifest("riscv64")
        self.assertIn("unsupported architecture riscv64", str(error.exception))
        self.assertIn("aarch64", str(error.exception))

    def test_library_path_uses_flat_native_lib_dir(self):
        self.assertEqual(
            library_path(self.runtime).split(":"),
            [
                str(self.runtime / "binaryninja"),
                str(self.runtime / "native/lib"),
            ],
        )

    def test_headless_wayland_server_handles_sync_and_xdg_configure(self):
        def pack_msg(obj_id: int, op: int, payload: bytes = b"") -> bytes:
            return struct.pack("<II", obj_id, ((8 + len(payload)) << 16) | op) + payload

        def read_until(sock: socket.socket, pred) -> list[tuple[int, int, bytes]]:
            sock.settimeout(2.0)
            buf = bytearray()
            out: list[tuple[int, int, bytes]] = []
            while not pred(out):
                chunk = sock.recv(65536)
                self.assertTrue(chunk, "Wayland server closed connection early")
                buf.extend(chunk)
                while len(buf) >= 8:
                    oid, size_op = struct.unpack_from("<II", buf, 0)
                    size = size_op >> 16
                    if len(buf) < size:
                        break
                    out.append((oid, size_op & 0xFFFF, bytes(buf[8:size])))
                    del buf[:size]
            return out

        with HeadlessWaylandServer() as server:
            self.assertTrue(server.socket_path.is_socket())
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(server.socket_path))
                # wl_display.get_registry(2) + wl_display.sync(3)
                client.sendall(pack_msg(1, 1, struct.pack("<I", 2)) + pack_msg(1, 0, struct.pack("<I", 3)))
                msgs = read_until(
                    client,
                    lambda ms: any(oid == 1 and op == 1 and payload == struct.pack("<I", 3) for oid, op, payload in ms),
                )
                self.assertTrue(any(oid == 2 and op == 0 for oid, op, _ in msgs))
                self.assertTrue(any(oid == 3 and op == 0 for oid, op, _ in msgs))

                # Bind wl_compositor(4), xdg_wm_base(5), create_surface(6), get_xdg_surface(7), get_toplevel(8), commit
                def bind(reg: int, name: int, iface: str, ver: int, new_id: int) -> bytes:
                    raw = iface.encode() + b"\x00"
                    raw += b"\x00" * ((-len(raw)) % 4)
                    return pack_msg(reg, 0, struct.pack("<II", name, len(iface) + 1) + raw + struct.pack("<II", ver, new_id))

                client.sendall(
                    bind(2, 1, "wl_compositor", 4, 4)
                    + bind(2, 4, "xdg_wm_base", 2, 5)
                    + pack_msg(4, 0, struct.pack("<I", 6))        # wl_compositor.create_surface(6)
                    + pack_msg(5, 2, struct.pack("<II", 7, 6))    # xdg_wm_base.get_xdg_surface(7, 6)
                    + pack_msg(7, 1, struct.pack("<I", 8))        # xdg_surface.get_toplevel(8)
                    + pack_msg(6, 6)                              # wl_surface.commit()
                )
                msgs = read_until(client, lambda ms: any(oid == 7 and op == 0 for oid, op, _ in ms))
                self.assertTrue(any(oid == 8 and op == 0 for oid, op, _ in msgs))  # xdg_toplevel.configure
        self.assertFalse(server.runtime_dir.exists())

    def test_plugin_manifest_has_explicit_build_and_dependencies(self):
        self.assertEqual(plugin_spec("https://example.test/plugin.git"),
                         PluginSpec("https://example.test/plugin.git"))
        self.assertEqual(plugin_spec("https://example.test/plugin.git main deps=msgpack,foo"),
                         PluginSpec("https://example.test/plugin.git", "main", ["msgpack", "foo"]))
        self.assertEqual(plugin_spec("repo deps=msgpack"), PluginSpec("repo", deps=["msgpack"]))
        self.assertEqual(plugin_spec("repo build=cmake"), PluginSpec("repo", build="cmake"))
        self.assertEqual(plugin_spec("repo build=cargo"), PluginSpec("repo", build="cargo"))
        with self.assertRaisesRegex(ValueError, "Python dependencies"):
            plugin_spec("repo build=cargo deps=msgpack")
        with self.assertRaises(ValueError):
            plugin_spec("repo main unexpected")

    def test_local_plugin_repository_is_recorded_as_an_absolute_path(self):
        from contextlib import chdir
        with chdir(self.root):
            spec = PluginSpec("./data/../data")
        self.assertEqual(spec.repo, str(self.root / "data"))
        self.assertEqual(spec.name, "data")

    def prepared_archive(self):
        source = self.root / "bundle.tar"
        with tarfile.open(source, "w") as archive:
            item = tarfile.TarInfo("runtime/runtime.json")
            content = json.dumps({"format": RUNTIME_FORMAT, "python": "313"}).encode()
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
        return source

    def test_update_preparation_failure_keeps_original_files_and_restarts(self):
        from bnk.runtime.install import change_plugins
        record = {"name": "example", "repo": "example", "ref": "main", "deps": [],
                  "build": "python", "commit": "before", "artifacts": ["plugins/example"]}
        metadata = {"format": RUNTIME_FORMAT, "python": "313", "plugins": [record]}
        (self.runtime / "runtime.json").write_text(json.dumps(metadata))
        original = self.runtime / "plugins/example"
        original.mkdir(parents=True)
        (original / "__init__.py").write_text("original")
        with patch("bnk.runtime.install.supervisor_pid", return_value=None), \
             patch("bnk.runtime.install.prepare", side_effect=BnkError("build failed")), \
             patch("bnk.runtime.install.start") as restart:
            with self.assertRaisesRegex(BnkError, "build failed"):
                change_plugins(name="example")
        self.assertEqual((original / "__init__.py").read_text(), "original")
        self.assertEqual(json.loads((self.runtime / "runtime.json").read_text()), metadata)
        restart.assert_called_once()
        self.assertEqual(list((self.root / "data/bnk").glob(".plugins-*")), [])

    def test_plugin_validation_rejects_native_library_that_did_not_load(self):
        from bnk.runtime.plugins import validate_plugins
        (self.runtime / "runtime.json").write_text(json.dumps({"plugins": [
            {"name": "native", "build": "cmake", "artifacts": ["plugins/native.so"]}]}))
        with patch("bnk.runtime.plugins.health", return_value={"native.so": False}), \
             patch("bnk.runtime.plugins.time.monotonic", side_effect=[0, 11]):
            with self.assertRaisesRegex(BnkError, "native"):
                validate_plugins(self.runtime, 12345)

    def test_failed_stop_releases_maintenance(self):
        from bnk.runtime.install import change_plugins
        from knife.sessions import SessionStore
        from tests.test_sessions import FakeView

        binary = self.root / "binary"
        binary.touch()
        sessions = SessionStore(lambda *args, **kwargs: FakeView())
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313", "plugins": [
            {"name": "example", "repo": "example", "ref": "main", "deps": [],
             "build": "python", "artifacts": ["plugins/example"]}]}))
        with patch("bnk.runtime.install.supervisor_pid", return_value=123), \
             patch("bnk.runtime.install.stop", side_effect=BnkError("stop failed")), \
             patch("bnk.runtime.install.start"), \
             patch("bnk.runtime.install.request", side_effect=lambda endpoint, action, args=None:
                   sessions.maintenance(None, args or {})):
            with self.assertRaisesRegex(BnkError, "stop failed"):
                change_plugins(name="example")
        sessions.open(None, {"path": str(binary)})

    def test_failed_validation_preserves_previous_installation(self):
        (self.runtime / "previous").write_text("keep")
        with patch("bnk.runtime.install.check_platform"), \
             patch("bnk.runtime.install.start", side_effect=BnkError("startup failed")), \
             patch("bnk.runtime.install.stop", return_value=False):
            with self.assertRaises(BnkError):
                install(self.prepared_archive(), report=lambda text: None)
        self.assertEqual((self.runtime / "previous").read_text(), "keep")
        self.assertEqual(list((self.root / "data/bnk").glob(".install-*")), [])

    def test_failed_activation_rolls_back_previous_installation(self):
        (self.runtime / "previous").write_text("keep")
        with patch("bnk.runtime.install.check_platform"), \
             patch("bnk.runtime.install.start", side_effect=[None, BnkError("port occupied")]), \
             patch("bnk.runtime.install.validate_plugins"), \
             patch("bnk.runtime.install.stop", return_value=False):
            with self.assertRaises(BnkError):
                install(self.prepared_archive(), report=lambda text: None)
        self.assertEqual((self.runtime / "previous").read_text(), "keep")

    def test_failed_rollback_survives_staging_cleanup(self):
        (self.runtime / "original").write_text("keep")
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            staged = Path(directory) / "staged"
            staged.mkdir()
            (staged / "replacement").write_text("new")
            with patch("bnk.runtime.install.start", side_effect=BnkError("startup failed")), \
                 patch("bnk.runtime.install.stop", side_effect=BnkError("stop failed")):
                with self.assertRaisesRegex(BnkError, "previous installation retained"):
                    activate(staged, self.runtime, self.root / "state")
        previous = self.runtime.with_name("runtime.previous")
        self.assertEqual((previous / "original").read_text(), "keep")
        self.assertTrue((self.runtime / "replacement").exists())

    def test_activation_preserves_an_existing_recovery_copy(self):
        previous = self.runtime.with_name("runtime.previous")
        previous.mkdir()
        (previous / "original").write_text("keep")
        staged = self.root / "staged"
        staged.mkdir()
        with self.assertRaisesRegex(BnkError, "needs recovery"):
            activate(staged, self.runtime, self.root / "state")
        self.assertEqual((previous / "original").read_text(), "keep")
        self.assertTrue(staged.exists())

    def test_link_and_unlink_respect_existing_paths(self):
        (self.runtime / "binaryninja").mkdir(parents=True)
        (self.runtime / "plugins").mkdir()
        (self.runtime / "python").mkdir()
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313"}))
        home = self.root / "home"
        home.mkdir()
        with patch.dict(os.environ, {"HOME": str(home)}):
            # Existing non-bnk directory blocks linking cleanly without partial symlinks.
            (home / ".binaryninja").mkdir()
            with self.assertRaisesRegex(BnkError, "already exists"):
                link()
            self.assertFalse((home / "binaryninja").exists())

            (home / ".binaryninja").rmdir()
            link()
            link()  # idempotent
            self.assertEqual((home / "binaryninja").resolve(), (self.runtime / "binaryninja").resolve())
            self.assertEqual((home / ".binaryninja").resolve(), (self.root / "state/bnk/profile").resolve())

            removed = unlink()
            self.assertEqual(len(removed), 2)
            self.assertFalse((home / "binaryninja").is_symlink())
            self.assertFalse((home / ".binaryninja").is_symlink())

    def test_plugins_remove_deletes_artifacts_and_protects_knife_server(self):
        knife = {"name": "knife_server", "repo": "knife", "ref": "main", "deps": [],
                 "build": "python", "commit": "a", "artifacts": ["plugins/knife_server"]}
        extra = {"name": "extra", "repo": "extra", "ref": "main", "deps": [],
                 "build": "cmake", "commit": "b", "artifacts": ["plugins/extra.so"]}
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313", "plugins": [knife, extra]}))
        (self.runtime / "plugins/knife_server").mkdir(parents=True)
        (self.runtime / "plugins/extra.so").write_bytes(b"elf")
        with self.assertRaisesRegex(ValueError, "cannot remove knife_server"):
            change_plugins(remove="knife_server")
        with patch("bnk.runtime.install.supervisor_pid", return_value=None), \
             patch("bnk.runtime.install.validate"), \
             patch("bnk.runtime.install.start"), \
             patch("bnk.runtime.install.validate_plugins"):
            change_plugins(remove="extra", report=lambda text: None)
        self.assertFalse((self.runtime / "plugins/extra.so").exists())
        self.assertEqual(json.loads((self.runtime / "runtime.json").read_text())["plugins"], [knife])

    def test_uninstall_stops_unlinks_and_removes_runtime(self):
        (self.runtime / "binaryninja").mkdir(parents=True)
        (self.runtime / "plugins").mkdir()
        (self.runtime / "python").mkdir()
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313"}))
        home = self.root / "home"
        home.mkdir()
        with patch.dict(os.environ, {"HOME": str(home)}), \
             patch("bnk.runtime.install.stop", return_value=False):
            link()
            self.assertTrue(uninstall())
            self.assertFalse(self.runtime.exists())
            self.assertFalse((self.root / "state/bnk/profile").exists())
            self.assertFalse((home / "binaryninja").is_symlink())
            self.assertFalse((home / ".binaryninja").is_symlink())
            self.assertFalse(uninstall())

    def test_trim_binaryninja_prunes_unused_files_and_deduplicates_python(self):
        bn = self.root / "bn"
        for rel in (
            "api-docs/index.html",
            "docs/guide.html",
            "plugins/lldb/lib/liblldb.so",
            "plugins/libdebuggercore.so",
            "plugins/libtriage.so",
            "plugins/libghidra.so",
            "plugins/Vector35_snippets/plugin.json",
            "plugins/libarch_arm64.so",
            "python3/PySide6/QtWidgets.abi3.so",
            "python/binaryninjaui/ui.so",
            "python/binaryninja/__init__.py",
            "python/binaryninja/__pycache__/__init__.cpython-313.pyc",
            "libQt6Core.so.6.11.1",
            "libQt6Qml.so.6.11.1",
            "qt/platforms/libqwayland.so",
            "qt/platforms/libqxcb.so",
            "qt/wayland-shell-integration/libxdg-shell.so",
            "qt/wayland-shell-integration/libivi-shell.so",
            "qt/translations/qt_fr.qm",
        ):
            target = bn / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"data")

        # Bundled Python stdlib zip (with dead static lib + lib-dynload + ensurepip) and duplicate copy.
        bundled_lib = bn / "plugins/python/bundled-python3/lib"
        bundled_lib.mkdir(parents=True, exist_ok=True)
        z1 = bundled_lib / "python313.zip"
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("os.py", "pass\n")
            zf.writestr("config-3.13-x86_64-linux-gnu/libpython3.13.a", b"A" * 1024)
            zf.writestr("lib-dynload/_ssl.so", b"B" * 512)
            zf.writestr("ensurepip/_bundled/pip.whl", b"C" * 512)
        z2 = bundled_lib / "python3.13.14.zip"
        z2.write_bytes(z1.read_bytes())

        # Unpacked dynload + internal C test extension.
        dyn = bundled_lib / "python3.13/lib-dynload"
        dyn.mkdir(parents=True, exist_ok=True)
        (dyn / "_ssl.cpython-313-x86_64-linux-gnu.so").write_bytes(b"real-ext")
        (dyn / "_testcapi.cpython-313-x86_64-linux-gnu.so").write_bytes(b"test-ext")

        # Duplicate libpython copies.
        py_lib = bn / "plugins/python/lib"
        py_lib.mkdir(parents=True, exist_ok=True)
        (py_lib / "libpython3.13.so.1.0").write_bytes(b"libpython-payload")
        (py_lib / "libpython3.13.so").write_bytes(b"libpython-payload")

        with patch("bnk.runtime.install._strip_unneeded"):
            trim_binaryninja(bn)

        # Trimmed away:
        for removed in (
            "api-docs", "docs", "plugins/lldb", "plugins/libdebuggercore.so",
            "plugins/libtriage.so", "plugins/libghidra.so", "plugins/Vector35_snippets",
            "python3/PySide6", "python/binaryninjaui", "python/binaryninja/__pycache__",
            "libQt6Qml.so.6.11.1", "qt/platforms/libqxcb.so",
            "qt/wayland-shell-integration/libivi-shell.so", "qt/translations",
            "plugins/python/bundled-python3/lib/python3.13/lib-dynload/_testcapi.cpython-313-x86_64-linux-gnu.so",
        ):
            self.assertFalse((bn / removed).exists(), f"expected {removed} to be trimmed")

        # Preserved:
        for kept in (
            "plugins/libarch_arm64.so", "python/binaryninja/__init__.py",
            "libQt6Core.so.6.11.1", "qt/platforms/libqwayland.so",
            "qt/wayland-shell-integration/libxdg-shell.so",
            "plugins/python/bundled-python3/lib/python3.13/lib-dynload/_ssl.cpython-313-x86_64-linux-gnu.so",
        ):
            self.assertTrue((bn / kept).exists(), f"expected {kept} to be kept")

        # Repacked stdlib zip drops dead entries and duplicate zip becomes a relative symlink.
        with zipfile.ZipFile(z1) as zf:
            self.assertEqual(zf.namelist(), ["os.py"])
        self.assertTrue(z2.is_symlink())
        self.assertEqual(os.readlink(z2), "python313.zip")

        # Duplicate libpython becomes a relative symlink.
        self.assertTrue((py_lib / "libpython3.13.so").is_symlink())
        self.assertEqual(os.readlink(py_lib / "libpython3.13.so"), "libpython3.13.so.1.0")

    def test_pack_defaults_to_knife_only_base_and_include_plugins_keeps_all(self):
        knife = {"name": "knife_server", "repo": "knife", "ref": "main", "deps": [],
                 "build": "python", "commit": "a", "artifacts": ["plugins/knife_server"]}
        extra = {"name": "extra", "repo": "extra", "ref": "main", "deps": ["pkg"],
                 "build": "python", "commit": "b", "artifacts": ["plugins/extra"]}
        native = {"name": "native", "repo": "native", "ref": "main", "deps": [],
                  "build": "cmake", "commit": "c", "artifacts": ["plugins/native.so"]}
        (self.runtime / "runtime.json").write_text(json.dumps({
            "format": RUNTIME_FORMAT, "python": "313", "plugins": [knife, extra, native],
        }))
        (self.runtime / "plugins/knife_server/__pycache__").mkdir(parents=True)
        (self.runtime / "plugins/knife_server/__init__.py").write_text("ok = True\n")
        (self.runtime / "plugins/knife_server/__pycache__/__init__.cpython-313.pyc").write_bytes(b"pyc")
        (self.runtime / "plugins/extra").mkdir(parents=True)
        (self.runtime / "plugins/extra/__init__.py").write_text("extra = True\n")
        (self.runtime / "plugins/native.so").write_bytes(b"elf")
        (self.runtime / "python/site-packages/pkg/__pycache__").mkdir(parents=True)
        (self.runtime / "python/site-packages/pkg/mod.py").write_text("x = 1\n")
        (self.runtime / "python/site-packages/pkg/__pycache__/mod.cpython-313.pyc").write_bytes(b"pyc")

        base_bundle = self.root / "base.tar.zst"
        pack(base_bundle)
        base_out = self.root / "base"
        base_out.mkdir()
        unpack(base_bundle, base_out)
        self.assertTrue((base_out / "runtime/plugins/knife_server/__init__.py").is_file())
        self.assertFalse((base_out / "runtime/plugins/knife_server/__pycache__").exists())
        self.assertFalse((base_out / "runtime/plugins/extra").exists())
        self.assertFalse((base_out / "runtime/plugins/native.so").exists())
        self.assertTrue((base_out / "runtime/python/site-packages").is_dir())
        self.assertEqual(list((base_out / "runtime/python/site-packages").iterdir()), [])
        base_meta = json.loads((base_out / "runtime/runtime.json").read_text())
        self.assertIn("arch", base_meta)
        self.assertEqual([item["name"] for item in base_meta["plugins"]], ["knife_server"])

        full_bundle = self.root / "full.tar.zst"
        pack(full_bundle, include_plugins=True)
        full_out = self.root / "full"
        full_out.mkdir()
        unpack(full_bundle, full_out)
        self.assertTrue((full_out / "runtime/plugins/extra/__init__.py").is_file())
        self.assertTrue((full_out / "runtime/plugins/native.so").is_file())
        self.assertTrue((full_out / "runtime/python/site-packages/pkg/mod.py").is_file())
        self.assertFalse((full_out / "runtime/python/site-packages/pkg/__pycache__").exists())
        full_meta = json.loads((full_out / "runtime/runtime.json").read_text())
        self.assertIn("arch", full_meta)
        self.assertEqual([item["name"] for item in full_meta["plugins"]], ["knife_server", "extra", "native"])

    def test_prepared_bundle_rejects_mismatched_architecture(self):
        source = self.root / "wrong-arch.tar"
        with tarfile.open(source, "w") as archive:
            item = tarfile.TarInfo("runtime/runtime.json")
            content = json.dumps({"format": RUNTIME_FORMAT, "python": "313", "arch": "aarch64"}).encode()
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
        with patch("bnk.runtime.install.check_platform"), \
             patch("bnk.runtime.install.machine", return_value="x86_64"):
            with self.assertRaisesRegex(BnkError, "bundle is for aarch64, not x86_64"):
                install(source, report=lambda text: None)

    def test_provision_without_manifest_installs_only_knife_server(self):
        from bnk.runtime.plugins import provision
        with patch("bnk.runtime.plugins.prepare", return_value={
            "name": "knife_server", "build": "python", "deps": [], "artifacts": ["plugins/knife_server"],
        }) as prep:
            receipts = provision(self.runtime, None, report=lambda text: None)
        prep.assert_called_once()
        self.assertEqual(prep.call_args.args[2], "knife_server")
        self.assertEqual([item["name"] for item in receipts], ["knife_server"])
        self.assertTrue((self.runtime / "python/site-packages").is_dir())

    def test_prepare_profile_defaults_to_info_merges_settings_and_prunes_stale_python(self):
        (self.runtime / "plugins").mkdir(parents=True)
        (self.runtime / "python").mkdir(parents=True)
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313"}))
        state = self.root / "state/bnk"
        profile = state / "profile"
        profile.mkdir(parents=True)
        stale = profile / "python312"
        stale.symlink_to(self.runtime / "python", target_is_directory=True)
        non_ascii = profile / "python²"
        non_ascii.symlink_to(self.runtime / "python", target_is_directory=True)
        user_link = profile / "python_scripts"
        user_link.symlink_to(self.runtime / "plugins", target_is_directory=True)
        user_dir = profile / "python311"
        user_dir.mkdir()
        (profile / "settings.json").write_text(json.dumps({"analysis.limits.maxFunctionSize": 131072}))

        prepare_profile(self.runtime, state)

        self.assertFalse(stale.exists() or stale.is_symlink())
        self.assertTrue((profile / "python313").is_symlink())
        self.assertTrue(non_ascii.is_symlink())
        self.assertTrue(user_link.is_symlink())
        self.assertTrue(user_dir.is_dir())
        self.assertEqual(list(profile.glob(".settings-*")), [])
        settings = json.loads((profile / "settings.json").read_text())
        self.assertEqual(settings["ui.log.minLevel"], DEFAULT_LOG_LEVEL)
        self.assertEqual(settings["analysis.limits.maxFunctionSize"], 131072)

        prepare_profile(self.runtime, state, debug=True)
        self.assertEqual(json.loads((profile / "settings.json").read_text())["ui.log.minLevel"], "DebugLog")

        # preserve_log_level (used by link()) keeps active DebugLog unless env overrides it.
        prepare_profile(self.runtime, state, preserve_log_level=True)
        self.assertEqual(json.loads((profile / "settings.json").read_text())["ui.log.minLevel"], "DebugLog")

        with patch.dict(os.environ, {"BNK_RUNTIME_DEBUG": "1"}):
            prepare_profile(self.runtime, state)
            self.assertEqual(json.loads((profile / "settings.json").read_text())["ui.log.minLevel"], "DebugLog")

        with patch.dict(os.environ, {"BNK_LOG_LEVEL": "warning"}):
            prepare_profile(self.runtime, state, debug=True)
            self.assertEqual(json.loads((profile / "settings.json").read_text())["ui.log.minLevel"], "WarningLog")

        # Corrupt settings.json is recovered cleanly.
        (profile / "settings.json").write_text("{broken json")
        prepare_profile(self.runtime, state)
        self.assertEqual(json.loads((profile / "settings.json").read_text())["ui.log.minLevel"], DEFAULT_LOG_LEVEL)

        with patch.dict(os.environ, {"BNK_LOG_LEVEL": "bogus"}):
            fresh_state = self.root / "fresh-state"
            with self.assertRaisesRegex(BnkError, "unsupported BNK_LOG_LEVEL"):
                prepare_profile(self.runtime, fresh_state)
            self.assertFalse((fresh_state / "profile").exists())
            with self.assertRaisesRegex(BnkError, "unsupported BNK_LOG_LEVEL"):
                log_level()
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), \
                 patch("bnk.runtime.process.supervisor_pid", return_value=None):
                with self.assertRaisesRegex(BnkError, "unsupported BNK_LOG_LEVEL"):
                    ensure_started()
            self.assertEqual(stderr.getvalue(), "")

    def test_environment_strips_host_vars_and_sets_bn_log_level(self):
        (self.runtime / "plugins").mkdir(parents=True)
        (self.runtime / "python").mkdir(parents=True)
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313"}))
        state = self.root / "state/bnk"

        class DummyWayland:
            runtime_dir = self.root / "wayland"
            display_name = "wayland-0"

        polluted = {
            "DISPLAY": ":0",
            "BN_LOG_LEVEL": "Debug",
            "QT_QPA_PLATFORMTHEME": "gtk3",
            "QT_IM_MODULE": "ibus",
            "QT_STYLE_OVERRIDE": "kvantum",
            "PYTHONSTARTUP": "/tmp/startup.py",
            "PYTHONNOUSERSITE": "1",
            "PYTHONUSERBASE": "/tmp/userbase",
        }
        with patch.dict(os.environ, polluted):
            env = environment(self.runtime, state, 18812, DummyWayland())  # type: ignore[arg-type]
        for key in polluted:
            if key != "BN_LOG_LEVEL":
                self.assertNotIn(key, env)
        self.assertEqual(env["BN_LOG_LEVEL"], "info")
        self.assertEqual(env["QT_QPA_PLATFORM"], "wayland")

        env_debug = environment(self.runtime, state, 18812, DummyWayland(), debug=True)  # type: ignore[arg-type]
        self.assertEqual(env_debug["BN_LOG_LEVEL"], "debug")

        with patch.dict(os.environ, {"BNK_RUNTIME_DEBUG": "1"}):
            env_rt_debug = environment(self.runtime, state, 18812, DummyWayland())  # type: ignore[arg-type]
        self.assertEqual(env_rt_debug["BN_LOG_LEVEL"], "debug")

        with patch.dict(os.environ, {"BNK_LOG_LEVEL": "warning"}):
            env_warn = environment(self.runtime, state, 18812, DummyWayland(), debug=True)  # type: ignore[arg-type]
        self.assertEqual(env_warn["BN_LOG_LEVEL"], "warning")

    def test_rotate_log_and_start_debug_flag_and_cleanup(self):
        state = self.root / "state/bnk"
        state.mkdir(parents=True)
        log_file = state / "runtime.log"
        log_file.write_bytes(b"x" * 100)
        self.assertFalse(rotate_log(log_file, max_bytes=0))
        self.assertFalse(rotate_log(log_file, max_bytes=200))
        self.assertTrue(rotate_log(log_file, max_bytes=100))
        self.assertFalse(log_file.exists())
        self.assertEqual((state / "runtime.log.1").read_bytes(), b"x" * 100)
        # Symlinks and directories are never rotated.
        link_log = state / "symlink.log"
        link_log.symlink_to(state / "runtime.log.1")
        self.assertFalse(rotate_log(link_log, max_bytes=1))
        dir_log = state / "dir.log"
        dir_log.mkdir()
        self.assertFalse(rotate_log(dir_log, max_bytes=1))

        class FakeProc:
            def __init__(self):
                self.terminated = False
                self.killed = False

            def poll(self):
                return 1 if self.killed else None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                if timeout is not None and not self.killed:
                    import subprocess
                    raise subprocess.TimeoutExpired("fake", timeout)
                return 0

            def kill(self):
                self.killed = True

        for debug_arg, env_patch, expect_flag in (
            (False, {}, False),
            (True, {}, True),
            (False, {"BNK_RUNTIME_DEBUG": "1"}, True),
        ):
            with self.subTest(debug=debug_arg, env=env_patch):
                proc = FakeProc()
                with patch.dict(os.environ, env_patch), \
                     patch("bnk.runtime.process.probe", return_value=None), \
                     patch("bnk.runtime.process.supervisor_pid", return_value=None), \
                     patch("bnk.runtime.process.time.monotonic", side_effect=[0, 100]), \
                     patch("bnk.runtime.process.stop", side_effect=BnkError("still stopping")), \
                     patch("bnk.runtime.process.subprocess.Popen", return_value=proc) as popen:
                    with self.assertRaisesRegex(BnkError, "runtime did not become ready"):
                        start_runtime(self.runtime, state, debug=debug_arg)
                cmd = popen.call_args.args[0]
                self.assertEqual("--debug" in cmd, expect_flag)
                self.assertTrue(proc.terminated and proc.killed)

        with patch("bnk.runtime.process.probe", return_value={"api": 1, "compatible": True}), \
             patch("bnk.runtime.process.supervisor_pid", return_value=4242):
            with self.assertRaisesRegex(BnkError, "use bnk runtime stop before starting with --debug"):
                start_runtime(self.runtime, state, debug=True)

    def test_supervise_omits_debug_flag_by_default_and_passes_when_requested(self):
        (self.runtime / "binaryninja").mkdir(parents=True)
        (self.runtime / "plugins").mkdir(parents=True)
        (self.runtime / "python").mkdir(parents=True)
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": "313"}))
        state = self.root / "state/bnk"

        class ExitedProc:
            pid = 999999

            def poll(self):
                return 0

        orig_term = signal.getsignal(signal.SIGTERM)
        orig_int = signal.getsignal(signal.SIGINT)
        for debug_flag in (False, True):
            with self.subTest(debug=debug_flag), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 patch("bnk.runtime.process.subprocess.Popen", return_value=ExitedProc()) as popen, \
                 patch("bnk.runtime.process._terminate"):
                supervise(self.runtime, state, 18812, debug=debug_flag)
            cmd = popen.call_args.args[0]
            self.assertEqual(cmd, [
                str(self.runtime / "binaryninja/binaryninja"),
                *(["--debug"] if debug_flag else []),
                "-e",
            ])
        self.assertIs(signal.getsignal(signal.SIGTERM), orig_term)
        self.assertIs(signal.getsignal(signal.SIGINT), orig_int)

    def test_logs_tails_large_files_in_chunks_and_plugins_handles_bad_manifest(self):
        from bnk.runtime.cli import _tail_lines

        log_file = self.root / "state/bnk/runtime.log"
        log_file.parent.mkdir(parents=True)
        log_file.write_bytes(b"")
        self.assertEqual(_tail_lines(log_file, 5), "")
        self.assertEqual(_tail_lines(log_file, 0), "")

        # Embedded CR and non-ASCII UTF-8 split across chunk boundaries.
        tricky = (
            "first\n"
            "progress 1\rprogress 2\n"
            "utf8-" + ("é" * 40) + "\r\n"
            "no-trailing-lf"
        )
        log_file.write_text(tricky, encoding="utf-8")
        self.assertEqual(
            _tail_lines(log_file, 3, chunk_size=17),
            "progress 1\rprogress 2\n" + "utf8-" + ("é" * 40) + "\r\n" + "no-trailing-lf",
        )

        lines = [f"line-{i:04d} " + ("a" * 50) + "\n" for i in range(400)]
        log_file.write_text("".join(lines))
        self.assertEqual(_tail_lines(log_file, 5, chunk_size=128), "".join(lines[-5:]))
        self.assertEqual(_tail_lines(log_file, 1000, chunk_size=128), "".join(lines))

        result = self.runner.invoke(app, ["runtime", "logs", "-n", "3"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output, "".join(lines[-3:]))

        for bad in ("[]", json.dumps({"plugins": None}), json.dumps({"plugins": [{"name": "incomplete"}]})):
            (self.runtime / "runtime.json").write_text(bad)
            bad_res = self.runner.invoke(app, ["runtime", "plugins"])
            self.assertEqual(bad_res.exit_code, 1)
            self.assertIn("invalid runtime manifest", bad_res.output)

        (self.runtime / "runtime.json").unlink()
        missing = self.runner.invoke(app, ["runtime", "plugins"])
        self.assertEqual(missing.exit_code, 1)
        self.assertIn("no local runtime", missing.output)

    def test_autostart_oserror_manifest_errors_and_rollback_preserve_cause(self):
        # Autostart converts OSError and corrupt runtime.json into clean CLI errors, not tracebacks.
        conn_err = BnkError("refused", kind="connection", details={"connect_failed": True})
        with patch("bnk.cli.request", side_effect=conn_err), \
             patch("bnk.runtime.process.start", side_effect=PermissionError("denied")):
            res = self.runner.invoke(app, ["sessions"])
        self.assertEqual(res.exit_code, 1)
        self.assertIn("denied", res.output)
        self.assertNotIn("Traceback", res.output)

        (self.runtime / "runtime.json").write_text("[]")
        with patch("bnk.cli.request", side_effect=conn_err):
            res_bad = self.runner.invoke(app, ["status"])
        self.assertEqual(res_bad.exit_code, 1)
        self.assertIn("invalid runtime manifest", res_bad.output)
        self.assertNotIn("Traceback", res_bad.output)

        # Corrupt manifests are rejected cleanly across change_plugins, pack, link, and prepared install.
        with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
            change_plugins(name="demo", report=lambda text: None)
        with patch("bnk.runtime.install.shutil.which", return_value="/usr/bin/zstd"):
            with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                pack(self.root / "corrupt.tar.zst")
        with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
            link()

        bad_bundle = self.root / "bad-bundle.tar"
        with tarfile.open(bad_bundle, "w") as archive:
            item = tarfile.TarInfo("runtime/runtime.json")
            content = b"[]"
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
        with patch("bnk.runtime.install.check_platform"):
            with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                install(bad_bundle, report=lambda text: None)

        # Missing manifest in change_plugins reports no local runtime cleanly.
        (self.runtime / "runtime.json").unlink()
        with self.assertRaisesRegex(BnkError, "no local runtime"):
            change_plugins(name="demo", report=lambda text: None)

        # change_plugins rollback preserves the original error even if restart fails.
        (self.runtime / "runtime.json").write_text(json.dumps({
            "format": RUNTIME_FORMAT,
            "python": "313",
            "plugins": [{"name": "demo", "repo": "https://example/demo", "ref": "main",
                         "deps": [], "build": "python", "artifacts": ["plugins/demo"]}],
        }))
        with patch("bnk.runtime.install.supervisor_pid", return_value=None), \
             patch("bnk.runtime.install.prepare", side_effect=BnkError("original build error")), \
             patch("bnk.runtime.install.start", side_effect=BnkError("restart failed")):
            with self.assertRaisesRegex(BnkError, "original build error"):
                change_plugins(name="demo", report=lambda text: None)

        # Path-traversal / non-ASCII python version in runtime.json is rejected.
        from bnk.runtime.process import read_manifest, supervisor_pid
        for bad_py in ("", "313/../../escape", "31²", 313):
            (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "python": bad_py}))
            with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                read_manifest(self.runtime, require_python=True)

        # validate_plugins() rejects malformed receipts before calling health().
        from bnk.runtime.plugins import dependencies, ensure_sdk, validate_plugins
        for bad_plugins in (
            None,
            [{}],
            [{"name": 1, "build": "python", "artifacts": [1]}],
            [{"name": "../../escape", "build": "python", "artifacts": ["plugins/safe"]}],
            [{"name": "demo", "build": "make", "artifacts": ["plugins/demo"]}],
        ):
            (self.runtime / "runtime.json").write_text(json.dumps({
                "format": RUNTIME_FORMAT, "python": "313", "plugins": bad_plugins,
            }))
            with patch("bnk.runtime.plugins.health") as health_mock:
                with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                    validate_plugins(self.runtime, 18812)
            health_mock.assert_not_called()

        # dependencies() rejects missing, path-escaping, or symlink-escaping python_binary without wiping site-packages.
        site_marker = self.runtime / "python/site-packages/keep.txt"
        site_marker.parent.mkdir(parents=True, exist_ok=True)
        site_marker.write_text("keep")
        outside_py = self.root / "outside_python"
        outside_py.write_text("#!/bin/sh\n")
        esc_link = self.runtime / "python/esc_py"
        esc_link.symlink_to(outside_py)
        for bad_bin in (None, "", "/usr/bin/python3", "../outside/python3", "python/esc_py", "python/missing_py"):
            (self.runtime / "runtime.json").write_text(json.dumps({
                "format": RUNTIME_FORMAT, "python": "313", "python_binary": bad_bin,
            }))
            with patch("bnk.runtime.plugins.shutil.which", return_value="/usr/bin/uv"):
                with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                    dependencies(self.runtime, [{"name": "demo", "build": "python", "deps": ["pkg"]}])
        self.assertTrue(site_marker.is_file())
        esc_link.unlink()

        # change_plugins() rejects missing python, traversal name, empty repo/ref, and non-python deps before stopping daemon.
        for bad_meta in (
            {"format": RUNTIME_FORMAT, "plugins": [{"name": "demo", "repo": "r", "ref": "main",
             "deps": [], "build": "python", "artifacts": ["plugins/demo"]}]},
            {"format": RUNTIME_FORMAT, "python": "313", "plugins": [{"name": "../escape", "repo": "r", "ref": "main",
             "deps": [], "build": "python", "artifacts": ["plugins/demo"]}]},
            {"format": RUNTIME_FORMAT, "python": "313", "plugins": [{"name": "demo", "repo": "", "ref": "main",
             "deps": [], "build": "python", "artifacts": ["plugins/demo"]}]},
            {"format": RUNTIME_FORMAT, "python": "313", "plugins": [{"name": "demo", "repo": "r", "ref": "main",
             "deps": ["pkg"], "build": "cmake", "artifacts": ["plugins/demo.so"]}]},
        ):
            (self.runtime / "runtime.json").write_text(json.dumps(bad_meta))
            with patch("bnk.runtime.install.supervisor_pid", return_value=4242), \
                 patch("bnk.runtime.install.request") as req_mock, \
                 patch("bnk.runtime.install.stop") as stop_mock:
                with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                    change_plugins(name="demo", report=lambda text: None)
            req_mock.assert_not_called()
            stop_mock.assert_not_called()

        # start_runtime() validates manifest directly before probing or spawning supervisor.
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT}))
        with patch("bnk.runtime.process.probe") as probe_mock, \
             patch("bnk.runtime.process.subprocess.Popen") as popen_mock:
            with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                start_runtime(self.runtime, self.root / "state/bnk")
        probe_mock.assert_not_called()
        popen_mock.assert_not_called()

        # prepared bundles with non-string arch or malformed plugin receipts are rejected upfront.
        for idx, bad_bundle_meta in enumerate((
            {"format": RUNTIME_FORMAT, "python": "313", "arch": 123},
            {"format": RUNTIME_FORMAT, "python": "313", "plugins": [{"name": "bad"}]},
        )):
            bundle_path = self.root / f"bad-bundle-{idx}.tar"
            with tarfile.open(bundle_path, "w") as archive:
                item = tarfile.TarInfo("runtime/runtime.json")
                content = json.dumps(bad_bundle_meta).encode()
                item.size = len(content)
                archive.addfile(item, io.BytesIO(content))
            with patch("bnk.runtime.install.check_platform"), \
                 patch("bnk.runtime.install.validate") as val_mock:
                with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                    install(bundle_path, report=lambda text: None)
            val_mock.assert_not_called()

        # bnk runtime plugins validates all receipts before calling health() or printing partial output.
        valid_item = {"name": "ok", "repo": "https://example/ok", "ref": "main",
                      "commit": "abc", "build": "python", "artifacts": ["plugins/ok"]}
        (self.runtime / "runtime.json").write_text(json.dumps({
            "format": RUNTIME_FORMAT, "python": "313", "plugins": [valid_item, {"name": "broken"}],
        }))
        with patch("bnk.runtime.plugins.health") as health_mock:
            partial = self.runner.invoke(app, ["runtime", "plugins"])
        self.assertEqual(partial.exit_code, 1)
        self.assertNotIn("ok  ", partial.output)
        self.assertIn("invalid runtime manifest", partial.output)
        health_mock.assert_not_called()

        # pack() rejects missing python, non-list/non-dict plugins, and malformed plugin receipts.
        for bad_pack_meta in (
            {"format": RUNTIME_FORMAT, "plugins": []},
            {"format": RUNTIME_FORMAT, "python": "313", "plugins": None},
            {"format": RUNTIME_FORMAT, "python": "313", "plugins": ["bad"]},
            {"format": RUNTIME_FORMAT, "python": "313", "plugins": [{"name": "knife_server"}]},
        ):
            (self.runtime / "runtime.json").write_text(json.dumps(bad_pack_meta))
            with patch("bnk.runtime.install.shutil.which", return_value="/usr/bin/zstd"):
                with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
                    pack(self.root / "bad-plugins.tar.zst")

        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT}))
        bad_start = self.runner.invoke(app, ["runtime", "start"])
        self.assertEqual(bad_start.exit_code, 1)
        self.assertIn("invalid runtime manifest", bad_start.output)

        # sdk() rejects corrupt and missing runtime.json; ensure_sdk() rejects empty api_REVISION.txt.
        from bnk.runtime.install import sdk
        (self.runtime / "runtime.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "invalid runtime manifest"):
            sdk()
        (self.runtime / "runtime.json").unlink()
        with self.assertRaisesRegex(BnkError, "no local runtime"):
            sdk()
        (self.runtime / "binaryninja").mkdir(exist_ok=True)
        (self.runtime / "binaryninja/api_REVISION.txt").write_text("")
        with self.assertRaisesRegex(ValueError, "invalid Binary Ninja API revision"):
            ensure_sdk(self.runtime)

        # supervisor_pid() handles non-dict JSON and bool/non-int pids in process.json cleanly.
        state = self.root / "state/bnk"
        state.mkdir(parents=True, exist_ok=True)
        with (state / "supervisor.lock").open("w") as hold:
            import fcntl
            fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for bad_proc in ("[]", json.dumps({"pid": True, "identity": "x"}), json.dumps({"pid": "1", "identity": "x"})):
                (state / "process.json").write_text(bad_proc)
                self.assertIsNone(supervisor_pid(state))

        # validate() preserves validation failure if stop() raises, and propagates stop() error on success.
        validation = self.root / "validation-mask"
        validation.mkdir()
        with patch("bnk.runtime.install.start", side_effect=BnkError("original startup error", kind="runtime")), \
             patch("bnk.runtime.install.stop", side_effect=BnkError("stop timed out", kind="runtime")):
            with self.assertRaisesRegex(BnkError, "original startup error"):
                validate(self.runtime, validation, state, report=lambda text: None)
        with patch("bnk.runtime.install.start"), \
             patch("bnk.runtime.install.validate_plugins"), \
             patch("bnk.runtime.install.stop", side_effect=BnkError("stop timed out", kind="runtime")):
            with self.assertRaisesRegex(BnkError, "stop timed out"):
                validate(self.runtime, validation, state, report=lambda text: None)

    def test_runtime_start_cli_forwards_debug_option_and_rejects_already_running(self):
        with patch("bnk.runtime.process.supervisor_pid", return_value=None), \
             patch("bnk.runtime.process.start") as start_mock:
            result = self.runner.invoke(app, ["runtime", "start", "--debug"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(start_mock.call_args.kwargs["debug"])

        with patch("bnk.runtime.process.supervisor_pid", return_value=4242), \
             patch("bnk.runtime.process.probe", return_value={"api": 1, "compatible": True}):
            running = self.runner.invoke(app, ["runtime", "start", "--debug"])
        self.assertEqual(running.exit_code, 1)
        self.assertIn("use bnk runtime stop before starting with --debug", running.output)

    def test_validate_install_log_uninstall_log1_and_pack_fallback(self):
        state = self.root / "state/bnk"
        state.mkdir(parents=True)
        stale_log = state / "install.log"
        stale_log.write_text("stale failure\n")
        validation = self.root / "validation"
        validation.mkdir()

        with patch("bnk.runtime.install.start"), \
             patch("bnk.runtime.install.validate_plugins"), \
             patch("bnk.runtime.install.stop"):
            validate(self.runtime, validation, state, report=lambda text: None)
        self.assertFalse(stale_log.exists())

        stale_log.write_text("old failure\n")
        with patch("bnk.runtime.install.start", side_effect=BnkError("bad env", kind="runtime")), \
             patch("bnk.runtime.install.stop"):
            with self.assertRaises(BnkError) as ctx:
                validate(self.runtime, validation, state, report=lambda text: None)
        self.assertNotIn("install.log", str(ctx.exception))
        self.assertFalse(stale_log.exists())

        # change_plugins validates BNK_LOG_LEVEL before stopping a running daemon.
        (self.runtime / "runtime.json").write_text(json.dumps({
            "format": RUNTIME_FORMAT,
            "python": "313",
            "plugins": [{"name": "demo", "repo": "https://example/demo", "ref": "main",
                         "deps": [], "build": "python", "artifacts": ["plugins/demo"]}],
        }))
        with patch.dict(os.environ, {"BNK_LOG_LEVEL": "bogus"}), \
             patch("bnk.runtime.install.supervisor_pid", return_value=4242), \
             patch("bnk.runtime.install.request") as req_mock, \
             patch("bnk.runtime.install.stop") as stop_mock:
            with self.assertRaisesRegex(BnkError, "unsupported BNK_LOG_LEVEL"):
                change_plugins(name="demo", report=lambda text: None)
        req_mock.assert_not_called()
        stop_mock.assert_not_called()

        # pack() falls back when os.link raises ENOSYS and rejects dangling symlink destinations.
        (self.runtime / "binaryninja").mkdir()
        (self.runtime / "plugins/knife_server").mkdir(parents=True)
        (self.runtime / "python/site-packages").mkdir(parents=True)
        dangling = self.root / "dangling.tar.zst"
        dangling.symlink_to(self.root / "nonexistent")
        with patch("bnk.runtime.install.shutil.which", return_value="/usr/bin/zstd"):
            with self.assertRaisesRegex(ValueError, "destination already exists"):
                pack(dangling)
        dangling.unlink()

        bundle = self.root / "fallback.tar.zst"
        with patch("bnk.runtime.install.os.link", side_effect=OSError(errno.ENOSYS, "no link")):
            pack(bundle)
        self.assertTrue(bundle.is_file())

        # uninstall() cleans up rotated runtime.log.1 as well.
        rotated = state / "runtime.log.1"
        rotated.write_text("old logs\n")
        with patch("bnk.runtime.install.stop", return_value=False), \
             patch("bnk.runtime.install.unlink", return_value=[]):
            self.assertTrue(uninstall())
        self.assertFalse(rotated.exists())


if __name__ == "__main__":
    unittest.main()
