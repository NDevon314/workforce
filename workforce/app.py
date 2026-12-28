"""Standalone desktop mode: the server runs in the background and the dashboard opens in its own window."""
from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
import time
import webbrowser

import httpx
import uvicorn


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


class Server(uvicorn.Server):
    """uvicorn's server, but one page that is closing just now can't break the shutdown. Closing the window closes the
    page's live connection; uvicorn then failed on that connection and skipped the rest: stopping the businesses and
    closing Ollama and ComfyUI.

    It also keeps listening. On Windows, Python closes the listening socket for good when a device drops off while it is
    connecting (WinError 64: a phone that locks or changes network). The app went on working with nobody able to open it."""
    _where: list[tuple] = []        # the addresses it listens on, as they really are (port 0 becomes a number)
    _reopen_failed = False

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if self.started and sockets is None:
            self._where = [s.getsockname()[:2] for server in self.servers for s in server.sockets]

    async def on_tick(self, counter: int) -> bool:
        if counter % 10 == 0 and self._where and not self.should_exit and not self._listening():
            await self._listen_again()
        return await super().on_tick(counter)

    def _listening(self) -> bool:
        open_ = [s for server in self.servers for s in server.sockets if s.fileno() != -1]
        return len(open_) >= len(self._where)

    async def _listen_again(self) -> None:
        """Open the same addresses again. Pages that are connected stay connected."""
        for server in self.servers:
            server.close()
        self.servers = []
        config = self.config

        def protocol():
            return config.http_protocol_class(config=config, server_state=self.server_state, app_state=self.lifespan.state)
        try:
            for host, port in self._where:
                self.servers.append(await asyncio.get_running_loop().create_server(
                    protocol, host=host, port=port, ssl=config.ssl, backlog=config.backlog))
        except OSError as e:            # tried again in a second
            if not self._reopen_failed:
                _note(f"Stopped listening and couldn't start again yet: {e}")
            self._reopen_failed = True
            return
        self._reopen_failed = False
        _note("A dropped connection closed the port. Listening again on "
              + ", ".join(f"{host}:{port}" for host, port in self._where) + ".")

    async def shutdown(self, sockets=None) -> None:
        for c in list(self.server_state.connections):
            c.shutdown = _forgiving(c, c.shutdown)
        await super().shutdown(sockets=sockets)


def _note(message: str) -> None:
    """The desktop app has no console, so this goes in a file: ~/.workforce/logs/server.log."""
    from .discover import _log_file
    try:
        with _log_file("server").open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} {message}\n")
    except OSError:
        pass


def _forgiving(connection, shutdown):
    def run() -> None:
        try:
            shutdown()
        except Exception:  # noqa: BLE001 - it's on its way out already
            if (transport := getattr(connection, "transport", None)) is not None:
                transport.close()
    return run


def wait_ready(url: str, timeout: float = 30.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if httpx.get(f"{url}/api/state", timeout=2).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    return False


def run_app(app, host: str = "127.0.0.1", port: int | None = None, title: str = "Workforce") -> None:
    port = port or free_port(host)
    # Listening on every network (remote access) still opens this computer's own window on 127.0.0.1.
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::', '') else host}:{port}"
    server = Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                           timeout_graceful_shutdown=5))   # a slow request never holds up saving and closing
    app.state.serving = lambda: server.started
    app.state.server = server
    app.state.request_exit = lambda: _quit(server)   # the dashboard's Quit button
    thread = threading.Thread(target=server.run, name="workforce-server", daemon=True)
    thread.start()
    if not wait_ready(url):
        server.should_exit = True
        raise SystemExit(f"Workforce server didn't start on {url}. Is another copy of Workforce, or another program, "
                         f"already using port {port}? Close it, or start with --port <another number>.")

    try:
        import webview  # pywebview: optional native window
    except ImportError:
        webview = None

    if webview is not None:
        try:
            window = _open_window(webview, title, url)
            if sys.platform == "darwin":
                # Cmd+Q ends the process inside start(), so everything is saved and closed as the window is asked to.
                window.events.closing += lambda: _shutdown(server, thread)
            webview.start()  # blocks until the window is closed
        except Exception as e:  # no GUI backend available (e.g. headless): fall back to the browser
            print(f"Native window unavailable ({e}); opening in your browser instead.")
            webview = None
        else:
            _shutdown(server, thread)
            return

    print(f"Workforce is running at {url}  (install the desktop extra for a native window: pip install -e '.[desktop]')")
    print("Press Ctrl+C to quit.")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        while thread.is_alive():
            thread.join(0.5)
    except KeyboardInterrupt:
        pass
    _shutdown(server, thread)


