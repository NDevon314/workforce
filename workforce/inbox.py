"""A watched email inbox (optional, off until set up), and email replies the boss approves.

Reading: every 2 minutes Workforce signs in to the business's mailbox over IMAP (SSL) and looks for UNSEEN mail, at
most 20 messages a check. Each new message (deduplicated by Message-ID) becomes a task for the mail handler (the Chief
of Staff unless another person is picked), with the sender, subject, date and plain-text body inside a block marked as
outside data. A message is marked seen only after its task exists. Errors back off (up to 30 minutes) with one alert.

Replying: nothing is sent automatically. An agent drafts a reply with draft_email_reply; the boss gets a question with
the draft and A) Send / B) Edit / C) Don't send. Send uses SMTP when it's set up, otherwise the draft is saved to
outbox/ in the business's folder.

Passwords live ONLY in ~/.workforce/secrets.env (IMAP_PASSWORD_<BUSINESS>, SMTP_PASSWORD_<BUSINESS>). They are never
put in the company's state, this module's inbox.json, the feed or any log.
"""
from __future__ import annotations

import asyncio
import email
import imaplib
import json
import os
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.policy import default as email_policy
from email.utils import formatdate, make_msgid, parseaddr
from hashlib import sha256
from html import unescape

from . import errorlog
from .models import Question, new_id
from .secrets import read_secrets, redact
from .yesno import picked

POLL_S = 120
MAX_PER_POLL = 20
BODY_MAX = 8 * 1024
MAX_BACKOFF_S = 30 * 60
SEEN_KEEP = 3000          # Message-IDs remembered for deduplication
MAIL_KEEP = 500           # recent messages remembered so draft_email_reply can address the reply
TIMEOUT_S = 30
A_LABELS = ("Send it now", "Send: no outgoing mail server is set up, so it's saved to outbox/ for you to send")
B_LABEL = "Edit: type your own reply text, it replaces this draft"

# Replaced by tests with fakes (no network in tests).
IMAP4_SSL = imaplib.IMAP4_SSL
SMTP_SSL = smtplib.SMTP_SSL
SMTP = smtplib.SMTP
# How the connection introduces itself. Without it Python looks up this computer's full name: that takes half a minute on
# some Macs, and tells the mail server the name.
HELO = "[127.0.0.1]"

IMAP_FIELDS = ("host", "port", "user", "folder", "handler_id")
SMTP_FIELDS = ("host", "port", "user", "from_addr", "security")


class InboxError(Exception):
    pass


# ---------------------------------------------------------------- settings (inbox.json; never a password)
def business_key(org) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", str(org.company_id or "default").upper()).strip("_") or "DEFAULT"


def imap_secret_name(org) -> str:
    return f"IMAP_PASSWORD_{business_key(org)}"


def smtp_secret_name(org) -> str:
    return f"SMTP_PASSWORD_{business_key(org)}"


def _path(org):
    return org.meta / "inbox.json"


