"""Entrypoint and hardened Adw.Application daemon/D-Bus toggle controller for WayV."""

from __future__ import annotations

import ctypes
import logging
import resource
import signal
import sys
from pathlib import Path
from typing import Optional

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import gi  # noqa: E402

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix  # noqa: E402
except (ImportError, ValueError):
    GLibUnix = None  # type: ignore[assignment]

from clipboard_monitor import ClipboardMonitor  # noqa: E402
from state import ClipboardState  # noqa: E402
from ui import WayVWindow  # noqa: E402

APP_ID = "dev.local.WayV"
PR_SET_DUMPABLE = 4


def _harden_process() -> None:
    """Prevent core dumps and non-root ptrace/mem inspection of RAM clipboard data."""
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (OSError, ValueError):
        pass
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    except OSError:
        pass


class WayVApplication(Adw.Application):
    """Single-instance Adw.Application running in RAM and controlled via D-Bus."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self.add_main_option(
            "daemon",
            ord("d"),
            GLib.OptionFlags.NONE,
            GLib.OptionArg.NONE,
            "Inicia o WayV em segundo plano sem exibir a janela",
            None,
        )
        self.add_main_option(
            "toggle",
            ord("t"),
            GLib.OptionFlags.NONE,
            GLib.OptionArg.NONE,
            "Alterna a visibilidade da janela pop-up via D-Bus",
            None,
        )

        self._state: Optional[ClipboardState] = None
        self._monitor: Optional[ClipboardMonitor] = None
        self._window: Optional[WayVWindow] = None
        self._screensaver_proxy: Optional[Gio.DBusProxy] = None
        self._screensaver_sig_id: int = 0
        self._is_held: bool = False

    def do_startup(self) -> None:  # noqa: N802
        Adw.Application.do_startup(self)
        self._load_css()

        self._state = ClipboardState()
        self._monitor = ClipboardMonitor(self._state)
        self._window = WayVWindow(self, self._state, self._monitor)
        self._monitor.start()
        self._subscribe_screensaver()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:  # noqa: N802
        options = command_line.get_options_dict().end().unpack()

        if not self._is_held:
            self.hold()
            self._is_held = True

        if self._window is None:
            return 1

        if "toggle" in options:
            self._window.toggle_popup()
        elif "daemon" in options:
            pass
        else:
            self._window.show_popup()

        return 0

    def do_shutdown(self) -> None:  # noqa: N802
        if self._screensaver_proxy is not None and self._screensaver_sig_id:
            self._screensaver_proxy.disconnect(self._screensaver_sig_id)
            self._screensaver_sig_id = 0
        self._screensaver_proxy = None

        if self._monitor is not None:
            self._monitor.stop()
        if self._window is not None:
            self._window.clear_cache()
        if self._state is not None:
            self._state.clear_all()
        Adw.Application.do_shutdown(self)

    def _subscribe_screensaver(self) -> None:
        Gio.DBusProxy.new_for_bus(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None,
            "org.gnome.ScreenSaver",
            "/org/gnome/ScreenSaver",
            "org.gnome.ScreenSaver",
            None,
            self._on_screensaver_proxy_ready,
        )

    def _on_screensaver_proxy_ready(
        self, _source: Optional[Gio.DBusProxy], result: Gio.AsyncResult
    ) -> None:
        try:
            proxy = Gio.DBusProxy.new_for_bus_finish(result)
        except GLib.Error:
            return
        self._screensaver_proxy = proxy
        self._screensaver_sig_id = proxy.connect(
            "g-signal", self._on_screensaver_signal
        )

    def _on_screensaver_signal(
        self,
        _proxy: Gio.DBusProxy,
        _sender: Optional[str],
        signal_name: str,
        parameters: GLib.Variant,
    ) -> None:
        if signal_name != "ActiveChanged":
            return
        if parameters.get_type_string() != "(b)":
            return
        (locked,) = parameters.unpack()
        if locked and self._window is not None:
            self._window.hide_popup()
        if self._monitor is not None:
            self._monitor.set_screen_locked(bool(locked))

    def _load_css(self) -> None:
        css_path = SRC_DIR / "style.css"
        if not css_path.is_file():
            return
        display = Gdk.Display.get_default()
        if display is None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_path(str(css_path))
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )


def _install_unix_signal_handlers(app: WayVApplication) -> None:
    def _on_signal() -> bool:
        app.quit()
        return GLib.SOURCE_REMOVE

    signal_add = (
        GLibUnix.signal_add
        if GLibUnix is not None and hasattr(GLibUnix, "signal_add")
        else GLib.unix_signal_add
    )
    signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_signal)
    signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_signal)


def main(argv: Optional[list[str]] = None) -> int:
    _harden_process()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    app = WayVApplication()
    _install_unix_signal_handlers(app)
    return app.run(sys.argv if argv is None else argv)


if __name__ == "__main__":
    raise SystemExit(main())
