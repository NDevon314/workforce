"""What a GPT engineer can't reach from its sandbox, Workforce does for it (gpt_tools.py), and any ComfyUI workflow (run_workflow)."""
import asyncio
import json

import httpx
import pytest

from conftest import fake_program, run, wait_for
from test_codex_agent import _assign, _finish, _org, codex  # noqa: F401
from test_local import _image_rt

from workforce import gpt_tools, prompts
from workforce.tools import media
from workforce.tools.base import ToolError

# Does what Codex does with a tool server: finds it on its command line, and calls it with the key from its environment.
CALLS_A_TOOL = r'''#!/usr/bin/env python3
import json, os, re, sys, urllib.request
if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)
sys.stdin.buffer.read()
args = " ".join(sys.argv[1:])
url = re.search(r'mcp_servers\.workforce\.url="([^"]+)"', args).group(1)
key = os.environ[re.search(r'bearer_token_env_var="([^"]+)"', args).group(1)]
assert key not in args
def call(method, **params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    r = urllib.request.Request(url, body, {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(r, timeout=20).read())
def say(**ev):
    print(json.dumps(ev), flush=True)
say(type="thread.started", thread_id="11111111-1111-4111-8111-111111111111")
call("initialize", protocolVersion="2025-06-18")
names = [t["name"] for t in call("tools/list")["result"]["tools"]]
say(type="item.started", item={"id": "1", "type": "mcp_tool_call", "server": "workforce", "tool": "list_workflows", "arguments": {}})
got = call("tools/call", name="list_workflows", arguments={})["result"]
shell = call("tools/call", name="run_command", arguments={"command": "echo hi"})
say(type="item.completed", item={"id": "2", "type": "agent_message", "text": json.dumps([names, got, shell])})
say(type="turn.completed", usage={"input_tokens": 9, "output_tokens": 5})
'''


def test_a_gpt_engineer_uses_workforces_tools_and_gets_no_shell(tmp_path, codex):  # noqa: F811
    async def go():
        org, (w,) = await _org(tmp_path, fake_program(tmp_path / "caller", CALLS_A_TOOL))
        t = _assign(org, w)
        await _finish(org, t)
        assert t.status == "done", t.result
        names, got, shell = json.loads(t.result)
        assert {"generate_image", "run_workflow", "ask_local_model"} <= set(names)
        assert not {"run_command", "write_file", "finish"} & set(names), "nothing here gets round the sandbox"
        assert "txt2img.json" in got["content"][0]["text"] and not got["isError"]
        assert "error" in shell
        assert len([e for e in w.log if e.kind == "tool" and "list_workflows" in e.text]) == 1, "logged once"
        await org.stop()
    run(go())


def test_only_with_the_key_and_a_job_ends_when_nobody_waits_for_it(tmp_path, codex):  # noqa: F811
    async def go():
        org, (w,) = await _org(tmp_path, codex[0])
        rt, state = org.runtimes[w.id], []

        async def slow(call):
            state.append("started")
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                state.append("stopped")
                raise
        rt.exec_tool = slow
        async with gpt_tools.server(rt, "Working on: x") as (settings, env):
            url = next(s for s in settings if ".url=" in s).split('"')[1]
            say = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "generate_image", "arguments": {}}}
            async with httpx.AsyncClient() as c:
                assert (await c.post(url, json=say)).status_code == 401
                assert (await c.post(url, json=say, headers={"Authorization": "Bearer x"})).status_code == 401
                assert not state
                me = {"Authorization": f"Bearer {env[gpt_tools.KEY]}"}
                assert (await c.post(url, content=b"[]", headers=me)).status_code == 400
                assert (await c.get(url, headers=me)).status_code == 405
                with pytest.raises(httpx.ReadTimeout):
                    await c.post(url, json=say, headers=me, timeout=0.5)
                assert await wait_for(lambda: state == ["started", "stopped"], timeout=5)
                last = asyncio.create_task(c.post(url, json=say, headers=me, timeout=30))
                assert await wait_for(lambda: len(state) == 3, timeout=5)
        assert state[-1] == "stopped", "the run ended"
        with pytest.raises(httpx.HTTPError):
            await last
        await org.stop()
    run(go())


def test_the_engineer_is_told_which_tools_do_it(tmp_path, codex):  # noqa: F811
    async def go():
        org, (w,) = await _org(tmp_path, codex[0])
        assert "run_workflow" in prompts.sandboxed_note(org) and "fetch_url" in prompts.sandboxed_note(org)
        org.cfg["comfyui"]["enabled"] = org.cfg["ollama"]["enabled"] = False
        assert "run_workflow" not in prompts.sandboxed_note(org)
        org.cfg.setdefault("web", {})["enabled"] = False
        assert prompts.sandboxed_note(org) == prompts.SANDBOXED
        await org.stop()
    run(go())