def load(org) -> dict:
    try:
        data = json.loads(_path(org).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    for k, v in (("imap", {}), ("smtp", {}), ("seen", []), ("mail", {}), ("drafts", {}), ("status", {})):
        if not isinstance(data.get(k), type(v)):
            data[k] = v
    return data


def save(org, data: dict) -> None:
    data = {**data, "seen": data.get("seen", [])[-SEEN_KEEP:]}
    mail = data.get("mail", {})
    if len(mail) > MAIL_KEEP:
        data["mail"] = dict(sorted(mail.items(), key=lambda kv: kv[1].get("ts", 0))[-MAIL_KEEP:])
    tmp = _path(org).with_suffix(".tmp")
    tmp.write_text(redact(json.dumps(data, indent=1, default=str)), encoding="utf-8")
    os.replace(tmp, _path(org))


def _clean_settings(raw: dict, fields: tuple) -> dict:
    out = {}
    for k in fields:
        v = raw.get(k)
        if v is None:
            continue
        v = " ".join(str(v).split())[:200]
        if k == "port":
            if not v:
                continue
            try:
                n = int(v)
            except ValueError:
                raise InboxError("The port must be a number.")
            if not 0 < n < 65536:
                raise InboxError("The port must be between 1 and 65535.")
            out[k] = n
        elif k == "security":
            if v and v not in ("ssl", "starttls"):
                raise InboxError("Security must be ssl or starttls.")
            out[k] = v or "ssl"
        else:
            out[k] = v
    return out


def configure(org, imap: dict | None = None, smtp: dict | None = None) -> dict:
    """Save the inbox settings (passwords are refused here: they go to secrets.env). Empty host turns that part off."""
    for part in (imap or {}), (smtp or {}):
        if any("pass" in str(k).lower() for k in part):
            raise InboxError("Passwords aren't stored in the company's settings; they go in secrets.env.")
    data = load(org)
    before = (dict(data["imap"]), dict(data["smtp"]))
    if imap is not None:
        new = {**data["imap"], **_clean_settings(imap, IMAP_FIELDS)}
        if new.get("handler_id") and new["handler_id"] not in org.agents:
            raise InboxError(f"No such person: {new['handler_id']}")
        data["imap"] = new if new.get("host") else {}
        if data["imap"] != before[0]:
            data["status"] = {}
    if smtp is not None:
        new = {**data["smtp"], **_clean_settings(smtp, SMTP_FIELDS)}
        data["smtp"] = new if new.get("host") else {}
    save(org, data)
    if (data["imap"], data["smtp"]) == before:
        return view(org)
    org._feed("system", "Email inbox settings saved." if data["imap"] else "Email inbox turned off.", from_id="human")
    org.audit("human", "inbox_settings", "company", {"imap_host": data["imap"].get("host", ""),
                                                      "imap_user": data["imap"].get("user", ""),
                                                      "smtp_host": data["smtp"].get("host", "")})
    return view(org)


def imap_password(org) -> str:
    return read_secrets().get(imap_secret_name(org), "")


def smtp_password(org, data: dict | None = None) -> str:
    """SMTP_PASSWORD_<BUSINESS>; when SMTP signs in as the same user as IMAP, the IMAP password is used."""
    data = data or load(org)
    s = read_secrets()
    pw = s.get(smtp_secret_name(org), "")
    if not pw and data["smtp"].get("user") and data["smtp"].get("user") == data["imap"].get("user"):
        pw = s.get(imap_secret_name(org), "")
    return pw


def imap_ready(org, data: dict | None = None) -> bool:
    data = data or load(org)
    i = data["imap"]
    return bool(i.get("host") and i.get("user") and imap_password(org))


def smtp_ready(org, data: dict | None = None) -> bool:
    data = data or load(org)
    s = data["smtp"]
    return bool(s.get("host") and s.get("user") and smtp_password(org, data))


def view(org) -> dict:
    """For the dashboard. Says whether a password is set, never what it is."""
    data = load(org)
    i = {"port": 993, "folder": "INBOX", **data["imap"]}
    s = {"port": 465, "security": "ssl", **data["smtp"]} if data["smtp"] else {}
    h = handler(org, data)
    return {"imap": i, "smtp": s, "imap_password_set": bool(imap_password(org)),
            "smtp_password_set": bool(smtp_password(org, data)), "imap_secret": imap_secret_name(org),
            "smtp_secret": smtp_secret_name(org), "watching": imap_ready(org, data), "can_send": smtp_ready(org, data),
            "handler": {"id": h.id, "name": h.name} if h else None, "status": data["status"],
            "waiting_drafts": sum(1 for d in data["drafts"].values() if d.get("status") == "waiting")}


def handler(org, data: dict | None = None):
    """Who handles mail: the chosen person (or whoever replaced them), else the Chief of Staff, else the top leader."""
    data = data or load(org)
    a, hops = org.agents.get(data["imap"].get("handler_id") or ""), 0
    while a and not a.alive and a.replaced_by and hops < 10:
        a, hops = org.agents.get(a.replaced_by), hops + 1
    if a and a.alive:
        return a
    tops = org.top_leaders()
    return org.comms_agent() or (tops[0] if tops else None)


# ---------------------------------------------------------------- reading mail
def _one_line(v, n=300) -> str:
    return " ".join(str(v or "").split())[:n]


def _html_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", html)
    return unescape(re.sub(r"<[^>]+>", " ", html))


def body_text(msg) -> str:
    """The plain-text body (HTML turned into text when that's all there is), tidied and cut to about 8 KB."""
    text = ""
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is not None:
            text = part.get_content()
            if part.get_content_type() == "text/html":
                text = _html_text(text)
    except (KeyError, LookupError, ValueError, AttributeError):
        text = ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    data = text.encode("utf-8")
    if len(data) > BODY_MAX:
        text = data[:BODY_MAX].decode("utf-8", errors="ignore") + f"\n…[cut: the email is {len(data)} bytes long]"
    return text or "(no text in this email)"


def parse(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=email_policy)
    mid = _one_line(msg.get("Message-ID"), 500)
    frm, subject, date = _one_line(msg.get("From")), _one_line(msg.get("Subject")), _one_line(msg.get("Date"))
    body = body_text(msg)
    key = mid or "nomid-" + sha256(f"{frm}|{subject}|{date}|{body[:200]}".encode()).hexdigest()[:24]
    return {"key": key, "message_id": mid, "from": frm, "reply_to": _one_line(msg.get("Reply-To")) or frm,
            "subject": subject, "date": date, "references": _one_line(msg.get("References"), 2000), "body": body}


def email_id(key: str) -> str:
    """A short id for a message that agents can pass back to draft_email_reply."""
    return "em_" + sha256(key.encode("utf-8")).hexdigest()[:10]


def _fetch(settings: dict, password: str):
    """Sign in and read up to MAX_PER_POLL unseen messages without marking them seen. Returns (connection, messages)."""
    conn = IMAP4_SSL(settings["host"], int(settings.get("port") or 993), timeout=TIMEOUT_S,
                     ssl_context=ssl.create_default_context())
    try:
        conn.login(settings["user"], password)
        typ, _ = conn.select(_quote_folder(settings.get("folder") or "INBOX"))
        if typ != "OK":
            raise InboxError(f"Can't open the folder {settings.get('folder') or 'INBOX'}.")
        typ, data = conn.uid("SEARCH", None, "UNSEEN")
        if typ != "OK":
            raise InboxError("The mail server refused the search for new mail.")
        uids = (data[0] or b"").split()[:MAX_PER_POLL] if data else []
        out = []
        for uid in uids:
            typ, parts = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple) and len(p) > 1), None)
            if typ == "OK" and raw:
                out.append((uid, parse(raw)))
        return conn, out
    except BaseException:
        _close(conn)
        raise


