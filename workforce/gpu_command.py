"""Run from a Workforce CLI task as python gpu_command.py MINUTES program arg ..."""
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import winjob


def main():
    if len(sys.argv) < 3 or not sys.argv[1].isdigit() or not 1 <= int(sys.argv[1]) <= 60:
        sys.exit("Supply 1-60 minutes and a program with its arguments.")
    minutes = int(sys.argv[1])
    port, token = os.environ.pop("WF_GPU_TURN").split()
    with socket.create_connection(("127.0.0.1", int(port)), timeout=5) as sock:
        sock.sendall(f"{token} {minutes}\n".encode())
        sock.settimeout(7200)
        if sock.makefile("rb").readline() != b"ready\n":
            sys.exit("GPU turn unavailable")
        end = time.monotonic() + minutes * 60
        opts = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen(sys.argv[2:], **opts)
        held = winjob.hold(proc.pid)
        try:
            sock.settimeout(0.25)
            while proc.poll() is None:
                if time.monotonic() >= end:
                    sys.exit("GPU turn expired")
                try:
                    sock.recv(1)
                    sys.exit("Workforce ended this GPU turn")
                except socket.timeout:
                    pass
            return proc.returncode
        finally:
            if os.name == "nt":
                winjob.end(held)
                if not held and proc.poll() is None:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                                   creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait()


if __name__ == "__main__":
    sys.exit(main())