class Comfy:
    """Takes any workflow and makes a video and a preview."""
    def __init__(self):
        self.sent, self.uploads, self.broken = [], [], False

    def __call__(self, req):
        path = req.url.path
        if path.startswith("/object_info/"):
            kind = path.rsplit("/", 1)[1]
            info = {"AddOn": {"python_module": "custom_nodes.anything"}, "CloudVideo": {"python_module": "comfy_api_nodes.nodes_x", "api_node": True},
                    "Odd": {}, "Close": {"python_module": "nodes_of_mine"}}.get(kind, {"python_module": "comfy_extras.nodes_audio"})
            return httpx.Response(200, json={} if kind == "Missing" else {kind: info})
        if path == "/upload/image":
            name = req.content.split(b'filename="')[1].split(b'"')[0].decode()
            self.uploads.append((name, req.content))
            return httpx.Response(200, json={"name": name, "subfolder": "", "type": "input"})
        if path == "/prompt" and req.method == "POST":
            self.sent.append(json.loads(req.content)["prompt"])
            return httpx.Response(200, json={"prompt_id": "p1"})
        if path == "/history/p1":
            return httpx.Response(200, json={"p1": {"status": {"status_str": "success"}, "outputs": {
                "9": {"gifs": [{"filename": "talk.mp4", "subfolder": "a", "type": "output"}]},
                "8": {"images": [{"filename": "look.png", "subfolder": "", "type": "temp"}], "animated": [True]}}}})
        if path == "/view" and self.broken:
            return httpx.Response(500)
        if path == "/view":
            return httpx.Response(200, content=b"video of " + req.url.params["filename"].encode())
        return httpx.Response(200, json={})


@pytest.fixture
def made(tmp_path, monkeypatch):
    fake, real = Comfy(), httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake), **kw))
    monkeypatch.setattr(media, "record_from_tool", lambda *a: None)
    rt = _image_rt(tmp_path)

    def go(nodes, **args):
        (rt.org.root / "job.json").write_text(json.dumps(nodes), encoding="utf-8")
        return run(media.run_workflow(rt, {"workflow_path": "job.json", "output_folder": "out", **args}))
    return fake, rt.org.root, go


def node(kind="LoadImage", **inputs):
    return {"1": {"class_type": kind, "inputs": inputs}}


def test_any_workflow_runs_and_its_files_come_back(made):
    fake, root, go = made
    (root / "face.png").write_bytes(b"a face")
    said = go(node("WhisperTranscription", image="workspace:face.png", again=["2", 0], text="a fox... and/or a hen"))
    (name, body), = fake.uploads
    assert b"a face" in body and name.startswith("workforce-") and name.endswith(".png")
    assert fake.sent[0]["1"]["inputs"] == {"image": name, "again": ["2", 0], "text": "a fox... and/or a hen"}
    assert said == "Saved 1 file(s): out/talk.mp4" and (root / "out/talk.mp4").read_bytes() == b"video of talk.mp4"
    assert "out/talk-2.mp4" in go({"prompt": node(image="x.png")}), "nothing is overwritten"
    assert sorted(x.name for x in (root / "out").iterdir()) == ["talk-2.mp4", "talk.mp4"]


def test_other_files_in_the_folder_are_left_alone_and_a_failed_save_leaves_nothing(made, monkeypatch):
    fake, root, go = made
    (root / "out").mkdir()
    for name in ("talk.mp4", "talk.mp4.part", ".saving-x"):
        (root / "out" / name).write_text("mine")
    assert "out/talk-2.mp4" in go(node())
    fake.broken = True
    with pytest.raises(ToolError):
        go(node())
    assert sorted(x.name for x in (root / "out").iterdir()) == [".saving-x", "talk-2.mp4", "talk.mp4", "talk.mp4.part"]
    assert all((root / "out" / x).read_text() == "mine" for x in ("talk.mp4", "talk.mp4.part", ".saving-x"))


@pytest.mark.parametrize("nodes, why", [
    (node(video="D:/private/film.mp4"), "outside the workspace"), (node(video="..\\film.mp4"), "outside the workspace"),
    (node(opts={"deep": ["/etc/hosts"]}), "outside the workspace"), (node(image="workspace:../secret.png"), "secret|outside|workspace"),
    (node(image="workspace:none.png"), "doesn't exist"), (node("AddOn"), "comes from an add-on"), (node("Close"), "add-on"), (node("Odd"), "add-on"),
    (node("CloudVideo"), "paid cloud node"), (node("Missing"), "isn't installed"),
    ({"nodes": []}, "API-format"), ([], "API-format"), ({}, "API-format")])
def test_a_workflow_stays_inside_the_workspace(made, nodes, why):
    fake, root, go = made
    with pytest.raises(ToolError, match=why):
        go(nodes)
    assert not fake.sent and not fake.uploads


def test_workflow_minutes_have_a_limit(made):
    with pytest.raises(ToolError, match="1 to 60"):
        made[2](node(), minutes=90)