def _quote_folder(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_./-]+", name) else '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mark_seen(conn, uids: list) -> None:
    for uid in uids:
        conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")


def _close(conn) -> None:
    for step in ("close", "logout"):
        try:
            getattr(conn, step)()
        except (OSError, imaplib.IMAP4.error):
            pass


def _make_tasks(org, data: dict, msgs: list) -> tuple[list, list, Exception | None]:
    """Create a task per new message. Returns (tasks, uids to mark seen, the error that stopped it). Already-known
    messages are just marked seen. A failure stops at that message; the ones before it keep their tasks and are
    remembered, so they're never turned into tasks twice."""
    seen = set(data["seen"])
    tasks, done = [], []
    who = handler(org, data)
    if not who:
        raise InboxError("Nobody can handle mail: hire someone (or a Chief of Staff) first.")
    where = f"{data['imap'].get('user', '')} / {data['imap'].get('folder') or 'INBOX'}"
    err = None
    for uid, m in msgs:
        if m["key"] in seen:
            done.append(uid)
            continue
        try:
            t = _task_for(org, data, who, where, m)
        except Exception as e:
            err = e
            break
        seen.add(m["key"])
        tasks.append(t)
        done.append(uid)
    if tasks:
        # Remember them before they're marked seen on the server. Merge into what's saved now, not the copy read
        # before the fetch: a draft, a sent status or new settings may have been saved meanwhile.
        fresh = load(org)
        for k, v in data["mail"].items():
            fresh["mail"].setdefault(k, v)
        fresh["seen"] = list(dict.fromkeys(list(fresh["seen"]) + list(data["seen"])))
        save(org, fresh)
        org._feed("system", f"{len(tasks)} new email{'s' if len(tasks) != 1 else ''} for {who.name}: "
                            + ", ".join(t.id for t in tasks[:5]), from_id="system")
    return tasks, done, err


def _task_for(org, data: dict, who, where: str, m: dict):
    from .webhooks import untrusted_block
    eid = email_id(m["key"])
    block = untrusted_block(f"From: {m['from']}\nSubject: {m['subject']}\nDate: {m['date']}\n\n{m['body']}",
                            f"email to the watched inbox {where}")
    brief = (f"A new email arrived in the watched inbox ({where}). Read it and decide what it needs.\n"
             f"- If it needs a reply, draft one with draft_email_reply (email_id: {eid}). The boss approves every "
             "reply before it's sent; nothing is sent automatically.\n"
             "- If it needs other work, do it or pass it on as you would any task.\n"
             "- If it needs nothing (spam, a newsletter), say so in your result.\n"
             "Then finish this task with a one-line summary of the email and what you did.\n\n" + block)
    t = org.assign(by="system", assignee_id=who.id, title=f"Email {eid}: read it and decide what it needs",
                   instructions=brief)
    data["mail"][eid] = {k: m[k] for k in ("message_id", "from", "reply_to", "subject", "date", "references")}
    data["mail"][eid].update(ts=time.time(), task_id=t.id)
    data["seen"].append(m["key"])
    return t


