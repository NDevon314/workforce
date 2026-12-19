"""Runs the dashboard's own Node tests (tests/*.test.cjs) with the rest of the suite."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILES = sorted((ROOT / "tests").glob("*.test.cjs"))


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node.js")
@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_dashboard_js(path):
    r = subprocess.run(["node", "--test", str(path)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_there_are_some():
    assert FILES
