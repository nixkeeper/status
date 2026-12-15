"""The notifications: an issue in this repository for each row that's red,
which GitHub tells its watchers of (the maintainer: by mail and the mobile
app). Opened once when a row turns red, left open while it's late (yellow,
so it doesn't open and close as a row wavers), closed with a comment once
it's on time again (green). Each issue says which row it's for in a hidden
marker, so its title can be anything.

When GitHub couldn't be read for most rows, nothing is opened or closed:
that's GitHub's trouble, not the rows'. When GitHub refuses one row's
issue, the other rows' are still opened and closed, and the check fails
once they're done."""

import re

from . import telegram as tg
from .check import GREEN, ITEMS_KEPT, RED, UNKNOWN, shorten, text_of
from .github import Unavailable

LABEL = "status"
LABEL_COLOR = "d73a4a"
LABEL_DESCRIPTION = "Opened and closed by the status check"
MARKER = "<!-- nixkeeper-status: {} -->"
MARKER_RE = re.compile(r"<!-- nixkeeper-status: ([\w.-]+) -->")
PAGE = "https://status.nixkeeper.com/"


def row_of(issue):
    m = MARKER_RE.search(issue.get("body") or "")
    return m.group(1) if m else None


# How many of a part's items (problems) an issue lists; the rest are counted,
# and the status page lists them all. GitHub refuses a body over 65,536
# characters, and a refused issue leaves its row without one.
ITEMS_SHOWN = 30


def _lines(row, now, states):
    lines = []
    for p in row["parts"]:
        if p["state"] in states:
            lines.append(f"- {text_of(p, now)}")
            items = (p.get("items") or [])[:ITEMS_SHOWN]
            # Each one cut at ITEM_LENGTH: 30 of them stay far under the limit.
            lines += [f"  - {shorten(item)}" for item in items]
            more = p.get("count", len(p.get("items") or [])) - len(items)
            if more > 0:
                lines.append(
                    f"  - and {more:,} more, on the [status page]({PAGE})"
                    + (
                        f" (its first {ITEMS_KEPT})"
                        if p.get("count", 0) > ITEMS_KEPT
                        else ""
                    )
                )
    return lines


def is_problems(row):
    """Whether the row is a list of problems (the package lists'), not a
    run that's late: what its issue says when it closes."""
    return any("items" in p for p in row["parts"])


def all_clear(row):
    """What a row's closing comment and message say: "fixed" for problems,
    "on time again" for the rest."""
    return "fixed" if is_problems(row) else "on time again"


def title(row, now):
    reds = [text_of(p, now) for p in row["parts"] if p["state"] == RED]
    return f"{row['name']}: {reds[0] if reds else 'needs attention'}"


def body(row, now, run_url=None):
    lines = [
        MARKER.format(row["id"]),
        f"**{row['name']}** ({row['every']}) needs attention:",
        "",
        *_lines(row, now, {RED}),
    ]
    others = _lines(row, now, {"yellow", GREEN, UNKNOWN})
    if others:
        lines += ["", "Also:", "", *others]
    lines += [
        "",
        f"[Its runs]({row['link']}) · [the status page]({PAGE})"
        + (f" · [this check]({run_url})" if run_url else ""),
        "",
        f"This issue closes itself once it's {all_clear(row)}.",
    ]
    return "\n".join(lines)


def recovered(row, now, run_url=None):
    lines = [
        f"{all_clear(row).capitalize()}:",
        "",
        *_lines(row, now, {GREEN, "yellow", UNKNOWN}),
    ]
    if run_url:
        lines += ["", f"[This check]({run_url})"]
    return "\n".join(lines)


def plan(status, open_issues):
    """What to do: [("open", row) | ("close", row, issue)]. Issues for rows
    no longer checked are left for a person."""
    rows = status["rows"]
    unknown = sum(r["state"] == UNKNOWN for r in rows)
    if unknown * 2 > len(rows):
        return []
    by_row = {}
    for issue in open_issues:
        found = row_of(issue)
        if found:
            by_row.setdefault(found, issue)
    actions = []
    for row in rows:
        issue = by_row.get(row["id"])
        if row["state"] == RED and not issue:
            actions.append(("open", row))
        elif row["state"] == GREEN and issue:
            actions.append(("close", row, issue))
    return actions


class Failed(Exception):
    """Some of the issues couldn't be opened or closed: the others were."""

    def __init__(self, failures):
        super().__init__(
            f"{len(failures)} issue change(s) failed: " + "; ".join(failures)
        )
        self.failures = failures


def apply(gh, repo, status, now, run_url=None, dry_run=False, log=None, telegram=None):
    """Opens and closes this repository's issues as plan says, telling
    telegram (a Telegram, or None) of each; returns plan's actions. Each is
    tried on its own: one GitHub refuses is said in the log, the others are
    still done, then Failed is raised. Unavailable if the open issues can't
    be read (nothing is done)."""
    log = log or print
    actions = plan(status, gh.open_issues(repo, LABEL))
    if not actions:
        return actions
    failures = []

    def failed(what, error):
        log(f"::error::{what} failed: {error}")
        failures.append(f"{what}: {error}")

    if not dry_run:
        try:
            gh.ensure_label(repo, LABEL, LABEL_COLOR, LABEL_DESCRIPTION)
        except Unavailable as e:
            # The issues may still be made: the label may be there already.
            failed("making the label", e)
    for action in actions:
        row = action[1]
        if action[0] == "open":
            log(f"opening an issue: {title(row, now)}")
            if dry_run:
                continue
            try:
                made = gh.create_issue(
                    repo, title(row, now), body(row, now, run_url), [LABEL]
                )
            except Unavailable as e:
                failed(f"opening {row['id']}'s issue", e)
                continue
            if telegram:
                url = (made or {}).get("html_url")
                telegram.send(tg.opened(row, title(row, now), url, PAGE))
        else:
            issue = action[2]
            log(f"closing #{issue['number']}: {row['name']} is {all_clear(row)}")
            if dry_run:
                continue
            try:
                gh.comment(repo, issue["number"], recovered(row, now, run_url))
                gh.close(repo, issue["number"])
            except Unavailable as e:
                failed(f"closing #{issue['number']} ({row['id']})", e)
                continue
            if telegram:
                telegram.send(tg.closed(row, issue.get("html_url")))
    if failures:
        raise Failed(failures)
    return actions
