import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workforce.config import load_config  # noqa: E402
from workforce.org import Org  # noqa: E402


def make_cfg(tmp_path, mock=True, **mock_over):
    m = {"think_min_s": 0.005, "think_max_s": 0.02, "hang_chance": 0, "hang_first_n": 0, "stuck_after_s": 1.0}
    m.update(mock_over)
    cfg = load_config(path=str(tmp_path / "none.yaml"), mock=mock,
                      overrides={"workspace_root": str(tmp_path / "ws"), "mock": m})
    cfg["limits"]["stuck_after_s"] = m["stuck_after_s"]
    cfg["auto_setup_agents"] = False          # tests never start Ollama or set up real agents
    cfg["ollama"]["autostart"] = False
    return cfg


async def wait_for(cond, timeout=20.0, step=0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        await asyncio.sleep(step)
    return False


def run(coro):
    return asyncio.run(coro)
