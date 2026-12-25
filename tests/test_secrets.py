"""Keys must never leak: not into agent-run commands, files, logs, saved state, or git."""
import json
import subprocess
import sys
from pathlib import Path

from conftest import make_cfg, run, wait_for

from workforce import secrets
from workforce.org import Org
from workforce.tools import workspace

FAKE = "sk-ant-api03-" + "Zz9" * 12   # built at runtime; not a real key


def test_agents_cannot_see_or_write_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE)
    monkeypatch.setenv("MY_SERVICE_TOKEN", "tok_" + "q" * 20)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    secrets.forget_cache()

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="W", specialty="", parent_id=ceo.id, by="human")
        rt = org.runtimes[w.id]
        out = await workspace.run_command(rt, {"command": "env"})
        assert FAKE not in out and "ANTHROPIC_API_KEY" not in out and "MY_SERVICE_TOKEN" not in out
        out = await workspace.write_file(rt, {"path": "notes.txt", "content": f"key={FAKE}"})
        assert "redacted" in out and FAKE not in (org.root / "notes.txt").read_text()
        org.log(w, "tool", f"echo {FAKE}")
        assert FAKE not in w.log[-1].text
        org.record_lesson(w.id, "x", f"the key is {FAKE}")
        org.save_state()
        assert FAKE not in (org.root / ".workforce" / "state.json").read_text()
        assert FAKE not in (org.root / ".workforce" / "events-recent.jsonl").read_text()
        assert FAKE not in (org.root / "PLAYBOOK.md").read_text()
        await org.stop()
    run(go())


def test_redact_catches_known_formats_without_env():
    secrets.forget_cache()
    gh = "ghp_" + "A1" * 18
    text = f"use {gh} and sk-ant-" + "x" * 30
    red = secrets.redact(text)
    assert gh not in red and "sk-ant-xxxx" not in red and red.count("[REDACTED]") == 2


def test_repo_scan_is_clean():
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run([sys.executable, "scripts/check_secrets.py", "--all"], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_gitignore_blocks_secret_files():
    root = Path(__file__).resolve().parent.parent
    for f in ("config.yaml", ".env", "secrets.env", "deploy.pem", "workspaces/x/.workforce/state.json"):
        r = subprocess.run(["git", "check-ignore", "-q", f], cwd=root)
        assert r.returncode == 0, f"{f} is not gitignored"


def test_ordinary_env_values_are_not_treated_as_secrets():
    # Git sets GIT_AUTHOR_NAME for hooks; "AUTHOR" must not count as an auth secret,
    # and a *_FILE variable holds a path, not a key.
    from workforce.secrets import secret_env_names
    env = {
        "GIT_AUTHOR_NAME": "Workforce",
        "GIT_COMMITTER_EMAIL": "someone@example.com",
        "SESSION_TOKEN_FILE": "/run/secrets/session-token-path",
        "MY_SERVICE_TOKEN": "Workforce",          # a plain word is not a token
        "DB_PASSWORD": "hunter2-Lab-77",
        "OTHER_AUTH_TOKEN": "x" * 24,
    }
    names = secret_env_names(env)
    assert "DB_PASSWORD" in names and "OTHER_AUTH_TOKEN" in names
    assert not names & {"GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL", "SESSION_TOKEN_FILE", "MY_SERVICE_TOKEN"}


def test_redact_looks_for_whole_keys_only():
    from workforce.secrets import redact
    tail = "Ab3" * 14
    for start in ("sk-", "sk-proj-", "ghp_", "github_pat_", "hf_", "xoxb-"):
        assert redact(f"key: {start}{tail}.") == "key: [REDACTED]."
        assert redact(f"ta{start}{tail}") == f"ta{start}{tail}", "part of a longer word is not a key"
    assert redact("AKIA" + "A1" * 8) == redact("AIza" + "b2" * 17 + "c") == "[REDACTED]"
