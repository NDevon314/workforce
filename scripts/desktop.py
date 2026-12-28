"""Windowless entry point. Capture startup errors even when Workforce itself cannot be imported."""
import ctypes
from pathlib import Path
import sys
import traceback


def main():
    log = Path.home() / ".workforce" / "logs" / "desktop.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size > 4_000_000:
            try:
                log.replace(log.with_suffix(".previous.log"))
            except OSError:
                pass  # another copy may have it open
        sys.stdout = sys.stderr = log.open("a", encoding="utf-8", buffering=1)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from workforce.__main__ import main as run
        try:
            run()
        except SystemExit as exc:      # running.NotClosed: the owner may go on, on purpose
            why = getattr(exc, "why", None)
            ask = 0x4 | 0x30 | 0x100   # Yes and No, a warning, No chosen
            if not why:
                raise
            if ctypes.windll.user32.MessageBoxW(None, f"{why}\n\nContinue anyway?", "Workforce", ask) != 6:
                return  # Declining to open is a normal exit.
            sys.argv.append("--open-anyway")
            run()
    except BaseException as exc:
        if isinstance(exc, SystemExit) and not exc.code:
            return
        if sys.stderr:
            traceback.print_exc()
        # Keep the full recovery instructions and folder path for expected startup stops.
        detail = exc.code if isinstance(exc, SystemExit) and isinstance(exc.code, str) else str(exc)[:300]
        message = f"Workforce couldn't open.\n\n{detail}\n\nLog: {log}"
        ctypes.windll.user32.MessageBoxW(None, message, "Workforce", 0x10)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
