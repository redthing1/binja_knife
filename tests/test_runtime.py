from __future__ import annotations

import io
import json
import os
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
from bnk.runtime.install import RUNTIME_FORMAT, activate, change_plugins, install, link, uninstall, unlink, unpack
from bnk.runtime.plugins import PluginSpec, plugin_spec
from bnk.runtime.native import library_path, load_manifest
from bnk.runtime.process import stop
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
        self.addCleanup(self.env.stop)
        self.runtime = self.root / "data/bnk/runtime"
        self.runtime.mkdir(parents=True)
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT}))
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
            content = json.dumps({"format": RUNTIME_FORMAT}).encode()
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
        return source

    def test_update_preparation_failure_keeps_original_files_and_restarts(self):
        from bnk.runtime.install import change_plugins
        record = {"name": "example", "repo": "example", "ref": "main", "deps": [],
                  "build": "python", "commit": "before", "artifacts": ["plugins/example"]}
        metadata = {"format": RUNTIME_FORMAT, "plugins": [record]}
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
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "plugins": [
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
        (self.runtime / "runtime.json").write_text(json.dumps({"format": RUNTIME_FORMAT, "plugins": [knife, extra]}))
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


if __name__ == "__main__":
    unittest.main()
