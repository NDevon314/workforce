"""Spending budgets that actually stop spending.

A budget belongs to an agent (it covers them and everyone below them) or to the whole company. It caps tokens, and
optionally dollars (only an API key costs dollars), over a period: day, week, month or total.

- 80% spent: one feed alert, and the owner is told in their next briefing.
- 100% spent: everyone it covers is paused (their open tasks wait), an alert is posted, and the boss gets a question
  with one-tap answers: raise it by 50% or 100% and resume, or keep paused. The answer is applied automatically.
- A new period starts: the count goes back to zero and the agents this budget paused (only those) resume.

Only paid brains (Claude) count by default; local models are free. `limits.budget_counts_local: true` counts them too.

Agent budgets live on the agent (token_budget, budget_cost_usd, budget_period, budget_state); the company budget on
org.company_budget. budget_state / company_budget["state"] hold: start (when this period began), tokens and cost
spent this period, warned (80% alert sent), tripped (100% reached), paused (agent ids this budget paused) and qid
(the open question to the boss).
"""
from __future__ import annotations

import datetime as dt
import re
import time
from typing import TYPE_CHECKING

from .yesno import picked

if TYPE_CHECKING:  # pragma: no cover
    from .models import Agent
    from .org import Org

PERIODS = ("day", "week", "month", "total")
PERIOD_WORD = {"day": "daily", "week": "weekly", "month": "monthly", "total": "total"}
WARN_AT = 0.8
RAISE = {"A": 0.5, "B": 1.0}


def period_start(period: str, now: float | None = None) -> float:
    """When the current period began, in local time. total never resets."""
    if period not in PERIODS or period == "total":
        return 0.0
    d = dt.datetime.fromtimestamp(time.time() if now is None else now)
    d = d.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        d -= dt.timedelta(days=d.weekday())
    elif period == "month":
        d = d.replace(day=1)
    return d.timestamp()


def fresh_state(period: str, now: float | None = None) -> dict:
    return {"start": period_start(period, now), "tokens": 0, "cost": 0.0, "warned": False, "tripped": False,
            "paused": [], "qid": None}


# ---------------------------------------------------------------- one budget, agent or company
class Budget:
    """A view over an agent's budget fields or the company budget, so the rules below are written once."""

    def __init__(self, org: "Org", owner: "Agent | None"):
        self.org, self.owner = org, owner

    @property
    def key(self) -> str:
        return self.owner.id if self.owner else "company"

    @property
    def tokens(self) -> int | None:
        return (self.owner.token_budget if self.owner else self.org.company_budget.get("tokens")) or None

    @property
    def cost(self) -> float | None:
        return (self.owner.budget_cost_usd if self.owner else self.org.company_budget.get("cost_usd")) or None

    @property
    def period(self) -> str:
        p = self.owner.budget_period if self.owner else self.org.company_budget.get("period")
        return p if p in PERIODS else "total"

    @property
    def state(self) -> dict:
        if self.owner:
            if not self.owner.budget_state:
                self.owner.budget_state = fresh_state(self.period)
            return self.owner.budget_state
        cb = self.org.company_budget
        if not cb.get("state"):
            cb["state"] = fresh_state(self.period)
        return cb["state"]

    def set_caps(self, tokens: int | None, cost: float | None, period: str) -> None:
        if self.owner:
            self.owner.token_budget, self.owner.budget_cost_usd, self.owner.budget_period = tokens, cost, period
        else:
            self.org.company_budget.update({"tokens": tokens, "cost_usd": cost, "period": period})

    @property
    def active(self) -> bool:
        return bool(self.tokens or self.cost)

    def pct(self) -> float:
        st = self.state
        parts = []
        if self.tokens:
            parts.append(st.get("tokens", 0) / self.tokens)
        if self.cost:
            parts.append(st.get("cost", 0.0) / self.cost)
        return max(parts or [0.0])

    def who(self) -> str:
        return f"{self.owner.name}'s team" if self.owner else "The company"

    def members(self) -> list:
        if not self.owner:
            return [a for a in self.org.agents.values() if a.alive]
        return [a for a in [self.owner, *self.org.all_descendants(self.owner.id)] if a.alive]

    def describe(self) -> str:
        st, bits = self.state, []
        if self.tokens:
            bits.append(f"{st.get('tokens', 0):,} of {self.tokens:,} tokens")
        if self.cost:
            bits.append(f"${st.get('cost', 0.0):.2f} of ${self.cost:.2f}")
        return " and ".join(bits) + f" ({PERIOD_WORD[self.period]} budget)"

    def view(self) -> dict:
        st = self.state
        return {"tokens": self.tokens, "cost_usd": self.cost, "period": self.period,
                "used_tokens": st.get("tokens", 0), "used_cost": round(st.get("cost", 0.0), 4),
                "pct": round(100 * self.pct(), 1), "warned": bool(st.get("warned")), "tripped": bool(st.get("tripped")),
                "period_start": st.get("start", 0.0)}


