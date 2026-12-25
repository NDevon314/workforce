"""Optional: build a single-file Workforce executable with PyInstaller.

    pip install -e '.[desktop,build]'
    python scripts/build_exe.py            # -> dist/Workforce(.exe)

The executable bundles the dashboard and workflow templates. Your config.yaml, workspace and saved state stay
next to wherever you run it from; secrets stay in ~/.workforce/. Ollama, ComfyUI, Claude Code, OpenClaw and
Hermes are separate programs and are not bundled.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The bundle unpacks to a temp folder, so keep the workspace and config.yaml in ~/Workforce instead.
ENTRY = """import sys
from pathlib import Path
from workforce.__main__ import main
home = Path.home() / "Workforce"
home.mkdir(exist_ok=True)
args = sys.argv[1:]
if "--config" not in args:
    args += ["--config", str(home / "config.yaml")]
if "--workspace" not in args:
    args += ["--workspace", str(home / "company")]
if "--app" not in args and "--host" not in args and "--port" not in args:
    args.append("--app")
sys.argv = [sys.argv[0], *args]
main()
"""


def main() -> None:
    try:
        import PyInstaller.__main__ as pyi
    except ImportError:
        sys.exit("PyInstaller isn't installed: pip install -e '.[build]'")
    sep = os.pathsep
    entry = ROOT / "scripts" / "_entry.py"
    entry.write_text(ENTRY)
    pyi.run([
        str(entry), "--name", "Workforce", "--onefile", "--windowed", "--noconfirm",
        "--add-data", f"{ROOT / 'static'}{sep}static",
        "--add-data", f"{ROOT / 'workforce' / 'workflows'}{sep}workforce/workflows",
        "--add-data", f"{ROOT / 'config.example.yaml'}{sep}.",
        "--add-data", f"{ROOT / 'CHANGELOG.md'}{sep}.",
        "--collect-submodules", "uvicorn", "--collect-submodules", "workforce",
        "--distpath", str(ROOT / "dist"), "--workpath", str(ROOT / "build"), "--specpath", str(ROOT / "build"),
    ])
    print(f"Built: {ROOT / 'dist'}")


if __name__ == "__main__":
    main()
