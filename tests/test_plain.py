"""What the boss sees a staff member doing: plain words, never tool names, ids or code."""
import re
from types import SimpleNamespace

import pytest

from conftest import make_cfg
from workforce import plain
from workforce.tools import tools_for

ORG = SimpleNamespace(agents={"ag_1": SimpleNamespace(title="Kite Designer")}, tasks={"tk_1": SimpleNamespace(title="Draw the tail")},
                      directives={})


@pytest.mark.parametrize("name, args, line", [
    ("read_file", {"path": "docs/tech/kite-fabrics.md"}, 'Reading "kite fabrics"'),
    ("Read", {"file_path": "C:\\work\\src\\player.gd"}, "Reading player.gd"),
    ("edit", {"path": "update docs/price_list.md, add b.md"}, 'Editing "price list"'),
    ("write_file", {}, "Writing a file"),
    ("search_files", {"pattern": "ribbon", "path": "docs"}, "Searching the files"),
    ("Bash", {"command": "rm x && y", "description": "Run the tests"}, "Run the tests"),
    ("shell", {"command": "$env:KEY='x'; do-it"}, "Running a command on this computer"),
    ("mcp__workforce__send_message", {"agent_id": "ag_1", "text": "hi"}, "Writing to the Kite Designer"),
    ("cancel_task", {"task_id": "tk_1"}, "Cancelling a task: Draw the tail"),
    ("cancel_task", {"task_id": "tk_gone"}, "Cancelling a task"),
    ("assign_task", {"title": "Sew it for dr_ab12cd"}, "Giving out work: Sew it for"),
    ("server.some_new_tool", None, "Working with some new tool"),
    ("table_add_row", {"table": "orders", "fields": {"name": "Private Person"}}, "Adding a record"),
])
def test_a_call_reads_as_plain_words(name, args, line):
    assert plain.doing(ORG, name, args) == line


def test_every_staff_tool_has_its_own_words(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["tools"]["allow_shell"] = True
    names = {t.name for kind, role in (("worker", ""), ("leader", ""), ("leader", "comms")) for t in tools_for(kind, cfg, role)}
    assert len(names) > 50
    for n in sorted(names):
        line = plain.doing(ORG, n, {})
        assert not line.startswith("Working with"), f"{n} has no plain words yet (plain.py)"
        assert not re.search(r"[_(){}]", line), line


def test_what_a_leader_is_reading():
    assert plain.reading(["directive"]) == "Reading your request"
    assert plain.reading(["report", "report", "question", "nudge"]) == "Reading a report, a question and what to do next"
    assert plain.reading(["some_new_kind"]) == plain.reading([]) == "Reading the latest news"