def all_budgets(org: "Org") -> list[Budget]:
    out = [Budget(org, a) for a in org.agents.values() if a.alive and (a.token_budget or a.budget_cost_usd)]
    b = Budget(org, None)
    if b.active:
        out.append(b)
    return out


def covering(org: "Org", a: "Agent") -> list[Budget]:
    """The budgets that cover this agent: theirs, every boss's above them, and the company's."""
    out, cur, hops = [], a, 0
    while cur and hops < 50:
        if cur.alive and (cur.token_budget or cur.budget_cost_usd):
            out.append(Budget(org, cur))
        cur = org.agents.get(cur.parent_id or "")
        hops += 1
    b = Budget(org, None)
    if b.active:
        out.append(b)
    return out


# ---------------------------------------------------------------- spending
def counts(org: "Org", paid: bool) -> bool:
    return paid or bool(org.cfg["limits"].get("budget_counts_local", False))


def note_usage(org: "Org", a: "Agent", tokens: int, cost: float, paid: bool) -> None:
    """Called for every model call: add it to each budget covering the agent, then check the thresholds."""
    if not counts(org, paid):
        return
    for b in covering(org, a):
        reset_if_due(b)
        st = b.state
        st["tokens"] = int(st.get("tokens", 0)) + int(tokens)
        st["cost"] = float(st.get("cost", 0.0)) + float(cost or 0.0)
        check(b)
        if b.owner:
            org.emit_agent(b.owner)
    if Budget(org, None).active:
        org.bus.emit("settings", org.settings())


def note_company_usage(org: "Org", tokens: int, cost: float, paid: bool) -> None:
    """A model call made for nobody in particular (an eval run): only the company budget counts it."""
    b = Budget(org, None)
    if not counts(org, paid) or not b.active:
        return
    reset_if_due(b)
    st = b.state
    st["tokens"] = int(st.get("tokens", 0)) + int(tokens)
    st["cost"] = float(st.get("cost", 0.0)) + float(cost or 0.0)
    check(b)
    org.bus.emit("settings", org.settings())


def check(b: Budget) -> None:
    org, st = b.org, b.state
    if not b.active:
        return
    pct = b.pct()
    if pct >= WARN_AT and not st.get("warned"):
        st["warned"] = True
        if b.owner:
            b.owner.budget_alerted = True
        msg = f"BUDGET 80%: {b.who()} has used {b.describe()}."
        org._feed("alert", msg + " At 100% everyone in it is paused.", from_id="system")
        _tell_owner(b, msg + " At 100% your whole team is paused until the boss raises it. Prefer cheaper or "
                             "local brains and wrap up what matters most.")
    if pct >= 1.0 and not st.get("tripped"):
        trip(b)


def _tell_owner(b: Budget, text: str) -> None:
    targets = [b.owner] if b.owner else b.org.top_leaders()
    for t in targets:
        b.org.notify(t.id, {"kind": "alert", "text": text}, wake=False)