def _open_window(webview, title: str, url: str):
    """The dashboard's window, with the normal right-click menu (spelling suggestions, copy, paste). pywebview turns that menu
    off on Windows, and turning it on only counts for pages opened afterwards: so an empty page first, then the dashboard."""
    look = {"width": 1500, "height": 950, "min_size": (1000, 650),
            "text_select": True}        # off by default: nothing could be selected or copied
    if os.name != "nt":
        return webview.create_window(title, url, **look)
    window = webview.create_window(title, html="<body style='background:#0d1016'></body>", **look)

    def first() -> None:
        window.events.loaded -= first
        try:
            from System import Action
            view = window.native.browser.webview

            def on() -> None:
                view.CoreWebView2.Settings.AreDefaultContextMenusEnabled = True
            view.Invoke(Action(on))      # only the window's own thread may change it
        except Exception as e:           # another kind of window: it keeps the menu it has
            print(f"Right-click menu unavailable: {type(e).__name__}: {e}")
        window.load_url(url)
    window.events.loaded += first
    return window


def _quit(server: uvicorn.Server) -> None:
    """Quit from the dashboard: close the window (which shuts the server down), or stop the server directly."""
    try:
        import webview
        for w in list(webview.windows):
            w.destroy()
    except Exception:  # no native window: the browser loop below notices the server stopping
        pass
    server.should_exit = True


def _shutdown(server: uvicorn.Server, thread: threading.Thread) -> None:
    server.should_exit = True
    thread.join(timeout=45)   # saves, stops everyone, then closes Ollama and ComfyUI
    if thread.is_alive():
        from .discover import quit_log
        quit_log("Desktop stopped waiting after 45 seconds. Helper shutdown may be incomplete.")


def start_new_copy() -> None:
    """Hand off to a replacement which waits for this process before loading any state."""
    import subprocess

    frozen = getattr(sys, "frozen", False)
    command = [sys.executable] if frozen else [sys.executable, "-m", "workforce"]
    if not frozen and os.path.basename(sys.argv[0]) == "desktop.py":
        command = [sys.executable, os.path.abspath(sys.argv[0])]
    # --fresh is a one-time instruction, never discard saved work on restart.
    command.extend(arg for arg in sys.argv[1:] if arg not in ("--fresh", "--open-anyway"))
    env = dict(os.environ, WORKFORCE_WAIT_PID=str(os.getpid()))
    if frozen:
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.Popen(command, env=env, creationflags=flags, start_new_session=os.name != "nt",
                     stdin=subprocess.DEVNULL)


def wait_for_previous_copy() -> None:
    pid = int(os.environ.pop("WORKFORCE_WAIT_PID", "0"))
    if pid <= 0:
        return
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            if ctypes.get_last_error() == 87:  # process already exited
                return
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kernel.WaitForSingleObject(ctypes.c_void_p(handle), 180000) == 0:
                return
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    else:
        until = time.monotonic() + 180
        while time.monotonic() < until:
            if os.getppid() != pid:
                return
            time.sleep(0.2)
    raise SystemExit("The previous Workforce is still closing. Please open Workforce again once it finishes.")


def focus_window(pid: int) -> bool:
    """Restore only the native dashboard owned by the verified running copy."""
    if pid <= 0:
        return False
    if sys.platform == "darwin":
        try:
            import AppKit  # optional, installed with the Cocoa webview
            target = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if target is None or target.activationPolicy() != AppKit.NSApplicationActivationPolicyRegular:
                return False
            options = AppKit.NSApplicationActivateAllWindows | AppKit.NSApplicationActivateIgnoringOtherApps
            return bool(target.activateWithOptions_(options))
        except Exception:  # unavailable native window: only_copy falls back to the browser
            return False
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes as win

    user = ctypes.WinDLL("user32")
    callback = ctypes.WINFUNCTYPE(win.BOOL, win.HWND, win.LPARAM)
    user.GetWindowThreadProcessId.argtypes = [win.HWND, ctypes.POINTER(win.DWORD)]
    user.IsWindowVisible.argtypes = user.IsIconic.argtypes = user.SetForegroundWindow.argtypes = [win.HWND]
    user.GetWindowTextW.argtypes = [win.HWND, win.LPWSTR, ctypes.c_int]
    user.ShowWindowAsync.argtypes = [win.HWND, ctypes.c_int]
    found = False

    @callback
    def visit(hwnd, _):
        nonlocal found
        owner = win.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(256)
            user.GetWindowTextW(hwnd, title, len(title))
            if title.value == "Workforce":
                if user.IsIconic(hwnd):
                    user.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
                user.SetForegroundWindow(hwnd)
                found = True
                return False
        return True

    user.EnumWindows(visit, 0)
    return found