def _ok(org, data: dict, now: float, n: int) -> None:
    st = data["status"]
    if st.get("errors"):
        org._feed("system", "The email inbox is reading mail again.", from_id="system")
    data["status"] = {"last_poll_ts": now, "errors": 0, "last_error": "", "backoff_until": 0,
                      "handled": int(st.get("handled", 0)) + n}
    save(org, data)


def _failed(org, data: dict, now: float, err: Exception) -> None:
    st = data["status"]
    errors = int(st.get("errors", 0)) + 1
    text = redact(f"{type(err).__name__}: {err}")[:300]
    pw = imap_password(org)
    if pw:
        text = text.replace(pw, "[REDACTED]")
    if errors == 1:              # one alert per run of failures, not one every check
        org._feed("alert", f"The email inbox couldn't be read ({text}). Workforce keeps trying, less often, and says "
                           "when it works again.", from_id="system")
    data["status"] = {**st, "errors": errors, "last_error": text, "last_poll_ts": now,
                      "backoff_until": now + min(POLL_S * 2 ** errors, MAX_BACKOFF_S)}
    save(org, data)


def poll_once(org, now: float | None = None) -> list:
    """One check, start to finish, on this thread (tests, and the 'Check now' button). Returns the tasks created."""
    now = time.time() if now is None else now
    data = load(org)
    if not imap_ready(org, data) or now < float(data["status"].get("backoff_until") or 0):
        return []
    try:
        conn, msgs = _fetch(data["imap"], imap_password(org))
        try:
            tasks, done, err = _make_tasks(org, data, msgs)
            _mark_seen(conn, done)
            if err:
                raise err
        finally:
            _close(conn)
    except Exception as e:
        _failed(org, load(org), now, e)
        return []
    _ok(org, load(org), now, len(tasks))
    return tasks


async def poll(org, now: float | None = None) -> list:
    """The same check, with the network parts off the event loop so the dashboard stays responsive. One check at a
    time per business: a "Check now" during the background check waits for it instead of fetching the same mail."""
    lock = org.__dict__.setdefault("_inbox_lock", asyncio.Lock())
    async with lock:
        return await _poll(org, now)


async def _poll(org, now: float | None = None) -> list:
    now = time.time() if now is None else now
    data = load(org)
    if not imap_ready(org, data) or now < float(data["status"].get("backoff_until") or 0):
        return []
    try:
        conn, msgs = await asyncio.to_thread(_fetch, data["imap"], imap_password(org))
        try:
            tasks, done, err = _make_tasks(org, data, msgs)
            await asyncio.to_thread(_mark_seen, conn, done)
            if err:
                raise err
        finally:
            await asyncio.to_thread(_close, conn)
    except Exception as e:
        _failed(org, load(org), now, e)
        return []
    _ok(org, load(org), now, len(tasks))
    return tasks


async def run_forever(org) -> None:
    while True:
        await asyncio.sleep(POLL_S)
        try:
            await poll(org)
        except Exception as e:      # never let the loop die; poll() reports its own errors
            errorlog.note("email inbox check", e)


# ---------------------------------------------------------------- replying (always with the boss's approval)
def _quoted(body: str) -> str:
    # "> " keeps lines like "1. ..." in the draft from turning into answer buttons.
    return "\n".join("> " + line if line.strip() else ">" for line in body.splitlines()) or ">"


def _question_text(org, d: dict, data: dict, note: str = "") -> str:
    send = A_LABELS[0 if smtp_ready(org, data) else 1]
    return "\n".join([
        *([note] if note else []),
        f"Send this email reply? {d['by_name']} drafted it, answering \"{d['orig_subject'] or '(no subject)'}\" "
        f"from {d['orig_from']}.",
        f"To: {d['to']}", f"Subject: {d['subject']}", "", _quoted(d["body"]), "",
        f"A) {send}", f"B) {B_LABEL}", "C) Don't send"])