def trip(b: Budget) -> None:
    """100%: pause everyone the budget covers, alert, and ask the boss what to do."""
    org, st = b.org, b.state
    st["tripped"] = True
    if b.owner:
        b.owner.budget_alerted = True
    paused = []
    for m in b.members():
        rt = org.runtimes.get(m.id)
        if rt and not rt.paused:
            org.pause(m.id, by="system", reason=f"{b.who()} reached its budget")
            paused.append(m.id)
    st["paused"] = list(dict.fromkeys([*st.get("paused", []), *paused]))
    stopped = 0
    for m in b.members():   # a Claude Code / CLI agent run keeps going (and spending) while paused: stop it now
        rt = org.runtimes.get(m.id)
        if rt and rt.paused and hasattr(rt, "hold_subprocess") and rt.hold_subprocess(f"{b.who()} reached its budget"):
            stopped += 1
    org._feed("alert", f"BUDGET REACHED: {b.who()} has used {b.describe()}. Paused {len(paused)} "
                       f"{'person' if len(paused) == 1 else 'people'}; their open tasks are waiting."
                       + (f" Stopped {stopped} run(s) in progress; they wait in the queue." if stopped else ""),
              from_id="system")
    _tell_owner(b, f"Your budget is used up ({b.describe()}). Your team is paused until the boss decides.")
    org.audit("system", "budget_stop", b.key, {"used": b.view(), "paused": paused})
    _ask(b)


def _ask(b: Budget, unclear: str = "") -> None:
    """unclear: what the boss answered last time, when it didn't say which option."""
    from .models import Question, new_id
    org, st = b.org, b.state
    old = org.questions.get(st.get("qid") or "")
    if old and old.status == "open":
        return
    text = (f"{b.who()} reached its budget: {b.describe()}. Everyone in it is paused and their open tasks are waiting. "
            + (f"Your answer (\"{unclear[:200]}\") didn't say which, so nothing has changed yet. " if unclear else "")
            + "What should happen?\n"
            + "\n".join(f"{k}) {label}" for k, label in OPTIONS.items()))
    q = Question(new_id("q"), "system", "human", text)
    org.questions[q.id] = q
    st["qid"] = q.id
    org.bus.emit("question", q.to_dict())
    org.notify("human", {"kind": "question", "ref": q.id, "from": "system", "text": text})


def _find_by_qid(org: "Org", qid: str) -> Budget | None:
    for a in org.agents.values():
        if (a.budget_state or {}).get("qid") == qid:
            return Budget(org, a)
    if ((org.company_budget or {}).get("state") or {}).get("qid") == qid:
        return Budget(org, None)
    return None


OPTIONS = {"A": "Raise the budget by 50% and resume", "B": "Raise it by 100% and resume", "C": "Keep paused"}
_SAID = (("C", r"(no,? )?(keep|stay|leave)( (it|them|everyone))? paused"), ("B", r"double( (it|the budget))?( and resume)?"),
         *((k, rf"((yes,? )?(raise|increase) )?((it|the budget) )?(by )?{n} ?(%|percent)( and resume)?")
           for k, n in (("A", 50), ("B", 100))))


def parse_choice(answer: str) -> str | None:
    """The option the boss plainly chose, or None: "Don't raise it by 100%" and "A bit more thought first" choose nothing."""
    s = " ".join(str(answer or "").lower().split()).rstrip(".! ")
    return picked(s, OPTIONS) or next((k for k, said in _SAID if re.fullmatch(said, s)), None)


