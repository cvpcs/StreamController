"""
Author: Core447
Year: 2026

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
any later version.

This programm comes with ABSOLUTELY NO WARRANTY!

You should have received a copy of the GNU General Public License
along with this program. If not, see <https://www.gnu.org/licenses/>.
"""
"""
Headless application host used by ``--daemon-only``.

The desktop app runs inside an ``Adw.Application``, which needs a display: it
installs a CSS provider on the default ``GdkDisplay``, builds icon themes and,
when a window is shown, talks to X/Wayland. On a truly headless box (no
``$DISPLAY``/``$WAYLAND_DISPLAY``) there is no ``GdkDisplay`` at all, so none of
that can run - and neither can the UI module tree be imported, because it
subclasses ``Gtk``/``Adw`` widgets.

This module provides the non-GUI half of the app instead: it keeps a GLib main
loop running (so ``GLib.idle_add``, timers and signals behave as in the GUI),
owns the ``com.core447.StreamController`` bus name on the session bus so the
DBus API in :mod:`src.api` is reachable by the CLI and external tools, and tears
everything down the way ``App.on_quit`` does - minus the windows.

It uses only GDBus / dasbus (never dbus-python attached to a loop), matching the
constraint enforced by ``tests/test_dbus_mainloop.py``.
"""
import multiprocessing
import os
import signal
import sys
import threading

from gi.repository import Gio, GLib
from loguru import logger as log

import globals as gl

DBUS_NAME = "com.core447.StreamController"


class HeadlessApplication:
    """A minimal, display-free stand-in for ``App``.

    Exposes just the handful of methods the deck and plugin backends touch on
    ``gl.app`` while no window exists - notifications become log lines - and
    keeps the process alive on a GLib main loop driven by D-Bus. There is no
    ``main_win``, so every UI hook gated on ``recursive_hasattr(gl,
    "app.main_win...")`` correctly resolves to nothing.
    """

    def __init__(self):
        self.daemon_only = True
        self._loop = GLib.MainLoop()
        self._owner_id = None
        self._shutting_down = False

    # ── gl.app surface used by the backends (no notification server here) ──

    def send_notification(self, icon_name: str, title: str, body: str,
                          button=None, category: str = "im.error") -> None:
        log.info(f"[notification] {title}: {body}")

    def send_outdated_plugin_notification(self, plugin_id: str) -> None:
        log.warning(f"Plugin '{plugin_id}' is out of date and needs an update")

    def send_missing_plugin_notification(self, plugin_id: str) -> None:
        log.error(f"Plugin '{plugin_id}' is missing - its actions cannot run")

    # ── Lifecycle ──────────────────────────────────────────────────────

    def request_quit(self, *args) -> None:
        """Schedule shutdown on the main context (safe from any thread/signal)."""
        GLib.idle_add(self.shutdown)

    def register_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self._on_signal)
            except (ValueError, OSError):
                log.debug(f"Could not install handler for {sig}")

    def _on_signal(self, signum, frame) -> None:
        log.info(f"Received signal {signum}, shutting down")
        self.request_quit()

    def acquire_bus_name(self, on_acquired: callable) -> None:
        """Own the well-known bus name; run ``on_acquired`` once it is ours.

        The callback fires once we have become the owner; the "already owned by
        someone else" case is handled before this by :func:`run_headless`."""
        def _name_acquired(connection, name):
            log.info(f"Acquired D-Bus name {name}")
            try:
                on_acquired()
            except Exception as e:  # pragma: no cover - defensive
                log.exception(f"Error while starting headless services: {e}")
                self.request_quit()

        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION, DBUS_NAME, Gio.BusNameOwnerFlags.NONE, _name_acquired
        )

    def run(self) -> None:
        """Block on the GLib main loop until :meth:`shutdown` stops it."""
        try:
            self._loop.run()
        except KeyboardInterrupt:  # pragma: no cover - belt & suspenders
            self.shutdown()


    @log.catch
    def shutdown(self) -> None:
        """Tear everything down like ``App.on_quit`` does, without any windows."""
        if self._shutting_down:
            return
        self._shutting_down = True
        log.info("Quitting...")

        from src.api import stop_dbus_service
        stop_dbus_service()

        from src.Signals import Signals
        gl.signal_manager.trigger_signal(Signals.AppQuit)

        gl.threads_running = False

        # Balance a cooperative shutdown that stalls on a hung thread.
        timer = threading.Timer(6, self.force_quit)
        timer.name = "force_quit_timer"
        timer.daemon = True
        timer.start()

        for ctrl in getattr(gl.deck_manager, "deck_controller", []):
            try:
                ctrl.delete()
            except Exception as e:
                log.error(f"Error deleting deck controller: {e}")

        try:
            gl.deck_manager.stop_usb_monitoring()
        except Exception as e:
            log.error(f"Error stopping USB monitoring: {e}")

        try:
            gl.plugin_manager.loop_daemon = False
        except Exception:
            pass

        for thread in threading.enumerate():
            if thread is not threading.current_thread() and not thread.daemon:
                thread.join(timeout=5)
                if thread.is_alive():
                    log.error(f"Thread {thread.name} did not exit in time")

        for child in multiprocessing.active_children():
            try:
                child.terminate()
            except Exception:
                pass

        try:
            gl.tray_icon.stop()
        except Exception:
            pass

        try:
            gl.deck_manager.close_all()
        except Exception as e:
            log.error(f"Error closing decks: {e}")

        # Release the bus name so a replacement instance can take over.
        if self._owner_id is not None:
            try:
                GLib.source_remove(self._owner_id)
            except Exception:
                pass
            self._owner_id = None

        log.success("Stopped StreamController. Have a nice day!")
        log.stop()

        if self._loop.is_running():
            self._loop.quit()

    def force_quit(self) -> None:
        log.info("Forcing quit...")
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(1)


def _name_is_taken() -> bool:
    """Whether another connection already owns :data:`DBUS_NAME`.

    A single blocking dbus-python call - never attached to a loop, so it is
    allowed by the main-loop guard test."""
    try:
        import dbus
        return dbus.SessionBus().name_has_owner(DBUS_NAME)
    except Exception:
        # No bus / unreadable address: let the caller try to start normally.
        return False


def run_headless() -> None:
    """Start the headless daemon and block until it exits.

    Called from ``main.py`` only for ``--daemon-only``; by this point the decks
    are already loaded (``DeckManager.load_decks()`` runs before us)."""
    # Safety net on top of main.py's single-instance check: if anything still
    # owns the bus name we are not the primary instance and must not double-run.
    if _name_is_taken():
        log.info("Another StreamController instance is running; exiting")
        sys.exit(0)

    app = HeadlessApplication()
    gl.app = app
    app.register_signal_handlers()

    def on_api_ready():
        from src.api import start_dbus_service
        # The name is owned by the time this runs (acquire_bus_name), so export
        # the API over it. This mirrors App.on_activate's tail.
        start_dbus_service()
        for task in list(gl.app_loading_finished_tasks):
            if callable(task):
                try:
                    task()
                except Exception as e:
                    log.error(f"Error running app-loading-finished task: {e}")
        gl.app_loading_finished_tasks.clear()
        log.success("Finished loading app (daemon-only)")

    app.acquire_bus_name(on_api_ready)
    app.run()
