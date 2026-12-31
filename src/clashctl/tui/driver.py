"""Linux Textual driver hardened against terminal hangup and stdin EOF.

Textual's stock ``LinuxDriver.run_input_thread`` breaks only out of its inner
``for`` loop when ``os.read`` returns ``b""`` (EOF). Once a controlling PTY is
closed on Linux, ``select()`` immediately reports the slave fd as readable
(``POLLIN | POLLHUP``) while ``read()`` returns ``0``, turning the outer
``while not self.exit_event.is_set()`` loop into an unthrottled 100%-CPU spin.
In addition, IDE / agent terminal wrappers frequently spawn shells with
``SIGHUP`` set to ``SIG_IGN``, preventing kernel hangup delivery from
terminating the orphaned TUI.

``HangupSafeLinuxDriver`` closes both gaps:
1. Checks raw ``os.read`` bytes *before* incremental UTF-8 decoding (so split
   multi-byte sequences are never confused with EOF). On true EOF or I/O error,
   an interactive TTY triggers immediate app shutdown, while a non-TTY stdin
   unregisters the fd and waits on ``exit_event`` at 0% CPU.
2. Explicitly hooks ``SIGHUP`` (overriding inherited ``SIG_IGN`` when attached
   to a TTY) and ``SIGTERM`` on the asyncio loop.
3. Stops queueing writes once the terminal is lost or ``WriterThread`` dies,
   avoiding ``Queue.put`` deadlocks during shutdown on a dead PTY.
"""

from __future__ import annotations

import contextlib
import errno
import os
import selectors
import signal
import threading
from codecs import getincrementaldecoder
from typing import TYPE_CHECKING, Any

from textual._loop import loop_last
from textual._parser import ParseError
from textual._xterm_parser import XTermParser
from textual.drivers.linux_driver import LinuxDriver
from typing_extensions import Protocol, runtime_checkable

if TYPE_CHECKING:
    from types import FrameType

    from textual.app import App

    _SignalHandler = Any


@runtime_checkable
class _SupportsRequestShutdown(Protocol):
    def request_shutdown(self, *, terminal_lost: bool = False) -> None: ...


