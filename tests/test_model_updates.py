"""New model versions: read from public lists, recommended per role, switched only by the owner."""
import json

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import make_cfg, run
from workforce import model_picker
from workforce import model_updates as mu
from workforce.config import DEFAULTS, load_config
from workforce.server import create_app

PAGE = """
| Feature | A | B | C |
| Claude API ID | `claude-opus-5-9` | `claude-sonnet-5-6` | `claude-haiku-5-5` |
| Claude API alias | `claude-opus-9-9` | x | y |
| [Claude Opus 5.9](https://example.com) | 1M tokens | 128K tokens | $4 / MTok | $20 / MTok |
| [Claude Opus 5.5](https://example.com) | 1M tokens | 128K tokens | $4 / MTok | $20 / MTok |
"""
GPT = {"models": [{"slug": "gpt-7-luna", "visibility": "list"}, {"slug": "gpt-8-luna", "visibility": "hide"},
                  {"slug": "gpt-6-luna", "visibility": "list"},
                  {"slug": "gpt-6.1-terra", "visibility": "hide", "upgrade": {"model": "gpt-7-sol"}},
                  {"slug": "gpt-7-sol", "visibility": "list"}, {"slug": "<b>", "visibility": "list"}, 7]}


@pytest.fixture(autouse=True)
def _lineup(monkeypatch):
    monkeypatch.setattr(model_picker, "CLAUDE", dict(model_picker.CLAUDE))


def seen():
    return {"at": 1.0, "claude": mu.read_claude_page(PAGE), "prices": mu.prices(PAGE), "gpt": mu.read_gpt_list(GPT),
            "programs": {"codex": {"have": "0.9.1", "latest": "0.10.0"}, "hermes": {"have": "", "latest": "2.0"}}}


