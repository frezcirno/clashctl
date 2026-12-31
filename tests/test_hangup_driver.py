"""Tests for terminal hangup / stdin EOF protection in ``HangupSafeLinuxDriver``."""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from textual import events
from textual.app import App
from textual.message import Message

from clashctl.config import AppConfig
from clashctl.tui.app import ClashCtlApp

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY driver tests")


class _StubApp(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.shutdown_calls: list[bool] = []

    def request_shutdown(self, *, terminal_lost: bool = False) -> None:
        self.shutdown_calls.append(terminal_lost)


def test_clashctl_app_selects_hangup_safe_driver() -> None:
    from clashctl.tui.driver import HangupSafeLinuxDriver

    app = ClashCtlApp(AppConfig())
    assert app.get_driver_class() is HangupSafeLinuxDriver


async def test_tty_eof_triggers_immediate_shutdown_without_spinning() -> None:
    from clashctl.tui.driver import HangupSafeLinuxDriver

    app = _StubApp()
    driver = HangupSafeLinuxDriver(app, size=(80, 24))
    r_fd, w_fd = os.pipe()
    try:
        os.close(w_fd)
        w_fd = -1
        driver.fileno = r_fd
        driver.input_tty = True

        t = threading.Thread(target=driver.run_input_thread, daemon=True)
        t.start()
        t.join(timeout=1.0)

        assert not t.is_alive(), "input thread spun on EOF instead of exiting"
        assert driver.terminal_lost is True
        assert app.shutdown_calls == [True]
    finally:
        if w_fd != -1:
            os.close(w_fd)
        os.close(r_fd)


async def test_non_tty_eof_parks_at_zero_cpu_until_exit_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clashctl.tui.driver import HangupSafeLinuxDriver

    app = _StubApp()
    driver = HangupSafeLinuxDriver(app, size=(80, 24))
    r_fd, w_fd = os.pipe()
    read_calls = 0
    real_read = os.read

    def counted_read(fd: int, n: int) -> bytes:
        nonlocal read_calls
        if fd == r_fd:
            read_calls += 1
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", counted_read)
    try:
        os.close(w_fd)
        w_fd = -1
        driver.fileno = r_fd
        driver.input_tty = False

        t = threading.Thread(target=driver.run_input_thread, daemon=True)
        t.start()
        time.sleep(0.05)

        # Must have read EOF once and parked on exit_event rather than busy-looping.
        assert read_calls == 1
        assert app.shutdown_calls == []
        assert driver.terminal_lost is False

        driver.exit_event.set()
        t.join(timeout=1.0)
        assert not t.is_alive()
    finally:
        if w_fd != -1:
            os.close(w_fd)
        os.close(r_fd)


async def test_split_multibyte_utf8_is_not_mistaken_for_eof() -> None:
    from clashctl.tui.driver import HangupSafeLinuxDriver

    received: list[Message] = []

    class _CapturingDriver(HangupSafeLinuxDriver):
        def process_message(self, message: Message) -> None:
            received.append(message)

    app = _StubApp()
    driver = _CapturingDriver(app, size=(80, 24))
    r_fd, w_fd = os.pipe()
    try:
        driver.fileno = r_fd
        driver.input_tty = True

        t = threading.Thread(target=driver.run_input_thread, daemon=True)
        t.start()

        payload = "中".encode()  # 3-byte UTF-8: e4 b8 ad
        os.write(w_fd, payload[:1])
        time.sleep(0.03)
        assert t.is_alive()
        assert driver.terminal_lost is False

        os.write(w_fd, payload[1:])
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if any(isinstance(m, events.Key) and m.character == "中" for m in received):
                break
            time.sleep(0.01)

        assert any(isinstance(m, events.Key) and m.character == "中" for m in received)
        assert driver.terminal_lost is False
        assert app.shutdown_calls == []

        driver.exit_event.set()
        t.join(timeout=1.0)
        assert not t.is_alive()
    finally:
        os.close(w_fd)
        os.close(r_fd)


async def test_dead_writer_thread_does_not_deadlock_write_or_close() -> None:
    from clashctl.tui.driver import HangupSafeLinuxDriver

    class _DeadFullWriter:
        def __init__(self) -> None:
            self._queue: queue.Queue[str | None] = queue.Queue(maxsize=1)
            self._queue.put_nowait("stuck")

        def is_alive(self) -> bool:
            return False

        def write(self, text: str) -> None:
            self._queue.put(text, timeout=0.2)

        def stop(self) -> None:
            self._queue.put(None, timeout=0.2)

    app = _StubApp()
    driver = HangupSafeLinuxDriver(app, size=(80, 24))
    dead_writer: Any = _DeadFullWriter()
    driver._writer_thread = dead_writer

    driver.write("frame after hangup")
    assert driver.terminal_lost is True
    assert app.shutdown_calls == [True]

    # Subsequent writes, stop_application_mode, and close must return immediately.
    driver.write("another frame")
    driver.stop_application_mode()
    driver.close()


def test_pty_close_terminates_clashctl_when_sighup_is_ignored(tmp_path: Path) -> None:
    """Reproduce closing an IDE/agy terminal tab where SIGHUP was inherited as SIG_IGN."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("", encoding="utf-8")

    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = os.environ.copy()
    existing_py_path = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src_dir}:{existing_py_path}" if existing_py_path else src_dir
    env.setdefault("TERM", "xterm-256color")

    master_fd, slave_fd = os.openpty()
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import signal, sys; "
                    "signal.signal(signal.SIGHUP, signal.SIG_IGN); "
                    "from clashctl.cli import main; "
                    f"sys.exit(main(['-c', {str(cfg_path)!r}]))"
                ),
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
        os.close(slave_fd)
        slave_fd = -1

        # Wait until Textual enters alt-screen (\x1b[?1049h) so we know the input
        # thread and event loop are live on the PTY.
        os.set_blocking(master_fd, False)
        buf = bytearray()
        deadline = time.monotonic() + 5.0
        while b"\x1b[?1049h" not in buf:
            assert proc.poll() is None, f"clashctl exited early with {proc.returncode}"
            assert time.monotonic() < deadline, (
                f"timed out waiting for alt-screen; got {bytes(buf)!r}"
            )
            try:
                chunk = os.read(master_fd, 4096)
                if chunk:
                    buf.extend(chunk)
            except BlockingIOError:
                time.sleep(0.02)

        # Simulate closing the terminal tab: destroy the PTY master.
        os.close(master_fd)
        master_fd = -1

        ret = proc.wait(timeout=3.0)
        assert ret == 0
    finally:
        if slave_fd != -1:
            os.close(slave_fd)
        if master_fd != -1:
            os.close(master_fd)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.0)


def test_sighup_terminates_clashctl_on_open_pty_even_if_initially_ignored(tmp_path: Path) -> None:
    """Verify explicit SIGHUP handling overrides inherited SIG_IGN on an interactive TTY."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("", encoding="utf-8")

    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = os.environ.copy()
    existing_py_path = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src_dir}:{existing_py_path}" if existing_py_path else src_dir
    env.setdefault("TERM", "xterm-256color")

    master_fd, slave_fd = os.openpty()
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import signal, sys; "
                    "signal.signal(signal.SIGHUP, signal.SIG_IGN); "
                    "from clashctl.cli import main; "
                    f"sys.exit(main(['-c', {str(cfg_path)!r}]))"
                ),
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
        os.close(slave_fd)
        slave_fd = -1

        os.set_blocking(master_fd, False)
        buf = bytearray()
        deadline = time.monotonic() + 5.0
        while b"\x1b[?1049h" not in buf:
            assert proc.poll() is None, f"clashctl exited early with {proc.returncode}"
            assert time.monotonic() < deadline
            try:
                chunk = os.read(master_fd, 4096)
                if chunk:
                    buf.extend(chunk)
            except BlockingIOError:
                time.sleep(0.02)

        # Keep master_fd open so stdin does not hit EOF; SIGHUP alone must exit cleanly.
        os.kill(proc.pid, signal.SIGHUP)
        ret = proc.wait(timeout=3.0)
        assert ret == 0
    finally:
        if slave_fd != -1:
            os.close(slave_fd)
        os.close(master_fd)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.0)
