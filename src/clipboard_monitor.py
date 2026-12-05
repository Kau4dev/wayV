"""Hardened, reactive Wayland-safe clipboard monitor (Private Unix Socket + GDK4 + wl-paste)."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")

from gi.repository import Gdk, Gio, GLib  # noqa: E402

from protocol import (  # noqa: E402
    HEADER_SIZE,
    MAX_IMAGE_BYTES,
    MAX_TEXT_BYTES,
    MSG_IMAGE_CHANGED,
    MSG_PASTE_TARGET,
    MSG_POSITION_WINDOW,
    MSG_SET_IMAGE,
    MSG_SET_TEXT,
    MSG_SYNC_CURRENT,
    MSG_TEXT_CHANGED,
    POSITION_STRUCT,
    decode_header,
    encode_frame,
    get_bridge_socket_dir,
    get_bridge_socket_path,
    is_sensitive_mime_types,
    max_payload_for_type,
)
from state import (  # noqa: E402
    MAX_IMAGE_DIM,
    MAX_IMAGE_PIXELS,
    ClipboardItem,
    ClipboardState,
    ContentType,
    compute_content_hash,
    is_safe_png,
)

LOGGER = logging.getLogger("wayv.monitor")

ECHO_SUPPRESS_SECONDS = 1.5


class ClipboardMonitor:
    """Monitors clipboard changes in RAM without polling, X11, or D-Bus broadcasts."""

    def __init__(self, state: ClipboardState) -> None:
        self._state = state
        display = Gdk.Display.get_default()
        self._gdk_clipboard: Optional[Gdk.Clipboard] = (
            display.get_clipboard() if display is not None else None
        )
        self._gdk_changed_id: int = 0

        self._socket_dir: Path = get_bridge_socket_dir()
        self._socket_path: Path = get_bridge_socket_path()
        self._dir_monitor: Optional[Gio.FileMonitor] = None
        self._dir_monitor_id: int = 0
        self._bridge_conn: Optional[Gio.SocketConnection] = None
        self._bridge_cancellable: Optional[Gio.Cancellable] = None
        self._bridge_write_queue: deque[bytes] = deque()
        self._bridge_writing: bool = False
        self._bridge_ever_connected: bool = False

        self._wl_paste_bin: Optional[str] = shutil.which("wl-paste")
        self._echo_bin: str = shutil.which("echo") or "/bin/echo"
        self._wl_proc: Optional[Gio.Subprocess] = None
        self._wl_cancellable: Optional[Gio.Cancellable] = None
        self._wl_fetch_cancellable: Optional[Gio.Cancellable] = None
        self._wl_started_at: float = 0.0
        self._wl_supported: bool = self._wl_paste_bin is not None

        self._ignore_hash: Optional[str] = None
        self._ignore_until: float = 0.0
        self._last_seen_hash: Optional[str] = None
        self._suppressed_hash: Optional[str] = None
        self._paused: bool = False
        self._screen_locked: bool = False
        self._started: bool = False

    @property
    def has_bridge(self) -> bool:
        """Return True when the GNOME Shell companion Unix socket is connected."""
        return self._bridge_conn is not None

    @property
    def is_paused(self) -> bool:
        """Return True when user privacy pause is active."""
        return self._paused

    @property
    def is_screen_locked(self) -> bool:
        """Return True when the GNOME session screen is locked."""
        return self._screen_locked

    def set_paused(self, paused: bool) -> None:
        """Pause or resume clipboard ingestion (privacy / incognito mode)."""
        self._paused = bool(paused)
        if not self._paused and not self._screen_locked and self._started:
            self.capture_now()

    def set_screen_locked(self, locked: bool) -> None:
        """Suspend clipboard capture and subprocess fallback while the session is locked."""
        self._screen_locked = bool(locked)
        if self._screen_locked:
            self._stop_wl_paste_fallback()
        elif self._started and not self._paused:
            if self._bridge_conn is None and self._socket_path.exists():
                self._connect_bridge_async()

    def start(self) -> None:
        """Activate reactive GDK4, private Unix socket bridge, and optional fallback."""
        if self._started:
            return
        self._started = True

        if self._gdk_clipboard is not None:
            self._gdk_changed_id = self._gdk_clipboard.connect(
                "changed", self._on_gdk_changed
            )

        self._start_socket_dir_watch()
        if self._socket_path.exists():
            self._connect_bridge_async()
        elif self._wl_supported and not self._is_gnome_session():
            self._start_wl_paste_fallback()

    def stop(self) -> None:
        """Disconnect signals, close private bridge socket, and stop fallback subprocesses."""
        if not self._started:
            return
        self._started = False

        if self._gdk_clipboard is not None and self._gdk_changed_id:
            self._gdk_clipboard.disconnect(self._gdk_changed_id)
            self._gdk_changed_id = 0

        self._stop_socket_dir_watch()
        self._close_bridge()
        self._stop_wl_paste_fallback()

    def capture_now(self) -> None:
        """Pull current clipboard state on demand (e.g. when the popup opens)."""
        if self._paused or self._screen_locked:
            return
        if self._bridge_conn is not None:
            self._send_bridge_frame(MSG_SYNC_CURRENT, b"")
        self._read_gdk_clipboard()

    def copy_to_system(
        self, item: ClipboardItem, trigger_paste: bool = False
    ) -> None:
        """Write an item back into the system clipboard and optionally paste into target."""
        digest = item.content_hash()
        self._ignore_hash = digest
        self._ignore_until = time.monotonic() + ECHO_SUPPRESS_SECONDS
        self._last_seen_hash = digest
        self._suppressed_hash = None

        if self._bridge_conn is not None:
            if item.content_type == "text" and item.text is not None:
                self._send_bridge_frame(MSG_SET_TEXT, item.text.encode("utf-8"))
            elif item.content_type == "image" and item.image_bytes is not None:
                self._send_bridge_frame(MSG_SET_IMAGE, item.image_bytes)
            if trigger_paste:
                self._send_bridge_frame(MSG_PASTE_TARGET, b"")
        else:
            self._set_gdk_clipboard(item)

    def position_window_near_cursor(self, width: int, height: int) -> None:
        """Ask the GNOME Shell bridge to move the popup near the pointer."""
        if self._bridge_conn is None:
            return
        clamped_w = min(max(int(width), 100), 1200)
        clamped_h = min(max(int(height), 100), 1200)
        self._send_bridge_frame(
            MSG_POSITION_WINDOW,
            POSITION_STRUCT.pack(clamped_w, clamped_h),
        )

    # ------------------------------------------------------------------
    # Echo guard & state ingestion
    # ------------------------------------------------------------------

    def suppress_current(self, fallback_item: Optional[ClipboardItem] = None) -> None:
        """Prevent the current system clipboard item from re-appearing after Clear."""
        if self._last_seen_hash is not None:
            self._suppressed_hash = self._last_seen_hash
        elif fallback_item is not None:
            self._suppressed_hash = fallback_item.content_hash()

    def _should_ignore(self, content_hash: str) -> bool:
        if self._ignore_hash is not None:
            if time.monotonic() > self._ignore_until:
                self._ignore_hash = None
            elif self._ignore_hash == content_hash:
                return True
        if self._suppressed_hash is not None:
            if content_hash == self._suppressed_hash:
                return True
            self._suppressed_hash = None
        return False

    def _ingest_text(self, text: Optional[str]) -> None:
        if self._paused or self._screen_locked:
            return
        if not text or not text.strip():
            return
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            return
        digest = compute_content_hash("text", text=text)
        if self._should_ignore(digest):
            return
        self._last_seen_hash = digest
        self._state.add_item("text", text=text)

    def _ingest_image(self, png_bytes: Optional[bytes]) -> None:
        if self._paused or self._screen_locked:
            return
        if not is_safe_png(png_bytes, max_bytes=MAX_IMAGE_BYTES):
            return
        digest = compute_content_hash("image", image_bytes=png_bytes)
        if self._should_ignore(digest):
            return
        self._last_seen_hash = digest
        self._state.add_item("image", image_bytes=png_bytes)

    # ------------------------------------------------------------------
    # GDK4 Clipboard (event-driven + on-focus read)
    # ------------------------------------------------------------------

    def _on_gdk_changed(self, _clipboard: Gdk.Clipboard) -> None:
        self._read_gdk_clipboard()

    def _read_gdk_clipboard(self) -> None:
        if self._gdk_clipboard is None or self._paused or self._screen_locked:
            return
        if self._gdk_clipboard.is_local():
            return

        formats = self._gdk_clipboard.get_formats()
        if is_sensitive_mime_types(formats.get_mime_types()):
            return

        if formats.contain_mime_type("image/png"):
            self._gdk_clipboard.read_async(
                ["image/png"],
                GLib.PRIORITY_DEFAULT,
                None,
                self._on_gdk_png_stream_ready,
            )
            return

        if formats.contain_gtype(Gdk.Texture):
            self._gdk_clipboard.read_texture_async(None, self._on_gdk_texture_ready)
            return

        if (
            formats.contain_mime_type("text/plain;charset=utf-8")
            or formats.contain_mime_type("text/plain")
            or formats.contain_gtype(str)
        ):
            self._gdk_clipboard.read_text_async(None, self._on_gdk_text_ready)

    def _on_gdk_png_stream_ready(
        self, clipboard: Gdk.Clipboard, result: Gio.AsyncResult
    ) -> None:
        try:
            stream, _mime = clipboard.read_finish(result)
        except GLib.Error:
            return
        if stream is None:
            return
        self._read_stream_bounded_async(
            stream,
            MAX_IMAGE_BYTES,
            None,
            self._ingest_image,
        )

    def _on_gdk_text_ready(
        self, clipboard: Gdk.Clipboard, result: Gio.AsyncResult
    ) -> None:
        try:
            text = clipboard.read_text_finish(result)
        except GLib.Error:
            return
        self._ingest_text(text)

    def _on_gdk_texture_ready(
        self, clipboard: Gdk.Clipboard, result: Gio.AsyncResult
    ) -> None:
        try:
            texture = clipboard.read_texture_finish(result)
        except GLib.Error:
            return
        if texture is None:
            return
        width = texture.get_width()
        height = texture.get_height()
        if (
            width <= 0
            or height <= 0
            or width > MAX_IMAGE_DIM
            or height > MAX_IMAGE_DIM
            or (width * height) > MAX_IMAGE_PIXELS
        ):
            return
        png_gbytes = texture.save_to_png_bytes()
        png_bytes = png_gbytes.get_data() if png_gbytes is not None else None
        self._ingest_image(png_bytes)

    def _set_gdk_clipboard(self, item: ClipboardItem) -> None:
        if self._gdk_clipboard is None:
            return
        try:
            if item.content_type == "text" and item.text is not None:
                self._gdk_clipboard.set(item.text)
            elif item.content_type == "image" and item.image_bytes is not None:
                if not is_safe_png(item.image_bytes, max_bytes=MAX_IMAGE_BYTES):
                    return
                gbytes = GLib.Bytes.new(item.image_bytes)
                texture = Gdk.Texture.new_from_bytes(gbytes)
                png_provider = Gdk.ContentProvider.new_for_bytes("image/png", gbytes)
                tex_provider = Gdk.ContentProvider.new_for_value(texture)
                union = Gdk.ContentProvider.new_union([png_provider, tex_provider])
                self._gdk_clipboard.set_content(union)
        except GLib.Error as exc:
            LOGGER.debug("GDK clipboard write skipped: %s", exc.message)

    # ------------------------------------------------------------------
    # GNOME Shell Companion Private Unix Socket Bridge
    # ------------------------------------------------------------------

    @staticmethod
    def _is_gnome_session() -> bool:
        desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        return "gnome" in desktop

    def _start_socket_dir_watch(self) -> None:
        try:
            self._socket_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            dir_gfile = Gio.File.new_for_path(str(self._socket_dir))
            monitor = dir_gfile.monitor_directory(Gio.FileMonitorFlags.NONE, None)
            self._dir_monitor_id = monitor.connect("changed", self._on_socket_dir_changed)
            self._dir_monitor = monitor
        except (OSError, GLib.Error) as exc:
            LOGGER.debug("Socket dir watch unavailable: %s", exc)

    def _stop_socket_dir_watch(self) -> None:
        if self._dir_monitor is not None:
            if self._dir_monitor_id:
                self._dir_monitor.disconnect(self._dir_monitor_id)
                self._dir_monitor_id = 0
            self._dir_monitor.cancel()
            self._dir_monitor = None

    def _on_socket_dir_changed(
        self,
        _monitor: Gio.FileMonitor,
        changed_file: Gio.File,
        _other_file: Optional[Gio.File],
        event_type: Gio.FileMonitorEvent,
    ) -> None:
        if not self._started:
            return
        if changed_file.get_basename() != self._socket_path.name:
            return
        if event_type in (
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
        ):
            if self._bridge_conn is None:
                self._connect_bridge_async()
        elif event_type == Gio.FileMonitorEvent.DELETED:
            self._close_bridge()

    def _is_safe_socket_path(self) -> bool:
        uid = os.getuid()
        try:
            dir_stat = os.lstat(self._socket_dir)
            if not stat.S_ISDIR(dir_stat.st_mode) or dir_stat.st_uid != uid:
                return False
            if (dir_stat.st_mode & 0o077) != 0:
                return False

            sock_stat = os.lstat(self._socket_path)
            if not stat.S_ISSOCK(sock_stat.st_mode) or sock_stat.st_uid != uid:
                return False
            if (sock_stat.st_mode & 0o077) != 0:
                return False
        except OSError:
            return False
        return True

    @staticmethod
    def _verify_bridge_peer(conn: Gio.SocketConnection) -> bool:
        try:
            creds = conn.get_socket().get_credentials()
            if creds.get_unix_user() != os.getuid():
                return False
            pid = creds.get_unix_pid()
            if pid <= 0:
                return False
            exe_name = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
            return exe_name == "gnome-shell"
        except (GLib.Error, OSError):
            return False

    def _connect_bridge_async(self) -> None:
        if not self._started or self._bridge_conn is not None:
            return
        if not self._is_safe_socket_path():
            return
        cancellable = Gio.Cancellable()
        client = Gio.SocketClient()
        addr = Gio.UnixSocketAddress.new(str(self._socket_path))
        client.connect_async(addr, cancellable, self._on_bridge_connected, cancellable)

    def _on_bridge_connected(
        self,
        client: Gio.SocketClient,
        result: Gio.AsyncResult,
        cancellable: Gio.Cancellable,
    ) -> None:
        try:
            conn = client.connect_finish(result)
        except GLib.Error:
            return

        if not self._started or cancellable.is_cancelled():
            self._safe_close_conn(conn)
            return

        if not self._verify_bridge_peer(conn):
            LOGGER.warning("Rejected untrusted bridge peer on %s", self._socket_path)
            self._safe_close_conn(conn)
            return

        self._close_bridge()
        self._bridge_conn = conn
        self._bridge_cancellable = cancellable
        self._bridge_write_queue.clear()
        self._bridge_writing = False
        self._bridge_ever_connected = True
        self._stop_wl_paste_fallback()

        self._read_next_bridge_frame(conn, cancellable)
        if not self._paused and not self._screen_locked:
            self._send_bridge_frame(MSG_SYNC_CURRENT, b"")

    def _close_bridge(self) -> None:
        if self._bridge_cancellable is not None:
            self._bridge_cancellable.cancel()
            self._bridge_cancellable = None
        if self._bridge_conn is not None:
            self._safe_close_conn(self._bridge_conn)
            self._bridge_conn = None
        self._bridge_write_queue.clear()
        self._bridge_writing = False

    @staticmethod
    def _safe_close_conn(conn: Gio.SocketConnection) -> None:
        try:
            conn.close(None)
        except GLib.Error:
            pass

    def _read_next_bridge_frame(
        self, conn: Gio.SocketConnection, cancellable: Gio.Cancellable
    ) -> None:
        if conn is not self._bridge_conn or cancellable.is_cancelled():
            return
        stream = conn.get_input_stream()
        self._read_exact_async(
            stream,
            HEADER_SIZE,
            cancellable,
            lambda hdr: self._on_bridge_header(conn, cancellable, hdr),
        )

    def _on_bridge_header(
        self,
        conn: Gio.SocketConnection,
        cancellable: Gio.Cancellable,
        header_bytes: Optional[bytes],
    ) -> None:
        if conn is not self._bridge_conn:
            return
        if header_bytes is None:
            self._close_bridge()
            return

        try:
            msg_type, payload_len = decode_header(header_bytes)
            max_payload_for_type(msg_type)
        except ValueError:
            self._close_bridge()
            return

        if payload_len == 0:
            self._handle_bridge_message(msg_type, b"")
            self._read_next_bridge_frame(conn, cancellable)
            return

        stream = conn.get_input_stream()
        self._read_exact_async(
            stream,
            payload_len,
            cancellable,
            lambda body: self._on_bridge_body(conn, cancellable, msg_type, body),
        )

    def _on_bridge_body(
        self,
        conn: Gio.SocketConnection,
        cancellable: Gio.Cancellable,
        msg_type: int,
        body: Optional[bytes],
    ) -> None:
        if conn is not self._bridge_conn:
            return
        if body is None:
            self._close_bridge()
            return

        self._handle_bridge_message(msg_type, body)
        self._read_next_bridge_frame(conn, cancellable)

    def _handle_bridge_message(self, msg_type: int, payload: bytes) -> None:
        if msg_type == MSG_TEXT_CHANGED:
            try:
                text = payload.decode("utf-8")
            except UnicodeDecodeError:
                return
            self._ingest_text(text)
        elif msg_type == MSG_IMAGE_CHANGED:
            self._ingest_image(payload)

    def _send_bridge_frame(self, msg_type: int, payload: bytes) -> None:
        if self._bridge_conn is None or self._bridge_cancellable is None:
            return
        try:
            frame = encode_frame(msg_type, payload)
        except ValueError:
            return
        self._bridge_write_queue.append(frame)
        self._flush_bridge_writes()

    def _flush_bridge_writes(self) -> None:
        if (
            self._bridge_writing
            or self._bridge_conn is None
            or self._bridge_cancellable is None
            or not self._bridge_write_queue
        ):
            return
        self._bridge_writing = True
        conn = self._bridge_conn
        cancellable = self._bridge_cancellable
        frame = self._bridge_write_queue.popleft()
        output = conn.get_output_stream()
        output.write_all_async(
            frame,
            GLib.PRIORITY_DEFAULT,
            cancellable,
            self._on_bridge_write_done,
            conn,
        )

    def _on_bridge_write_done(
        self,
        output: Gio.OutputStream,
        result: Gio.AsyncResult,
        conn: Gio.SocketConnection,
    ) -> None:
        self._bridge_writing = False
        try:
            ok, _written = output.write_all_finish(result)
            if not ok:
                if conn is self._bridge_conn:
                    self._close_bridge()
                return
        except GLib.Error:
            if conn is self._bridge_conn:
                self._close_bridge()
            return

        if conn is self._bridge_conn and self._bridge_write_queue:
            self._flush_bridge_writes()

    # ------------------------------------------------------------------
    # Async exact & bounded stream helpers
    # ------------------------------------------------------------------

    def _read_exact_async(
        self,
        stream: Gio.InputStream,
        total_bytes: int,
        cancellable: Optional[Gio.Cancellable],
        callback: Callable[[Optional[bytes]], None],
    ) -> None:
        chunks: list[bytes] = []
        received = 0

        def step() -> None:
            if cancellable is not None and cancellable.is_cancelled():
                callback(None)
                return
            stream.read_bytes_async(
                total_bytes - received,
                GLib.PRIORITY_DEFAULT,
                cancellable,
                on_chunk,
            )

        def on_chunk(_src: Gio.InputStream, result: Gio.AsyncResult) -> None:
            nonlocal received
            try:
                gbytes = stream.read_bytes_finish(result)
            except GLib.Error:
                callback(None)
                return
            data = gbytes.get_data() if gbytes is not None else None
            if not data:
                callback(None)
                return
            chunks.append(data)
            received += len(data)
            if received < total_bytes:
                step()
                return
            callback(chunks[0] if len(chunks) == 1 else b"".join(chunks))

        step()

    def _read_stream_bounded_async(
        self,
        stream: Gio.InputStream,
        max_bytes: int,
        cancellable: Optional[Gio.Cancellable],
        callback: Callable[[Optional[bytes]], None],
        on_exceed: Optional[Callable[[], None]] = None,
    ) -> None:
        chunks: list[bytes] = []
        received = 0
        chunk_size = 65536

        def step() -> None:
            if cancellable is not None and cancellable.is_cancelled():
                callback(None)
                return
            to_read = min(chunk_size, (max_bytes - received) + 1)
            stream.read_bytes_async(to_read, GLib.PRIORITY_DEFAULT, cancellable, on_chunk)

        def on_chunk(_src: Gio.InputStream, result: Gio.AsyncResult) -> None:
            nonlocal received
            try:
                gbytes = stream.read_bytes_finish(result)
            except GLib.Error:
                callback(None)
                return
            data = gbytes.get_data() if gbytes is not None else None
            if not data:
                callback(b"".join(chunks) if chunks else None)
                return
            received += len(data)
            if received > max_bytes:
                if on_exceed is not None:
                    on_exceed()
                callback(None)
                return
            chunks.append(data)
            step()

        step()

    # ------------------------------------------------------------------
    # Resilient Fallback: non-blocking wl-paste --watch (wlroots)
    # ------------------------------------------------------------------

    def _start_wl_paste_fallback(self) -> None:
        if (
            not self._wl_supported
            or self._wl_paste_bin is None
            or self._wl_proc is not None
            or self._screen_locked
            or self._bridge_ever_connected
        ):
            return
        try:
            cancellable = Gio.Cancellable()
            proc = Gio.Subprocess.new(
                [self._wl_paste_bin, "--watch", self._echo_bin, "WAYV_CHANGED"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
            )
        except GLib.Error as exc:
            LOGGER.debug("Could not start wl-paste --watch: %s", exc.message)
            self._wl_supported = False
            return

        self._wl_cancellable = cancellable
        self._wl_proc = proc
        self._wl_started_at = time.monotonic()

        stdout = proc.get_stdout_pipe()
        if stdout is not None:
            stream = Gio.DataInputStream.new(stdout)
            self._read_wl_watch_line(stream, cancellable)

        proc.wait_check_async(cancellable, self._on_wl_watch_exit)

    def _stop_wl_paste_fallback(self) -> None:
        if self._wl_fetch_cancellable is not None:
            self._wl_fetch_cancellable.cancel()
            self._wl_fetch_cancellable = None
        if self._wl_cancellable is not None:
            self._wl_cancellable.cancel()
            self._wl_cancellable = None
        if self._wl_proc is not None:
            self._wl_proc.force_exit()
            self._wl_proc = None

    def _read_wl_watch_line(
        self, stream: Gio.DataInputStream, cancellable: Gio.Cancellable
    ) -> None:
        stream.read_line_async(
            GLib.PRIORITY_DEFAULT,
            cancellable,
            self._on_wl_watch_line,
            stream,
        )

    def _on_wl_watch_line(
        self,
        stream: Gio.DataInputStream,
        result: Gio.AsyncResult,
        _user_data: Gio.DataInputStream,
    ) -> None:
        try:
            line, _length = stream.read_line_finish_utf8(result)
        except GLib.Error:
            return
        if line is None or not self._started or self._wl_cancellable is None:
            return

        if line.strip() and not self._paused and not self._screen_locked:
            self._fetch_wl_paste_types()

        if self._wl_cancellable is not None and not self._wl_cancellable.is_cancelled():
            self._read_wl_watch_line(stream, self._wl_cancellable)

    def _on_wl_watch_exit(
        self, proc: Gio.Subprocess, result: Gio.AsyncResult
    ) -> None:
        try:
            proc.wait_check_finish(result)
            ok = True
        except GLib.Error:
            ok = False

        if self._wl_proc is proc:
            self._wl_proc = None

        elapsed = time.monotonic() - self._wl_started_at
        if not ok and elapsed < 2.0:
            self._wl_supported = False
            LOGGER.debug("wl-paste --watch unsupported by compositor; disabled.")

    def _fetch_wl_paste_types(self) -> None:
        if self._wl_paste_bin is None:
            return
        if self._wl_fetch_cancellable is not None:
            self._wl_fetch_cancellable.cancel()
        fetch_cancel = Gio.Cancellable()
        self._wl_fetch_cancellable = fetch_cancel

        try:
            proc = Gio.Subprocess.new(
                [self._wl_paste_bin, "--list-types"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
            proc.communicate_utf8_async(
                None, fetch_cancel, self._on_wl_types_done, fetch_cancel
            )
        except GLib.Error:
            pass

    def _on_wl_types_done(
        self,
        proc: Gio.Subprocess,
        result: Gio.AsyncResult,
        fetch_cancel: Gio.Cancellable,
    ) -> None:
        try:
            ok, stdout, _stderr = proc.communicate_utf8_finish(result)
        except GLib.Error:
            return
        if not ok or not stdout or fetch_cancel.is_cancelled():
            return

        mime_types = [line.strip() for line in stdout.splitlines() if line.strip()]
        if is_sensitive_mime_types(mime_types):
            return

        mime_set = set(mime_types)
        if "image/png" in mime_set:
            self._fetch_wl_paste_payload(
                "image",
                [self._wl_paste_bin or "wl-paste", "--type", "image/png"],
                MAX_IMAGE_BYTES,
                fetch_cancel,
            )
        elif any(
            t in mime_set
            for t in ("text/plain;charset=utf-8", "text/plain", "UTF8_STRING")
        ):
            self._fetch_wl_paste_payload(
                "text",
                [self._wl_paste_bin or "wl-paste", "--no-newline"],
                MAX_TEXT_BYTES,
                fetch_cancel,
            )

    def _fetch_wl_paste_payload(
        self,
        content_type: ContentType,
        argv: list[str],
        max_bytes: int,
        fetch_cancel: Gio.Cancellable,
    ) -> None:
        try:
            proc = Gio.Subprocess.new(
                argv,
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
        except GLib.Error:
            return

        stdout = proc.get_stdout_pipe()
        if stdout is None:
            proc.force_exit()
            return

        def on_done(raw: Optional[bytes]) -> None:
            if not raw or fetch_cancel.is_cancelled():
                return
            if content_type == "image":
                self._ingest_image(raw)
            else:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    return
                self._ingest_text(text)

        self._read_stream_bounded_async(
            stdout,
            max_bytes,
            fetch_cancel,
            on_done,
            on_exceed=proc.force_exit,
        )
