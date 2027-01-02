"""Run from a Workforce CLI task as python gpu_command.py MINUTES program arg ... (a turn on the graphics card), or
memory GB program arg ... (any other big program: it starts when there is room in memory)."""
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import resource_guard
import winjob


def main():
    memory = sys.argv[1:2] == ["memory"]
    args = sys.argv[2 if memory else 1:]
    if len(args) < 2 or not args[0].isdigit() or not 1 <= int(args[0]) <= (999 if memory else 60):
        sys.exit("Supply 1-60 minutes, or memory and how many GB it needs, and a program with its arguments.")
    minutes, program = float("inf") if memory else int(args[0]), args[1:]
    port, token = os.environ.pop("WF_GPU_TURN").split()
    with socket.create_connection(("127.0.0.1", int(port)), timeout=5) as sock:
        sock.sendall(f"{token} {'memory ' if memory else ''}{args[0]}{'' if memory else ' ' + resource_guard.job_label(subprocess.list2cmdline(program))}\n".encode())
        sock.settimeout(7200)
        answers = sock.makefile("rb")
        while (line := answers.readline()).startswith(b"note "):
            print("Workforce: " + line[5:].decode(errors="replace").strip(), flush=True)
        if line != b"ready\n":
            sys.exit("Not started" if memory else "GPU turn unavailable")
        end = time.monotonic() + minutes * 60
        opts = {"creationflags": subprocess.CREATE_NO_WINDOW, "stdout": sys.stdout, "stderr": sys.stderr} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen(program, **opts)
        held = winjob.hold(proc.pid)
        try:
            sock.settimeout(0.25)
            heard, tell_at = b"", 0.0
            while proc.poll() is None:
                if time.monotonic() >= end:
                    sys.exit("GPU turn expired")
                if time.monotonic() >= tell_at:       # Workforce can't see this job: what it has used so far
                    tell_at = time.monotonic() + 5
                    for what, used in (("cpu", winjob.cpu(held, proc.pid)), ("mem", winjob.memory(held))):
                        if used is None:
                            continue
                        try:
                            sock.sendall(f"{what} {used:.2f}\n".encode())
                        except OSError:
                            sys.exit("Workforce ended this turn")
                try:
                    got = sock.recv(4096)
                except socket.timeout:
                    continue
                *lines, heard = (heard + got).split(b"\n")
                for line in lines:
                    if line.startswith(b"note "):
                        print("Workforce: " + line[5:].decode(errors="replace"), flush=True)
                if not got or heard.startswith(b"stop"):
                    sys.exit("Workforce ended this GPU turn")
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
