"""What anything the public sees or uses has to get right: honest, lawful, usable by everyone, pleasant to use. HONEST is a rule
in every prompt; the two checklists come only with a task they fit (by its words), so other work doesn't pay for them.
They say what to check, never what the law is: that differs by country, and the boss decides."""
from __future__ import annotations

import re

HONEST = ("Honest with customers, always: no invented reviews, customers, numbers or awards, no claim we can't back up, no fees "
          "that show up late, and no tricks (a hidden no, a countdown that isn't real, a box ticked in advance, leaving harder "
          "than joining).")

_PAGES = r"""web\s?-?(?:sites?|pages?|apps?|shops?|stores?) | (?:landing|store|shop|product|sales|pricing|checkout|sign[\s-]?up)\ pages? | home\ ?pages?
    | storefronts? | (?<!git\ )checkout(?!\ (?:-|main\b|master\b|the\ branch|branch|a\ branch)) | mobile\ apps?
    | (?:contact|order|booking|sign[\s-]?up)\ forms?"""
# "public check" is what a leader writes in the brief of whoever checks (LEADER).
PUBLIC = re.compile(rf"""\b(?: public\ check | {_PAGES} | (?:product|shop|store|public|marketplace)\ listings? | newsletters? | mailing\ lists?
    | (?:marketing|promotional|sales)\ (?:e-?mails?|mailings?) | e-?mail\ (?:campaigns?|marketing) | app\ stores? | privacy | refunds?
    | cookie\ (?:notices?|banners?|consent|polic(?:y|ies)|settings) | (?:tracking|browser|website|third-party)\ cookies?
    | terms\ of\ (?:service|use|sale) | go(?:es|ing)?\ live )\b""", re.I | re.X)
SCREENS = re.compile(rf"""\b(?: {_PAGES} | user\ interfaces? | (?-i:UI|UX|HUD) | dashboards? | main\ menu
    | (?:settings|menu|start|title|app|home|(?:sign|log)[\s-]?(?:in|up|on))\ screens? | (?:sign|log)[\s-]?(?:in|on)\ (?:pages?|forms?) )\b""",
                     re.I | re.X)

PUBLIC_LIST = """## Before the public sees or uses it
Go through this, do what applies, and say in your report what you did, what doesn't apply and why, and what's still open.
- Pages: privacy policy, terms, and a refund policy when something is sold, each matching what the product really does and
  linked where people look. Name the countries customers are in, look up their rules at the official source, and cite it.
  You're not a lawyer: mark these pages as drafts, and list what a lawyer should read.
- Cookies, and anything else that tracks people or keeps something on their device (pixels, fingerprints, browser storage): list
  each with its purpose, and check per country what needs a notice, what needs a yes first and what is exempt. What needs a yes
  stays off until then, and "no" is as easy as "yes". No banner when nothing calls for one.
- Data: ask only for what the job needs, and say why at the form. Consent is a separate box, never ticked in advance. List every
  outside service, script, font and tracker with what it receives, and take out what isn't needed. People can get their data
  deleted, and every marketing email has a working unsubscribe link.
- Children: if they're likely to use it, find out the age rules first and ask for a parent's consent where they require it.
- Money: the full price, with tax, delivery and renewal, before anyone pays. Cancelling is as easy as buying.
- Everyone can use it: alt text on pictures that say something (empty for decoration), text contrast of at least 4.5 to 1 (3 to
  1 when large), everything works with the keyboard alone with the focus visible, and form fields have labels. Test it, don't assume.
- The business's name, address and contact, refund terms and age limit are the boss's to give: leave an obvious placeholder,
  never invent one, and list them in your report."""

SCREEN_LIST = """## Making it good to use
- Big targets close to where the hand or pointer already is (aim for 44 CSS pixels on a phone, never under 24). One main action per screen, and few
  choices at a time: hide the rare ones. Answer every tap within 0.4 seconds, with a progress sign when the work takes longer.
- Motion explains, and never delays. Where it helps and suits the product, for example: a short pulse confirms, a card grows
  into the page it opens, one icon fades into the next with a slight blur, a list gives a little past its end, a mask reveals new
  content, the rest dims for what matters now. Mostly 150 to 300 milliseconds and the same kind everywhere. When the device
  asks for reduced motion, turn off all that isn't needed to understand what happened.
- Look at it on a phone and on a wide screen before you finish."""

LEADER = """- Before anything goes public (a website, app, shop, listing or mailing), have someone other than its maker go through it: write
  "public check" in the title, and they get the checklist. What it finds is fixed first. Business details, refund terms,
  age limits and which countries to sell to are the boss's: collect them on one card, with your suggestion for each. Two
  separate things: publishing waits for the boss's yes, and pages about privacy, terms and refunds are drafts that a lawyer should
  read. Say which are unread when you ask for that yes.
"""


def block(text: str) -> str:
    """The checklists that fit a task, for its message."""
    return "\n\n".join(b for pattern, b in ((PUBLIC, PUBLIC_LIST), (SCREENS, SCREEN_LIST)) if pattern.search(text or ""))
