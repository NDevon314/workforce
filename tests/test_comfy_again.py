"""A ComfyUI that stopped is opened again for waiting work, and never twice. Nothing real is started."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import make_cfg, run
from fastapi.testclient import TestClient

from workforce import compute, discover, setup_api
from workforce.compute import ComputePool
from workforce.server import create_app


def test_closed_for_a_while_with_work_waiting_it_is_started_once(tmp_path, monkeypatch):
    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["comfyui"]["autostart"] = True
        pool = ComputePool(cfg)
        started, waiting = [], [False]

        async def autostart(kind):
            started.append(kind)
            return ""
        pool.autostart, pool.work_waiting = autostart, lambda: waiting[0]
        comfy = next(h for h in pool.hosts if h.kind == "comfyui")
        await pool.revive_comfyui()
        assert not pool.comfy_down_since, "not looked at yet is not closed"
        comfy.up = False
        await pool.revive_comfyui()
        pool.comfy_down_since -= compute.COMFY_DOWN_S
        await pool.revive_comfyui()
        assert not started, "nobody waits"
        waiting[0] = True
        pool.reserve(5)
        await pool.revive_comfyui()
        assert not started, "the card is reserved"
        pool.reserve(0)
        await pool.revive_comfyui()
        await pool.revive_comfyui()
        assert started == ["comfyui"]
        comfy.up = True
        await pool.revive_comfyui()
        assert not pool.comfy_down_since
    run(go())


@pytest.fixture(autouse=True)
def nothing_opened_yet(monkeypatch):
    monkeypatch.setattr(discover, "_OPENED", {})


@pytest.mark.parametrize("seen", [True, False])
def test_one_that_is_still_opening_is_not_started_again(monkeypatch, seen):
    """Also when its launcher has returned and its Python isn't in the list yet."""
    launched = []
    running = lambda: [(1, "python main.py")] * len(launched) if seen else [(2, "python -m workforce")]
    monkeypatch.setattr(discover, "_python_procs", running)
    monkeypatch.setattr(discover, "_is_comfy", lambda line, port: "main.py" in line)
    monkeypatch.setattr(discover, "comfy_autostart_plan", lambda port: {"label": "ComfyUI"})

    def start(plan, hidden):
        launched.append(plan)
        return plan["label"]
    monkeypatch.setattr(discover, "start_comfy", start)
    with ThreadPoolExecutor(3) as pool:
        said = sorted(pool.map(discover.open_comfy, [8188] * 3))
    assert said == ["", "", "ComfyUI"] and len(launched) == 1
    if not seen:
        discover._OPENED[8188] -= discover.OPENING_S
        assert discover.open_comfy(8188) == "ComfyUI", "it never came: tried again later"


def test_a_start_that_failed_may_be_tried_at_once(monkeypatch):
    monkeypatch.setattr(discover, "_python_procs", lambda: [(2, "python -m workforce")])
    monkeypatch.setattr(discover, "comfy_autostart_plan", lambda port: {"label": "ComfyUI"})

    def fails(plan, hidden):
        raise OSError("not there")
    monkeypatch.setattr(discover, "start_comfy", fails)
    with pytest.raises(OSError):
        discover.open_comfy(8188)
    monkeypatch.setattr(discover, "start_comfy", lambda plan, hidden: "ComfyUI")
    assert discover.open_comfy(8188) == "ComfyUI"


def test_nothing_is_started_when_the_programs_cant_be_listed(monkeypatch):
    def slow(*a, **k):
        raise discover.subprocess.TimeoutExpired("powershell", 30)
    monkeypatch.setattr(discover.subprocess, "run", slow)
    monkeypatch.setattr(discover, "start_comfy", lambda *a, **k: 1 / 0)
    assert discover._python_procs() is None and discover._python_cmdlines() == []
    assert discover.open_comfy(8188) == ""


def test_the_start_button_uses_the_last_known_start_when_no_install_is_found(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, mock=False)
    cfg["comfyui"]["autostart"] = cfg["ollama"]["autostart"] = cfg["auto_setup_agents"] = False
    monkeypatch.setattr(discover, "find_comfy_installs", lambda: [])
    said = ["ComfyUI", "", None]
    monkeypatch.setattr(discover, "open_comfy", lambda port, closing: said.pop(0))
    monkeypatch.setattr(setup_api, "_listening", lambda host, port: False)
    with TestClient(create_app(cfg)) as c:
        press = lambda: c.post("/api/setup/start", json={"what": "comfyui"})
        assert "Starting ComfyUI" in press().json()["message"]
        assert "already" in press().json()["message"]
        assert press().status_code == 404
