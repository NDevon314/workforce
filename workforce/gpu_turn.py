"""Task-scoped coordination for CLI GPU commands. The server never receives or executes a command."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import time

from .compute import RUN_WAIT_TEXT


HELP = ("For a command needing a local GPU turn, start the helper with Bash run_in_background=true and read its "
        "output. Run Python with the script path in the WF_GPU_HELPER environment variable, then 15, then the program "
        "and arguments. Use 1-60 minutes. Keep the program under the helper in the foreground. The wait for a turn "
        "doesn't use those minutes. Start any other program that needs 2 GB of memory or more (a render, a model, a big test) "
        "the same way, with the word memory and the GB it needs instead of the minutes, such as: memory 4 program. It starts "
        "when the computer has room. Never ask the owner to pause another business for this.")


def _deadline_text(minutes):
    end = time.strftime("%H:%M", time.localtime(time.time() + minutes * 60))
    return f"GPU turn until {end} ({minutes} min maximum)"


def deadline(rt, minutes):
    rt.queued = False
    rt.note_activity(_deadline_text(minutes))


@asynccontextmanager
async def cli_turns(rt, env):
    token = secrets.token_hex(24)
    clients = set()

    def show_status(text):
        # The helper runs in the background. Only the parent knows if it is safe to restart.
        rt.agent.activity = text[:300]
        rt.touch()

    async def big_program(gb, worked, writer):
        """Only room in memory, not the card. No time limit: it ends with its program, or with the task."""
        before = rt.agent.activity
        async with rt.org.compute.memory_turn(gb, show_status, owner=rt) as mem:
            mem.used = lambda: worked.get("mem")
            if rt.agent.activity == RUN_WAIT_TEXT:
                show_status(before)
            writer.write(b"ready\n")
            await writer.drain()
            await asyncio.Event().wait()       # until it disconnects

    async def serve(reader, writer):
        task = asyncio.current_task()
        clients.add(task)
        monitor = None

        def say(text):
            if not writer.is_closing():
                writer.write(b"note " + text.encode() + b"\n")     # the helper prints it, where the engineer reads

        def tell(text, passing):
            if passing:      # stale by the next run: said now, and logged
                rt.org.log(rt.agent, "note", text)
            else:
                rt.card_note(text)
            say(text)
        try:
            async with asyncio.timeout(5):
                line = (await reader.readline()).decode().strip().split()
            big = line[1:2] == ["memory"]
            if len(line) not in ((3,) if big else (2, 3)) or not secrets.compare_digest(line[0], token):
                return
            minutes = int(line[2 if big else 1])
            job = "" if big else "".join(line[2:])         # which script it is, as a short code
            if not 1 <= minutes <= (999 if big else 60):
                return
            worked = {}

            async def disconnect():
                try:
                    while line := await reader.readline():
                        if line.startswith((b"cpu ", b"mem ")):
                            worked[line[:3].decode()] = float(line[4:])
                except (OSError, ValueError):       # killed, not closed: Windows resets the connection, and the turn must end all the same
                    pass
                if not task.cancelling():
                    task.cancel()
            monitor = asyncio.create_task(disconnect())
            if big:
                return await big_program(minutes, worked, writer)
            async with asyncio.timeout(7200) as waiting:
                async with rt.org.compute.command_turn(rt.agent.name, show_status, tell, rt, job) as use:
                    waiting.reschedule(None)
                    use.cpu, use.memory = lambda: worked.get("cpu"), lambda: worked.get("mem")
                    show_status(_deadline_text(minutes))
                    writer.write(b"ready\n")
                    await writer.drain()
                    try:
                        async with asyncio.timeout(minutes * 60):
                            await use.over.wait()   # ...or disconnected, deadline reached or task stopped
                        rt.org.log(rt.agent, "note", use.why)
                        say(use.why)
                    finally:
                        # Tell a live helper to stop and allow it to reap its tree before the next grant.
                        if not reader.at_eof():
                            writer.write(b"stop")
                            await writer.drain()
                            try:
                                async with asyncio.timeout(3):
                                    await asyncio.shield(monitor)
                            except TimeoutError:
                                pass
        except RuntimeError as e:       # no turn, and why: the helper prints it
            say(str(e))
        except (TimeoutError, ValueError, OSError):
            pass
        finally:
            if monitor:
                monitor.cancel()
            writer.close()
            clients.discard(task)

    try:
        server = await asyncio.start_server(serve, "127.0.0.1", 0, limit=256)
    except OSError:
        # An unavailable local listener must not stop unrelated engineering work.
        yield
        return
    env["WF_GPU_TURN"] = f"{server.sockets[0].getsockname()[1]} {token}"
    env["WF_GPU_HELPER"] = str(Path(__file__).with_name("gpu_command.py"))
    try:
        yield
    finally:
        server.close()
        for client in list(clients):
            if not client.cancelling():
                client.cancel()
        if clients:
            await asyncio.gather(*clients, return_exceptions=True)
        await server.wait_closed()
