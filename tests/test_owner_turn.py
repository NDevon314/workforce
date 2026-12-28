"""Leaders put work that waits for the boss on a card, and don't re-check work nobody can run."""
import pytest

from conftest import make_cfg, run
from workforce import plans, prompts
from workforce.compute import Host
from workforce.models import Agent, LogEntry, Task
from workforce.org import Org, OrgError


def test_leaders_are_told(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        boss = org.top_leaders()[0]
        text = " ".join(prompts.leader_system(org, boss).split())
        assert "Answer Done when you have" in text and "never send a second one" in text
        assert "one check by a second person and one round of fixes" in text and "with a separate_reason, only when" in text
        await org.stop()
    run(go())


def test_a_plan_reaches_the_boss_whole_or_goes_back(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        boss = org.top_leaders()[0]
        d = org.directive("Open a kite shop", to_id=boss.id)
        d.plan_state, d.plan_first = "needed", True
        steps = [f"Designer {n}: " + "draws a kite and shows it, " * 9 + "THE END." for n in range(8)]
        risks, cost = "The wind may drop. " * 25 + "LAST RISK.", "Two hours of drawing. " * 15 + "LAST COST."
        q = plans.submit(org, boss.id, d.id, steps=steps, risks=risks, cost_estimate=cost)
        assert all(s in q.text for s in (*steps, risks, cost)) and d.plan["steps"] == steps
        d.plan_state = "approved"
        assert "THE END." in plans.directive_note(org, d)
        d.plan_state = "changes"
        with pytest.raises(OrgError, match="Step 2 is too long.*Shorten it"):
            plans.submit(org, boss.id, d.id, steps=[steps[0], "x " * 400, steps[1]])
        assert q.status == "open"          # the card the boss has stays until a new one can replace it
        await org.stop()
    run(go())


def test_leaders_know_what_a_gpt_engineer_cannot_reach(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tiers"]["mine"] = {"provider": "codex_agent", "model": "x", "label": "Mine", "use_for": "My own words."}
        org = Org(cfg)
        await org.start(load=False)
        mine, coder = prompts.tier_table(org, ["mine", "coder"]).splitlines()
        assert "My own words." in mine and "Route downloads" in mine and "Route downloads" not in coder
        await org.stop()
    run(go())


def test_an_engineer_knows_comfyui_may_still_be_opening(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        a = org.hire(kind="worker", tier="coder", title="Music Engineer", specialty="x", parent_id=org.top_leaders()[0].id, by="human")
        t = Task(id="t1", title="x", instructions="y", assigned_by=a.parent_id, assignee_id=a.id)
        pool = org.compute
        pool.hosts = [Host("main", "http://127.0.0.1:1", "comfyui")]

        def told():
            return "ComfyUI may still be opening" in prompts.claude_code_prompt(org, a, t, [])
        assert not told()                      # nothing starts it here, so waiting wouldn't help
        pool.autostart, cfg["comfyui"]["autostart"] = (lambda kind: None), True
        assert told()
        assert "still be opening" not in prompts.claude_code_prompt(org, a, t, [], sandboxed=True)   # it can never reach it
        pool.hosts[0].url = "http://192.0.2.7:8188"
        assert not told()                      # another computer's: Workforce doesn't start that one
        pool.hosts[0].url = "http://127.0.0.1:1"
        cfg["comfyui"]["autostart"] = False
        assert not told()
        cfg["comfyui"]["autostart"] = True
        pool.hosts[0].up = True
        assert not told()
        pool.hosts[0].up, pool.started = False, pool.started - pool.WAKE_S - 1
        assert not told()                      # long after the start it's simply down
        await org.stop()
    run(go())


def test_an_engineer_is_not_stuck_while_a_long_command_runs():
    def limit(tier, activity="", log=()):
        return Org.quiet_limit(Agent("a", "A", "worker", "Engineer", "coder", "claude_code", "x", activity=activity, log=log), tier, 180)
    code = {"provider": "claude_code"}
    assert limit({"provider": "anthropic"}) == 180 and limit(code) == 900
    assert limit(code, "WAITING FOR: the long render") == limit(code, "**WAITING FOR: the long render") == 3 * 3600
    began = [LogEntry(1, "tool", "Command running in background with ID: b1."), LogEntry(2, "thought", "The files come slowly, so I'll check them later.")]
    assert limit(code, "The files come slowly", began) == 3 * 3600
    assert limit({**code, "stuck_after_s": 60}, "WAITING FOR: x") == 60       # the owner's own setting wins


def test_a_dismissed_approval_is_no_reason_to_keep_a_request_open(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        d = org.directive("Make a list of kite shops", to_id=org.top_leaders()[0].id)
        note = org.stall_note(org.top_leaders()[0], d)
        assert "dismissed that card, close it" in note and "closing isn't approval" in note
        await org.stop()
    run(go())


def test_a_gpt_engineer_who_cannot_reach_comfyui_is_not_retried_on_another(tmp_path):
    from workforce import recovery

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        a = Agent("a", "Ida", "worker", "Artist", "gpt_coder", "codex_agent", "x")
        t = Task("t", "Kite pictures", "Draw kites. " * 300, "a", "human")
        said = "FAILED: Local ComfyUI is unreachable at 127.0.0.1:8188."
        d = recovery.classify(org, t, a, said)
        assert (d.kind, d.action) == ("no_access", "escalate") and "even when those are running" in d.why
        assert recovery.classify(org, t, a, "FAILED: the colours are wrong").kind == "too_hard"
        for wall in ("Unable to connect to 127.0.0.1:8188", "The sandbox prevents access to ComfyUI", "ComfyUI isn't running",
                     "Couldn't reach the local ComfyUI server", "Port 8188 refused the connection", "Ollama was not reachable",
                     "Connection refused at 127.0.0.1:8188", "ComfyUI is not responding"):
            assert recovery._WALL.search(wall), wall
        for other in ("The ghost sprite is unavailable", "server.py failed because the test fixture was unavailable",
                      "ComfyUI exported the image but the font was unavailable", "I can't reach the target frame rate",
                      "The network game blocked the second player", "The kite host was offline in level 2",
                      "ComfyUI is running. Wrong input dimensions.", "Ollama is reachable but the model is missing.",
                      "ComfyUI is responding. File not found."):
            assert not recovery._WALL.search(other), other
        assert recovery.stronger_tier(org.cfg, "gpt_senior") != "gpt_coder", "it would lose ComfyUI and the internet"
        a.tier = "gpt_senior"
        assert recovery.classify(org, t, a, said).kind != "no_access"
        text = prompts.claude_code_prompt(org, a, t, [], sandboxed=True)
        assert "never report them as closed" in text and "never report them as closed" not in prompts.claude_code_prompt(org, a, t, [])
        await org.stop()
    run(go())


def test_nobody_asks_the_boss_to_open_comfyui_after_a_restart(tmp_path):
    from workforce import resume
    from workforce.tools import media

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["comfyui"]["autostart"] = True
        org = Org(cfg)
        await org.start(load=False)
        pool, a = org.compute, org.top_leaders()[0]
        pool.hosts = [Host("main", "http://127.0.0.1:1", "comfyui")]
        assert "Don't ask the boss to open it" in resume.opening(org)
        pool.autostart = lambda kind: None
        look = next(t.handler for t in media.COMFY_TOOLS if t.name == "list_image_models")
        assert "still opening it" in await look(org.runtimes[a.id], {})
        pool.started -= 600
        assert "Is ComfyUI running?" in await look(org.runtimes[a.id], {})
        cfg["comfyui"]["autostart"] = False
        assert resume.opening(org) == ""
        table = prompts.tier_table(org, ["senior", "coder"]).split("\n")
        assert "Can't look at pictures" in table[0] and "only ones saved inside the business's folder" in table[1]
        await org.stop()
    run(go())