def on_answer(org: "Org", qid: str, answer: str) -> bool:
    """The boss answered a question. If it was a budget question, apply the choice and return True."""
    b = _find_by_qid(org, qid)
    if not b:
        return False
    st = b.state
    st["qid"] = None
    choice = parse_choice(answer)
    if choice in RAISE:
        f = 1 + RAISE[choice]
        tokens = int(round(b.tokens * f)) if b.tokens else None
        cost = round(b.cost * f, 2) if b.cost else None
        before = b.view()
        b.set_caps(tokens, cost, b.period)
        st["warned"] = False
        org.audit("human", "budget", b.key, {"before": before, "after": b.view(), "via": "question"})
        n = release(b)
        org._feed("system", f"Budget raised by {int(RAISE[choice] * 100)}%: {b.who()} now has {b.describe()}. "
                            f"Resumed {n} {'person' if n == 1 else 'people'}.", from_id="system")
        check(b)   # spent far past the old cap: warn (or stop) again right away
    elif choice == "C":
        org._feed("system", f"{b.who()} stays paused at its budget. Raise it in the agent drawer to resume, or wait "
                            f"for the next period." if b.period != "total" else
                            f"{b.who()} stays paused at its budget. Raise it in the agent drawer to resume.",
                  from_id="system")
    else:
        st["tripped"] = True
        _ask(b, unclear=" ".join(str(answer or "").split()))      # else they'd stay paused with no card left to answer
    if b.owner:
        org.emit_agent(b.owner)
    org.bus.emit("settings", org.settings())
    org._dirty = True
    return True


def release(b: Budget) -> int:
    """Untrip and resume the agents this budget paused (not ones the boss paused). Agents still under another tripped
    budget move to that one's list and stay paused. Returns how many resumed."""
    org, st = b.org, b.state
    st["tripped"] = False
    ids, st["paused"] = list(st.get("paused", [])), []
    q = org.questions.get(st.get("qid") or "")
    st["qid"] = None
    if q and q.status == "open":
        org.withdraw_question(q.id, by="system", reason="the budget changed")
    n = 0
    for aid in ids:
        a = org.agents.get(aid)
        if not a or not a.alive:
            continue
        other = next((o for o in covering(org, a) if o.key != b.key and o.state.get("tripped")), None)
        if other:
            other.state.setdefault("paused", []).append(aid)
            continue
        rt = org.runtimes.get(aid)
        if rt and rt.paused:
            org.resume(aid, by="system", reason="budget raised or reset")
            n += 1
    return n


def owner_gone(org: "Org", owner: "Agent") -> int:
    """A budget's owner left with no replacement to take it over: the budget ends. Release the members it paused (unless
    another stopped budget still covers them), withdraw its open question to the boss, and clear its caps. Returns
    how many resumed."""
    if not owner.budget_state and not (owner.token_budget or owner.budget_cost_usd):
        return 0
    b = Budget(org, owner)
    had_stop = bool(b.state.get("tripped") or b.state.get("paused") or b.state.get("qid"))
    n = release(b)
    owner.token_budget, owner.budget_cost_usd, owner.budget_state, owner.budget_alerted = None, None, {}, False
    if had_stop:
        org._feed("system", f"{owner.name}'s team budget ended with them. Resumed {n} "
                            f"{'person' if n == 1 else 'people'} it had paused.", from_id="system")
    org.bus.emit("settings", org.settings())
    org._dirty = True
    return n


def hold_if_stopped(org: "Org", a: "Agent") -> None:
    """Someone joined a team whose budget has run out (a replacement, or a hire past the freeze): they wait too."""
    b = next((b for b in covering(org, a) if b.state.get("tripped")), None)
    rt = org.runtimes.get(a.id)
    if b and rt and not rt.paused:
        org.pause(a.id, by="system", reason=f"{b.who()} reached its budget")
        b.state.setdefault("paused", []).append(a.id)


def forget_pause(org: "Org", agent_id: str) -> None:
    """The boss paused or resumed this agent by hand: from now on it's theirs, not the budget's."""
    for b in all_budgets(org):
        st = b.state
        if agent_id in st.get("paused", []):
            st["paused"] = [x for x in st["paused"] if x != agent_id]


# ---------------------------------------------------------------- periods
def reset_if_due(b: Budget, now: float | None = None) -> bool:
    if b.period == "total":
        return False
    st = b.state
    start = period_start(b.period, now)
    if start <= float(st.get("start", 0.0)):
        return False
    was_tripped = bool(st.get("tripped"))
    st.update({"start": start, "tokens": 0, "cost": 0.0, "warned": False})
    if b.owner:
        b.owner.budget_alerted = False
    if was_tripped:
        n = release(b)
        b.org._feed("system", f"New {b.period}: {b.who()}'s budget starts again at zero. Resumed {n} "
                              f"{'person' if n == 1 else 'people'}.", from_id="system")
    if b.owner:
        b.org.emit_agent(b.owner)
    b.org._dirty = True
    return True


