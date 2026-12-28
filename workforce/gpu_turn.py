"""Task-scoped coordination for CLI GPU commands. The server never receives or executes a command."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import time


HELP = ("For a command needing a local GPU turn, start the helper with Bash run_in_background=true and read its "
        "output. Run Python with the script path in the WF_GPU_HELPER environment variable, then 15, then the program "
        "and arguments. Use 1-60 minutes. Keep the program under the helper in the foreground. The wait for a turn "
        "doesn't use those minutes. Never ask the owner to pause another business for this.")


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
            if len(line) != 2 or not secrets.compare_digest(line[0], token):
                return
            minutes = int(line[1])
            if not 1 <= minutes <= 60:
                return
            worked = {}

            async def disconnect():
                try:
                    while line := await reader.readline():
                        if line.startswith(b"cpu "):
                            worked["s"] = float(line[4:])
                except (OSError, ValueError):       # killed, not closed: Windows resets the connection, and the turn must end all the same
                    pass
                if not task.cancelling():
                    task.cancel()
            monitor = asyncio.create_task(disconnect())
            async with asyncio.timeout(7200) as waiting:
                async with rt.org.compute.command_turn(rt.agent.name, show_status, tell) as use:
                    waiting.reschedule(None)
                    use.cpu = lambda: worked.get("s")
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
        except (TimeoutError, ValueError, RuntimeError, OSError):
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
