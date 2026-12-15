from __future__ import annotations

import os
import select
import shutil
import socket
import struct
import tempfile
import threading
import time
from pathlib import Path

_GLOBALS = (
    (1, "wl_compositor", 4),
    (2, "wl_shm", 1),
    (3, "wl_output", 2),
    (4, "xdg_wm_base", 2),
    (5, "wl_seat", 5),
)


def _pack_string(value: str) -> bytes:
    raw = value.encode("utf-8") + b"\x00"
    pad = (-len(raw)) % 4
    return struct.pack("<I", len(raw)) + raw + (b"\x00" * pad)


def _unpack_string(buf: bytes, offset: int) -> tuple[str, int]:
    (length,) = struct.unpack_from("<I", buf, offset)
    offset += 4
    value = buf[offset : offset + max(length - 1, 0)].decode("utf-8", errors="replace")
    offset += length + ((-length) % 4)
    return value, offset


def _event(obj_id: int, opcode: int, payload: bytes = b"") -> bytes:
    size = 8 + len(payload)
    return struct.pack("<II", obj_id, (size << 16) | opcode) + payload


class _WaylandClient:
    """Minimal Wayland server-side state sufficient for headless Qt6 SHM clients."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = bytearray()
        self.objects: dict[int, str] = {1: "wl_display"}
        self.surface_xdg: dict[int, int] = {}
        self.xdg_toplevel: dict[int, int] = {}
        self.xdg_popup: dict[int, int] = {}
        self.xdg_configured: set[int] = set()
        self.surface_buffer: dict[int, int] = {}
        self.surface_frame_cb: dict[int, int] = {}
        self.serial = 1

    def _send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def _next_serial(self) -> int:
        serial = self.serial
        self.serial += 1
        return serial

    def _delete_id(self, obj_id: int) -> None:
        self.objects.pop(obj_id, None)
        self._send(_event(1, 1, struct.pack("<I", obj_id)))

    def process_readable(self) -> bool:
        try:
            data, ancdata, _, _ = self.sock.recvmsg(65536, socket.CMSG_SPACE(64 * 4))
        except OSError:
            return False
        for level, kind, cmsg_data in ancdata:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                count = len(cmsg_data) // 4
                for fd in struct.unpack(f"<{count}i", cmsg_data[: count * 4]):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        if not data:
            return False
        self.buf.extend(data)
        try:
            while len(self.buf) >= 8:
                obj_id, size_op = struct.unpack_from("<II", self.buf, 0)
                size = size_op >> 16
                opcode = size_op & 0xFFFF
                if size < 8:
                    return False
                if len(self.buf) < size:
                    break
                payload = bytes(self.buf[8:size])
                del self.buf[:size]
                self._dispatch(obj_id, opcode, payload)
        except (OSError, struct.error):
            return False
        return True

    def _dispatch(self, obj_id: int, opcode: int, payload: bytes) -> None:
        iface = self.objects.get(obj_id)
        if iface == "wl_display":
            if opcode == 0:  # sync(new_id callback)
                (cb,) = struct.unpack_from("<I", payload, 0)
                self._send(_event(cb, 0, struct.pack("<I", self._next_serial())))
                self._send(_event(1, 1, struct.pack("<I", cb)))
            elif opcode == 1:  # get_registry(new_id registry)
                (reg,) = struct.unpack_from("<I", payload, 0)
                self.objects[reg] = "wl_registry"
                for name, iface_name, version in _GLOBALS:
                    self._send(
                        _event(
                            reg,
                            0,
                            struct.pack("<I", name) + _pack_string(iface_name) + struct.pack("<I", version),
                        )
                    )
        elif iface == "wl_registry":
            if opcode == 0:  # bind(uint name, string iface, uint ver, new_id id)
                req_iface, offset = _unpack_string(payload, 4)
                version, new_id = struct.unpack_from("<II", payload, offset)
                self.objects[new_id] = req_iface
                if req_iface == "wl_shm":
                    self._send(_event(new_id, 0, struct.pack("<I", 0)))  # ARGB8888
                    self._send(_event(new_id, 0, struct.pack("<I", 1)))  # XRGB8888
                elif req_iface == "wl_output":
                    self._send(
                        _event(
                            new_id,
                            0,
                            struct.pack("<iiiii", 0, 0, 270, 203, 0)
                            + _pack_string("bnk")
                            + _pack_string("headless")
                            + struct.pack("<i", 0),
                        )
                    )
                    self._send(_event(new_id, 1, struct.pack("<Iiii", 3, 1024, 768, 60000)))
                    if version >= 2:
                        self._send(_event(new_id, 3, struct.pack("<i", 1)))
                        self._send(_event(new_id, 2))
                elif req_iface == "wl_seat":
                    self._send(_event(new_id, 0, struct.pack("<I", 0)))
                    if version >= 2:
                        self._send(_event(new_id, 1, _pack_string("seat0")))
        elif iface == "wl_compositor":
            if opcode == 0:  # create_surface(new_id)
                (new_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[new_id] = "wl_surface"
            elif opcode == 1:  # create_region(new_id)
                (new_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[new_id] = "wl_region"
        elif iface == "wl_region":
            if opcode == 0:
                self._delete_id(obj_id)
        elif iface == "wl_shm":
            if opcode == 0:  # create_pool(new_id, size)
                (new_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[new_id] = "wl_shm_pool"
        elif iface == "wl_shm_pool":
            if opcode == 0:  # create_buffer(new_id, ...)
                (new_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[new_id] = "wl_buffer"
            elif opcode == 1:
                self._delete_id(obj_id)
        elif iface == "wl_buffer":
            if opcode == 0:
                self._delete_id(obj_id)
        elif iface == "wl_surface":
            if opcode == 0:  # destroy
                self.surface_xdg.pop(obj_id, None)
                self.surface_buffer.pop(obj_id, None)
                self.surface_frame_cb.pop(obj_id, None)
                self._delete_id(obj_id)
            elif opcode == 1:  # attach(buffer, x, y)
                (buf_id,) = struct.unpack_from("<I", payload, 0)
                self.surface_buffer[obj_id] = buf_id
            elif opcode == 3:  # frame(new_id cb)
                (cb,) = struct.unpack_from("<I", payload, 0)
                self.surface_frame_cb[obj_id] = cb
            elif opcode == 6:  # commit
                xdg_id = self.surface_xdg.get(obj_id)
                if xdg_id is not None and xdg_id not in self.xdg_configured:
                    toplevel = self.xdg_toplevel.get(xdg_id)
                    popup = self.xdg_popup.get(xdg_id)
                    if toplevel is not None:
                        self.xdg_configured.add(xdg_id)
                        self._send(_event(toplevel, 0, struct.pack("<iiI", 1024, 768, 0)))
                        self._send(_event(xdg_id, 0, struct.pack("<I", self._next_serial())))
                    elif popup is not None:
                        self.xdg_configured.add(xdg_id)
                        self._send(_event(popup, 0, struct.pack("<iiii", 0, 0, 1024, 768)))
                        self._send(_event(xdg_id, 0, struct.pack("<I", self._next_serial())))
                buf_id = self.surface_buffer.pop(obj_id, 0)
                if buf_id and buf_id in self.objects:
                    self._send(_event(buf_id, 0))  # wl_buffer.release
                cb = self.surface_frame_cb.pop(obj_id, 0)
                if cb:
                    ms = int(time.monotonic() * 1000) & 0xFFFFFFFF
                    self._send(_event(cb, 0, struct.pack("<I", ms)))
                    self._send(_event(1, 1, struct.pack("<I", cb)))
        elif iface == "xdg_wm_base":
            if opcode == 0:
                self._delete_id(obj_id)
            elif opcode == 1:  # create_positioner(new_id)
                (new_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[new_id] = "xdg_positioner"
            elif opcode == 2:  # get_xdg_surface(new_id, surface)
                new_id, surface = struct.unpack_from("<II", payload, 0)
                self.objects[new_id] = "xdg_surface"
                self.surface_xdg[surface] = new_id
        elif iface == "xdg_positioner":
            if opcode == 0:
                self._delete_id(obj_id)
        elif iface == "xdg_surface":
            if opcode == 0:
                self.xdg_configured.discard(obj_id)
                self.xdg_toplevel.pop(obj_id, None)
                self.xdg_popup.pop(obj_id, None)
                self._delete_id(obj_id)
            elif opcode == 1:  # get_toplevel(new_id)
                (new_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[new_id] = "xdg_toplevel"
                self.xdg_toplevel[obj_id] = new_id
            elif opcode == 2:  # get_popup(new_id, ...)
                (new_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[new_id] = "xdg_popup"
                self.xdg_popup[obj_id] = new_id
        elif iface in ("xdg_toplevel", "xdg_popup"):
            if opcode == 0:
                self._delete_id(obj_id)
        elif iface == "wl_seat":
            if opcode == 3:  # release
                self._delete_id(obj_id)


class HeadlessWaylandServer:
    """In-process headless Wayland display server on a private Unix socket."""

    display_name = "wayland-0"

    def __init__(self) -> None:
        base = tempfile.gettempdir()
        if len(base.encode("utf-8")) > 72:
            base = "/tmp"
        self.runtime_dir = Path(tempfile.mkdtemp(prefix="bnk-wl-", dir=base))
        os.chmod(self.runtime_dir, 0o700)
        self.socket_path = self.runtime_dir / self.display_name
        self._server: socket.socket | None = None
        self._wake_r: int = -1
        self._wake_w: int = -1
        self._thread: threading.Thread | None = None
        self._stopping = False

    def start(self) -> None:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            server.listen(8)
            wake_r, wake_w = os.pipe()
        except BaseException:
            server.close()
            shutil.rmtree(self.runtime_dir, ignore_errors=True)
            raise
        self._server = server
        self._wake_r, self._wake_w = wake_r, wake_w
        self._thread = threading.Thread(target=self._serve, name="bnk-wayland", daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        assert self._server is not None
        clients: dict[socket.socket, _WaylandClient] = {}
        try:
            while not self._stopping:
                readable, _, _ = select.select([self._server, self._wake_r, *clients], [], [], 1.0)
                for item in readable:
                    if item == self._wake_r:
                        try:
                            os.read(self._wake_r, 64)
                        except OSError:
                            pass
                        continue
                    if item is self._server:
                        try:
                            conn, _ = self._server.accept()
                        except OSError:
                            continue
                        clients[conn] = _WaylandClient(conn)
                    else:
                        if not clients[item].process_readable():
                            clients.pop(item, None)
                            item.close()
        finally:
            for conn in list(clients):
                conn.close()

    def stop(self) -> None:
        self._stopping = True
        if self._wake_w != -1:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._server is not None:
            self._server.close()
            self._server = None
        for fd in (self._wake_r, self._wake_w):
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._wake_r = self._wake_w = -1
        shutil.rmtree(self.runtime_dir, ignore_errors=True)

    def __enter__(self) -> HeadlessWaylandServer:
        self.start()
        return self

    def __exit__(self, *args) -> None:
        self.stop()