@pytest.fixture
def app(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    cfg.update(mock_mode=False, config_path=str(tmp_path / "config.yaml"))
    cfg["tiers"]["executive"].update(provider="anthropic", model="claude-opus-5-5")
    tried = []

    async def look(cfg):
        return seen()

    async def tries(org, tc, model):
        tried.append(model)
    monkeypatch.setattr(mu, "look", look)
    monkeypatch.setattr(mu, "_try", tries)
    a = create_app(cfg)
    a.state.tried, a.state.tries = tried, tries
    return a


def role(view, name="executive"):
    return next(r for r in view["roles"] if r["role"] == name)


def test_versions_and_lists():
    assert mu.newer("claude-opus-5-10", "claude-opus-5-9") and mu.newer("gpt-6.3-astra", "gpt-6-astra")
    assert not mu.newer("claude-opus-6", "claude-sonnet-5-5") and not mu.newer("claude-opus-6", "opus")
    assert list(mu.read_claude_page(PAGE)) == ["claude-opus-5-9", "claude-sonnet-5-6", "claude-haiku-5-5"]
    assert mu.read_claude_page("<html>moved</html>") == {} and mu.read_gpt_list(["x"]) == {}
    s = seen()
    assert mu._target("gpt-6-luna", "codex", s) == "gpt-7-luna"          # not the hidden one
    assert mu._target("gpt-6.1-terra", "codex", s) == "gpt-7-sol"        # retiring: where it moves to
    assert [(p["name"], p["new"]) for p in mu.programs(s)] == [("Codex", True), ("Hermes", False)]


def test_notice_switch_and_back(app, tmp_path):
    with TestClient(app) as c:
        org, url = app.state.org, "/api/model-updates"
        r = role(c.post(url + "/check").json())
        assert r["state"] == "new" and r["to"] == "claude-opus-5-9" and "same price" in r["why"] and r["staff"] == 1
        assert org.cfg["tiers"]["executive"]["model"] == "claude-opus-5-5"          # nothing switches by itself
        c.post(url + "/check")
        notes = [n for n in c.get("/api/notifications").json()["items"] if n["kind"] == "models"]
        assert len([n for n in notes if n["target"] == "executive"]) == 1 and "Claude Opus 5.9" in notes[-1]["text"]

        assert c.post(url + "/switch", json={"role": "executive", "model": "claude-opus-99"}).status_code == 400
        r = role(c.post(url + "/switch", json={"role": "executive", "model": "claude-opus-5-9"}).json())
        a = org.top_leaders()[0]
        assert app.state.tried == ["claude-opus-5-9"] and r["back"] == "Claude Opus 5.5" and r["state"] == "current"
        assert org.runtimes[a.id].provider_for("executive").model == "claude-opus-5-9" and r["now"] == "Claude Opus 5.9"

        # it survives a restart, until config.yaml names another model
        saved = {"tiers": {"executive": {"model": "claude-opus-5-5"}}}
        mu.load_choices(saved, tmp_path / mu.FILE)
        assert saved["tiers"]["executive"]["model"] == "claude-opus-5-9"
        edited = {"tiers": {"executive": {"model": "claude-fable-5-2"}}}
        mu.load_choices(edited, tmp_path / mu.FILE)
        assert edited["tiers"]["executive"]["model"] == "claude-fable-5-2"

        r = role(c.post(url + "/back", json={"role": "executive", "model": r["back_to"]}).json())
        assert r["now"] == "Claude Opus 5.5" and r["not_now"] and not r["back"]
        assert yaml.safe_load((tmp_path / mu.FILE).read_text())["roles"] == {}
        assert [json.loads(x)["detail"]["after"] for x in (org.meta / "audit.jsonl").read_text().splitlines()
                if '"model"' in x and "role" in x] == ["claude-opus-5-9", "claude-opus-5-5"]


def test_a_model_that_does_not_work_changes_nothing(app, monkeypatch):
    async def fails(org, tc, model):
        raise mu.Refused("no access")
    monkeypatch.setattr(mu, "_try", fails)
    with TestClient(app) as c:
        c.post("/api/model-updates/check")
        got = c.post("/api/model-updates/switch", json={"role": "executive", "model": "claude-opus-5-9"})
        assert got.status_code == 400 and got.json()["detail"] == "no access"
        assert app.state.org.cfg["tiers"]["executive"]["model"] == "claude-opus-5-5"


def test_an_old_page_or_a_file_that_cannot_be_saved_changes_nothing(app, monkeypatch):
    with TestClient(app) as c:
        url, tiers = "/api/model-updates", app.state.org.cfg["tiers"]
        c.post(url + "/check")
        assert c.post(url + "/not-now", json={"role": "executive", "model": "claude-opus-5-8"}).status_code == 400

        def full(*a):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(mu, "_write", full)
        got = c.post(url + "/switch", json={"role": "executive", "model": "claude-opus-5-9"})
        assert got.status_code == 400 and "nothing changed" in got.json()["detail"]
        assert tiers["executive"]["model"] == "claude-opus-5-5" and not role(c.get(url).json())["back"]
        monkeypatch.undo()
        monkeypatch.setattr(mu, "_try", app.state.tries)
        c.post(url + "/switch", json={"role": "executive", "model": "claude-opus-5-9"})
        assert c.post(url + "/back", json={"role": "executive", "model": "claude-opus-5-4"}).status_code == 400
        assert tiers["executive"]["model"] == "claude-opus-5-9"


def test_not_now_and_a_list_that_cannot_be_read(app, monkeypatch):
    with TestClient(app) as c:
        url = "/api/model-updates"
        c.post(url + "/check")
        assert role(c.post(url + "/not-now", json={"role": "executive", "model": "claude-opus-5-9"}).json())["not_now"]

        async def nothing(cfg):
            return {"at": 2.0, "claude": {}, "prices": {}, "gpt": {}, "programs": {}}
        monkeypatch.setattr(mu, "look", nothing)
        assert role(c.post(url + "/check").json())["to"] == "claude-opus-5-9"       # the last list still counts
        app.state.updates.seen = {}
        assert role(c.post(url + "/check").json())["state"] == "unchecked"          # and nothing is claimed without one


LIBRARY = """<ul><li class="x"><a href="/library/{n}"><span title="Updated {d}">4d</span><p class="y">Good &amp; <b>quick</b> agent</p>
<span title="1,234 downloads">1K</span></a></li><li><a href="/library/cloudy"><span title="Updated {d}">1d</span></a></li></ul>"""
TAGS = "<a>newbie:latest</a> 9.1GB 128K <a>newbie:12b</a> <span>9.1GB</span> 128K <a>newbie:70b</a> 40GB <a>newbie:1b</a> 800MB"


def test_local_models_are_offered_only_when_they_fit():
    page = LIBRARY.format(n="newbie", d="December 19, 2026")
    assert [(m["name"], m["what"], m["pulls"]) for m in mu.read_ollama_list(page)] == [("newbie", "Good & quick agent", 1234)]
    sizes = mu.read_ollama_sizes(TAGS, "newbie")
    assert sizes["70b"] == 40 and sizes["1b"] == 0.8
    card = 16 * mu.local_models.GIB
    assert mu.best_size(sizes, card) == ("12b", 9.1) and mu.best_size(sizes, 8 * mu.local_models.GIB) is None
    assert not mu.fits(14, card) and not mu.fits(5, None)                 # no room left for the conversation; no card known
    assert mu.read_ollama_list("<html>new design</html>") == [] and mu.read_ollama_sizes("", "newbie") == {}


def test_a_local_role_moves_to_a_model_that_fits_and_did_well(app, tmp_path, monkeypatch):
    s = {**seen(), "card": 16 * mu.local_models.GIB, "sizes": {"qwen2.5:32b": 20.0},
         "local": [{"model": "newbie:12b", "gb": 9.1, "what": "", "updated": 1.0, "pulls": 1}]}

    async def look(cfg):
        return s
    monkeypatch.setattr(mu, "look", look)
    with TestClient(app) as c:
        org, url = app.state.org, "/api/model-updates"
        tc = org.cfg["tiers"]["local_lead"]
        tc.update(model="qwen2.5-coder:14b", wanted_model="qwen2.5:32b")       # a stand-in runs for it
        host = next(h for h in org.compute.hosts if h.kind == "ollama")
        host.models = ["qwen2.5-coder:14b", "gemma4:12b"]
        r = role(c.post(url + "/check").json(), "local_lead")
        assert r["to"] == "gemma4:12b" and "needs about 21 GB" in r["why"] and "has 16 GB" in r["why"]
        assert "made up" in role(c.get(url).json(), "local")["why"]             # fits, but did badly in the test
        r = role(c.post(url + "/switch", json={"role": "local_lead", "model": "gemma4:12b"}).json(), "local_lead")
        assert tc["model"] == "gemma4:12b" and "wanted_model" not in tc and r["state"] == "current"
        again = {"tiers": {"local_lead": {"provider": "ollama", "model": "qwen2.5:32b"}}}
        mu.load_choices(again, tmp_path / mu.FILE)
        assert again["tiers"]["local_lead"]["model"] == "gemma4:12b"
        assert c.get(url).json()["card_gb"] == 16 and c.get(url).json()["local"][0]["have"] is False
        home, host.url = host.url, "http://192.168.1.50:11434"                  # another machine: its card isn't known
        assert not c.get(url).json()["local"] and c.get(url).json()["card_gb"] is None
        host.url = home
        host.models = ["llama3.1:8b"]
        tc["model"] = "qwen2.5:32b"
        assert role(c.get(url).json(), "local_lead")["state"] == "unchecked"    # nothing good is installed: no Switch


def test_setup_lists_only_local_models_that_fit():
    from workforce.setup_api import local_picks, too_big
    assert [m["model"] for m in local_picks({"gemma4:12b"}, 16)][0] == "gemma4:12b"
    assert [m["model"] for m in local_picks(set(), 8)] == ["qwen3.5:4b"]
    assert too_big("qwen2.5:32b", 16)["card"] == 16 and not too_big("gemma4:12b", 16) and not too_big("qwen2.5:32b", None)


def test_one_look_reads_every_list_and_survives_a_dead_site(monkeypatch):
    async def get(client, url):
        if "npmjs" in url:
            raise OSError("down")
        return PAGE if url == mu.CLAUDE_PAGE else '{"tag_name": "v2.1.0"}'
    monkeypatch.setattr(mu, "_get", get)
    monkeypatch.setattr(mu, "_codex_list", dict)
    monkeypatch.setattr(mu.local_models, "card_memory", lambda: 16 * mu.local_models.GIB)
    monkeypatch.setattr(mu, "_installed", lambda cfg: {"codex": "x", "hermes": "y"})
    monkeypatch.setattr(mu, "_version", lambda path: "1.0")
    s = run(mu.look({"tiers": {}}))
    assert "claude-opus-5-9" in s["claude"] and s["programs"] == {"codex": {"have": "1.0", "latest": ""},
                                                                  "hermes": {"have": "1.0", "latest": "2.1.0"}}


def test_earlier_personal_choice_stays_and_new_versions_are_offered(app):
    with TestClient(app) as c:
        org = app.state.org
        a = org.top_leaders()[0]
        a.model_choice = "executive:claude-opus-5-5"
        c.post("/api/model-updates/check")
        assert org.runtimes[a.id].provider_for("executive").model == "claude-opus-5-5"
        assert role(c.get("/api/model-updates").json())["own_choice"] == 1
        org.claude_via = "login"
        picks = {p["label"]: p["selected"] for p in org.model_options(a.id)["choices"]}
        assert picks["Claude Opus 5.5"] and "Claude Opus 5.9" in picks and "Claude Opus 5.6" not in picks


def test_config_loads_a_saved_switch(tmp_path):
    tiers = {**DEFAULTS["tiers"], "executive": {"provider": "anthropic", "model": "claude-opus-5-5"}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"tiers": tiers}))
    (tmp_path / mu.FILE).write_text("roles: {executive: {model: claude-opus-5-6, before: claude-opus-5-5, config: claude-opus-5-5}}")
    assert load_config(str(tmp_path / "config.yaml"))["tiers"]["executive"]["model"] == "claude-opus-5-6"
    (tmp_path / mu.FILE).write_text("roles: [broken")
    assert load_config(str(tmp_path / "config.yaml"))["tiers"]["executive"]["model"] == "claude-opus-5-5"