def tick(org: "Org", now: float | None = None) -> None:
    """Run from the watchdog: start new periods even while nobody is spending (a paused team spends nothing)."""
    changed = False
    for b in all_budgets(org):
        changed = reset_if_due(b, now) or changed
    if changed:
        org.bus.emit("settings", org.settings())


# ---------------------------------------------------------------- setting a budget
def set_budget(org: "Org", owner: "Agent | None", tokens: int | None, cost_usd: float | None = None,
               period: str | None = None, by: str = "human") -> dict:
    b = Budget(org, owner)
    period = period or b.period
    if period not in PERIODS:
        from .org import OrgError
        raise OrgError(f"period must be one of {', '.join(PERIODS)}")
    tokens = int(tokens) if tokens and int(tokens) > 0 else None
    cost_usd = round(float(cost_usd), 2) if cost_usd and float(cost_usd) > 0 else None
    before = b.view() if b.active else None
    period_changed = period != b.period
    b.set_caps(tokens, cost_usd, period)
    st = b.state
    if period_changed:   # a new kind of period counts from the start of the current one
        st.update({"start": period_start(period), "tokens": 0, "cost": 0.0})
    after = b.view() if b.active else None
    if (before or {}).get("tokens") != (after or {}).get("tokens") or (before or {}).get("cost_usd") != \
            (after or {}).get("cost_usd") or period_changed:
        org.audit(by, "budget", b.key, {"before": before, "after": after})
    st["warned"] = b.active and b.pct() >= WARN_AT and bool(st.get("warned"))
    if owner:
        owner.budget_alerted = bool(st["warned"])
    if st.get("tripped") and (not b.active or b.pct() < 1.0):
        n = release(b)
        if n:
            org._feed("system", f"Budget changed: {b.who()} resumed ({n} {'person' if n == 1 else 'people'}).",
                      from_id="system")
    elif b.active:
        check(b)
    if owner:
        org.emit_agent(owner)
    org.bus.emit("settings", org.settings())
    org._dirty = True
    return b.view()


def over_budget(org: "Org", agent_id: str | None) -> "Agent | Budget | None":
    """The first budget at or over 100% covering a new hire under this agent (hiring is frozen there)."""
    a = org.agents.get(agent_id or "")
    if a:
        for b in covering(org, a):
            reset_if_due(b)
            if b.active and b.pct() >= 1.0:
                return b
        return None
    b = Budget(org, None)
    return b if b.active and b.pct() >= 1.0 else None


def briefing_line(org: "Org", a: "Agent") -> str:
    """For a leader's briefing: the budgets over them, so they can pace their team."""
    lines = [f"- {b.who()}: {b.describe()}, {int(100 * b.pct())}% used"
             + (" (paused at 100%)" if b.state.get("tripped") else " (warning: past 80%)" if b.state.get("warned") else "")
             for b in covering(org, a)]
    if not lines:
        return ""
    return ("## Budgets\n" + "\n".join(lines) +
            "\nAt 100% everyone it covers is paused until the boss raises it. Only Claude counts; local brains are free."
            if not org.cfg["limits"].get("budget_counts_local") else
            "## Budgets\n" + "\n".join(lines) + "\nAt 100% everyone it covers is paused until the boss raises it.")


# ---------------------------------------------------------------- saved state
def migrate(org: "Org") -> None:
    """State saved before periods: an agent's token_budget was a lifetime cap on every token its team used, local ones
    included. Budgets now count paid (Claude) tokens only, and the saved totals don't say which tokens were paid, so
    the count starts at zero in the current period rather than at the all-time total: a team that was over its old cap
    isn't paused on its first call after the upgrade."""
    for a in org.agents.values():
        if a.token_budget and not a.budget_state:
            a.budget_period = a.budget_period if a.budget_period in PERIODS else "total"
            a.budget_state = fresh_state(a.budget_period)
            a.budget_alerted = False