def _ask_boss(org, from_id: str, text: str) -> Question:
    q = Question(new_id("q"), from_id, "human", text, fixed=True)
    org.questions[q.id] = q
    org.bus.emit("question", q.to_dict())
    org._dirty = True
    org._feed("question", text, from_id=from_id, question_id=q.id)
    if from_id in org.agents:
        org.log(org.agents[from_id], "note", f"Asked the boss to approve an email reply ({q.id}).")
    return q


def draft_reply(org, agent, eid: str, body: str, subject: str = "", to: str = "") -> Question:
    data = load(org)
    m = data["mail"].get((eid or "").strip())
    if not m:
        known = ", ".join(list(data["mail"])[-5:]) or "none yet"
        raise InboxError(f"No email {eid}. Use the email_id from your email task (recent ones: {known}).")
    body = (body or "").replace("\r\n", "\n").strip()
    if not body:
        raise InboxError("Write the reply text in body.")
    to = _one_line(to or m.get("reply_to") or m.get("from"), 300)
    if not parseaddr(to)[1] or "@" not in parseaddr(to)[1]:
        raise InboxError(f"'{to}' isn't an email address.")
    subj = _one_line(subject, 200) or (m["subject"] if m["subject"].lower().startswith("re:")
                                        else f"Re: {m['subject']}".strip())
    d = {"email_id": eid, "to": to, "subject": subj, "body": body[:20000], "agent_id": agent.id,
         "by_name": f"{agent.name} ({agent.title})", "orig_from": m.get("from", ""), "orig_subject": m.get("subject", ""),
         "in_reply_to": m.get("message_id", ""), "references": m.get("references", ""), "status": "waiting",
         "ts": time.time()}
    q = _ask_boss(org, agent.id, _question_text(org, d, data))
    data = load(org)
    data["drafts"][q.id] = d
    save(org, data)
    return q


_OPT = re.compile(r"^\s*([abc])\s*(?:[).:\-\u2013\u2014]|$)\s*(.*)$", re.I | re.S)


def draft_verdict(answer: str) -> tuple[str, str]:
    """(send | edit | stop, new text). Any other free text counts as the boss's own reply text (an edit)."""
    a = (answer or "").strip()
    m = _OPT.match(a)
    if m:
        key, rest = m.group(1).lower(), m.group(2).strip()
        if key == "a":       # "A - not yet" isn't a yes: the draft is shown again
            return ("send" if any(picked(a, {"A": x}) for x in A_LABELS) else "edit"), ""
        if key == "c":
            return "stop", ""
        return "edit", "" if rest.lower().startswith(B_LABEL[:12].lower()) or rest.lower() == "edit" else rest
    # Only a plain yes sends. "Yes, but change Friday to Monday" is an edit: it must never go out unchanged.
    if re.fullmatch(r"(?i)(send|send it|yes|yes,? send( it)?|approve|approved|ok|okay|go ahead)[.!]*", a):
        return "send", ""
    if re.fullmatch(r"(?i)(don['’]?t send( it)?|do not send( it)?|no|nope|cancel|stop|discard)[.!]*", a):
        return "stop", ""
    return "edit", a


def _message(org, d: dict, data: dict) -> EmailMessage:
    s = data["smtp"]
    msg = EmailMessage()
    msg["From"] = s.get("from_addr") or s.get("user") or data["imap"].get("user") or "workforce@localhost"
    msg["To"] = d["to"]
    msg["Subject"] = d["subject"]
    msg["Date"] = formatdate(localtime=True)
    # The sender's own domain, not this computer's name (see HELO).
    msg["Message-ID"] = make_msgid(domain=parseaddr(str(msg["From"]))[1].rpartition("@")[2] or "localhost")
    if d.get("in_reply_to"):
        msg["In-Reply-To"] = d["in_reply_to"]
        msg["References"] = (d.get("references", "") + " " + d["in_reply_to"]).strip()
    msg.set_content(d["body"])
    return msg


def send_smtp(settings: dict, password: str, msg: EmailMessage) -> None:
    host, ctx = settings["host"], ssl.create_default_context()
    if (settings.get("security") or "ssl") == "starttls":
        conn = SMTP(host, int(settings.get("port") or 587), local_hostname=HELO, timeout=TIMEOUT_S)
        try:
            conn.starttls(context=ctx)
            conn.login(settings["user"], password)
            conn.send_message(msg)
        finally:
            _quit(conn)
    else:
        conn = SMTP_SSL(host, int(settings.get("port") or 465), local_hostname=HELO, timeout=TIMEOUT_S, context=ctx)
        try:
            conn.login(settings["user"], password)
            conn.send_message(msg)
        finally:
            _quit(conn)