class HangupSafeLinuxDriver(LinuxDriver):
    """``LinuxDriver`` that exits cleanly on PTY hangup instead of busy-spinning."""

    def __init__(
        self,
        app: App[Any],
        *,
        debug: bool = False,
        mouse: bool = True,
        size: tuple[int, int] | None = None,
    ) -> None:
        super().__init__(app, debug=debug, mouse=mouse, size=size)
        self._hangup_lock = threading.Lock()
        self._terminal_lost = False
        self._prev_signal_handlers: dict[signal.Signals, _SignalHandler] = {}

    @property
    def terminal_lost(self) -> bool:
        return self._terminal_lost

    def start_application_mode(self) -> None:
        super().start_application_mode()  # type: ignore[no-untyped-call]
        self._install_termination_signals()

    def _install_termination_signals(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        loop = self._loop

        # Override inherited SIG_IGN on SIGHUP when attached to an interactive
        # TTY: IDE / agent terminal hosts often spawn child shells with SIGHUP
        # ignored, which would otherwise orphan the TUI when the tab closes.
        sighup_prev = signal.getsignal(signal.SIGHUP)
        if self.input_tty or sighup_prev != signal.SIG_IGN:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(signal.SIGHUP, self._on_terminal_hangup)
                self._prev_signal_handlers[signal.SIGHUP] = sighup_prev

        sigterm_prev = signal.getsignal(signal.SIGTERM)
        if sigterm_prev != signal.SIG_IGN:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(signal.SIGTERM, self._on_sigterm)
                self._prev_signal_handlers[signal.SIGTERM] = sigterm_prev

    def _restore_signals(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        if not self._prev_signal_handlers:
            return
        loop = self._loop
        prev_items = list(self._prev_signal_handlers.items())
        self._prev_signal_handlers.clear()
        for sig, prev in prev_items:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)
            if prev is not None:
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    signal.signal(sig, prev)

    def _on_terminal_hangup(self, *_args: int | FrameType | None) -> None:
        with self._hangup_lock:
            if self._terminal_lost:
                return
            self._terminal_lost = True
        self._notify_app_shutdown(terminal_lost=True)

    def _on_sigterm(self, *_args: int | FrameType | None) -> None:
        self._notify_app_shutdown(terminal_lost=self._terminal_lost)

    def _notify_app_shutdown(self, *, terminal_lost: bool) -> None:
        app = self._app
        if isinstance(app, _SupportsRequestShutdown):
            app.request_shutdown(terminal_lost=terminal_lost)
            return
        loop = self._loop
        if not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(app.exit)
                return
        with contextlib.suppress(Exception):
            app.exit()

    def write(self, data: str) -> None:
        if self._terminal_lost:
            return
        if self._writer_thread is not None and not self._writer_thread.is_alive():
            self._on_terminal_hangup()
            return
        super().write(data)

    def disable_input(self) -> None:
        self._restore_signals()
        if not self._terminal_lost:
            super().disable_input()
            return
        try:
            if not self.exit_event.is_set():
                if threading.current_thread() is threading.main_thread():
                    signal.signal(signal.SIGWINCH, signal.SIG_DFL)
                self.exit_event.set()
                if (
                    self._key_thread is not None
                    and self._key_thread is not threading.current_thread()
                ):
                    self._key_thread.join()
                self.exit_event.clear()
        except Exception:
            pass

    def stop_application_mode(self) -> None:
        self._restore_signals()
        if self._terminal_lost:
            self.disable_input()
            return
        super().stop_application_mode()

    def close(self) -> None:
        self._restore_signals()
        if (
            not self._terminal_lost
            and self._writer_thread is not None
            and self._writer_thread.is_alive()
        ):
            self._writer_thread.stop()

    def run_input_thread(self) -> None:
        """Wait for input and dispatch events without spinning on EOF."""
        selector = selectors.SelectSelector()
        selector.register(self.fileno, selectors.EVENT_READ)

        fileno = self.fileno
        event_read = selectors.EVENT_READ

        parser = XTermParser(self._debug)
        feed = parser.feed
        tick = parser.tick

        decode = getincrementaldecoder("utf-8")().decode
        read = os.read
        eof = False

        def process_selector_events(
            selector_events: list[tuple[selectors.SelectorKey, int]],
            final: bool = False,
        ) -> None:
            nonlocal eof
            for last, (_selector_key, mask) in loop_last(selector_events):
                if mask & event_read:
                    try:
                        raw_data = read(fileno, 1024 * 4)
                    except OSError as exc:
                        if exc.errno == errno.EINTR:
                            continue
                        eof = True
                        break
                    if not raw_data:
                        eof = True
                        break
                    unicode_data = decode(raw_data, final=final and last)
                    if not unicode_data:
                        # Incomplete multi-byte UTF-8 prefix buffered by decoder.
                        continue
                    for event in feed(unicode_data):
                        self.process_message(event)
            for event in tick():
                self.process_message(event)

        try:
            while not self.exit_event.is_set() and not eof:
                process_selector_events(selector.select(0.1))
            with contextlib.suppress(KeyError):
                selector.unregister(self.fileno)
            if eof:
                if self.input_tty:
                    self._on_terminal_hangup()
                else:
                    # Non-TTY stdin (e.g. /dev/null or closed pipe): flush parser
                    # ticks once and park until shutdown instead of busy-spinning.
                    process_selector_events([], final=True)
                    self.exit_event.wait()
            else:
                process_selector_events(selector.select(0.1), final=True)
        finally:
            selector.close()
            with contextlib.suppress(EOFError, ParseError):
                for _event in feed(""):
                    pass
