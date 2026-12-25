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
        run()
    except BaseException as exc:
        if isinstance(exc, SystemExit) and not exc.code:
            return
        if sys.stderr:
            traceback.print_exc()
        message = f"Workforce couldn't open.\n\n{str(exc)[:300]}\n\nLog: {log}"
        ctypes.windll.user32.MessageBoxW(None, message, "Workforce", 0x10)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