def _quit(conn) -> None:
    try:
        conn.quit()
    except (OSError, smtplib.SMTPException):
        pass


def save_outbox(org, msg: EmailMessage) -> str:
    out = org.root / "outbox"
    out.mkdir(exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", str(msg["Subject"] or "reply").lower()).strip("-")[:50] or "reply"
    p = out / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.eml"
    n = 2
    while p.exists():
        p, n = out / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}-{n}.eml", n + 1
    p.write_bytes(bytes(msg))
    return p.relative_to(org.root).as_posix()


def _deliver(org, qid: str) -> str:
    """Send an approved draft (or save it to outbox/). Runs off the event loop. Returns what happened, in words."""
    data = load(org)
    d = data["drafts"][qid]
    msg = _message(org, d, data)
    if smtp_ready(org, data):
        try:
            send_smtp(data["smtp"], smtp_password(org, data), msg)
            return f"sent to {d['to']}"
        except Exception as e:
            err = redact(f"{type(e).__name__}: {e}")[:300]
            where = save_outbox(org, msg)
            return f"NOT sent: the mail server said {err}. Saved to {where} instead"
    where = save_outbox(org, msg)
    return f"saved to {where} (no outgoing mail server is set up, so it wasn't sent)"


def _finish(org, qid: str, status: str, outcome: str) -> None:
    data = load(org)
    d = data["drafts"].get(qid)
    if not d:
        return
    d.update(status=status, outcome=outcome, done_ts=time.time())
    save(org, data)
    org._feed("report" if status != "failed" else "alert",
              f"Email reply to {d['to']} (\"{d['subject']}\"): {outcome}.", from_id="system")
    org.audit("human", "email_" + status, qid, {"to": d["to"], "subject": d["subject"], "outcome": outcome[:300]})
    org.notify(d["agent_id"], {"kind": "system", "text": f"Your email reply draft ({qid}) to {d['to']}: {outcome}."},
               wake=False)


def _on_answer(org, q) -> bool:
    data = load(org)
    d = data["drafts"].get(q.id)
    if not d or d.get("status") != "waiting":
        return False
    kind, text = draft_verdict(q.answer)
    if kind == "stop":
        _finish(org, q.id, "discarded", "not sent (the boss said don't send)")
        return True
    if kind == "edit":
        nd = {**d, "body": text or d["body"], "ts": time.time()}
        note = ("The boss's new text replaced the draft. Check it once more." if text else
                "To edit, type your own reply text in the answer box (it replaces the draft).")
        nq = _ask_boss(org, d["agent_id"] if d["agent_id"] in org.agents else "system", _question_text(org, nd, data, note))
        data = load(org)
        data["drafts"][q.id] = {**d, "status": "edited", "next": nq.id}
        data["drafts"][nq.id] = nd
        save(org, data)
        return True
    data["drafts"][q.id] = {**d, "status": "sending"}
    save(org, data)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        _finish_send(org, q.id, lambda: _deliver(org, q.id))
    else:
        fut = loop.run_in_executor(None, _deliver, org, q.id)
        fut.add_done_callback(lambda f: _finish_send(org, q.id, f.result))
    return True


def _finish_send(org, qid: str, result) -> None:
    try:
        outcome = result()
    except Exception as e:
        _finish(org, qid, "failed", redact(f"not sent: {type(e).__name__}: {e}")[:300])
        return
    _finish(org, qid, "sent" if outcome.startswith("sent") else "saved" if outcome.startswith("saved") else "failed",
            outcome)


def attach(org) -> None:
    """At start: handle answers to email drafts, and keep drafts from before a restart open for the boss."""
    if not any(getattr(h, "__name__", "") == "_inbox_hook" for h in org.answer_hooks):
        def _inbox_hook(q):
            return _on_answer(org, q)
        org.answer_hooks.append(_inbox_hook)
    if not _path(org).exists():
        return
    data = load(org)
    for qid, d in data["drafts"].items():
        q = org.questions.get(qid)
        if d.get("status") == "waiting" and q and q.status == "expired":
            q.status = "open"
            org.bus.emit("question", q.to_dict())
        elif d.get("status") == "sending":     # stopped mid-send: ask again rather than guess
            d["status"] = "waiting"
            if q:
                q.status, q.answer, q.answered_by = "open", "", ""
                org.bus.emit("question", q.to_dict())
    save(org, data)
