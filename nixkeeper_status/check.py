"""Each row's state, from its parts (checks.py): on time (green), late
(yellow), an issue (red), or unknown (grey: GitHub or a file couldn't be
read, which says nothing of the thing itself).

A part's text says what was found, with "{ago}" where its time goes: the
page writes it as it's read ("38 min ago"), an issue as it's opened."""

from datetime import UTC, date, datetime
from statistics import median

from . import checks
from .github import Unavailable

GREEN, YELLOW, RED, UNKNOWN = "green", "yellow", "red", "unknown"
# Worst last; a note's None counts for nothing.
ORDER = {None: -1, GREEN: 0, UNKNOWN: 1, YELLOW: 2, RED: 3}
FAILED = {"failure", "timed_out", "startup_failure"}
# Neither passed nor failed: a newer run took its place, or it had nothing
# to do.
NEUTRAL = {"cancelled", "skipped", "neutral", "stale"}
# A cancelled run whose job ran this long ran out of time (GitHub reports a
# job past its timeout-minutes as cancelled), or was stopped well into its
# work: it counts as failed. Shorter than every workflow's time limit (20
# minutes, nixkeeper's hourly updates). A run replaced while it waited in
# its queue never starts a job. digest-builds' runs ran out of time every
# hour on 2026-10-26, from 11:15, and the page stayed green.
RAN_OUT_MINUTES = 15


def worst(states):
    return max(states, key=ORDER.__getitem__, default=None)


def parse_time(text):
    found = datetime.fromisoformat(text)
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def hours_since(at, now):
    return (now - at).total_seconds() / 3600


def by_age(hours, green, red):
    if hours <= green:
        return GREEN
    if red is None or hours <= red:
        return YELLOW
    return RED


def ago(at, now):
    """ "38 min ago", "2.5 h ago", "3 days ago"."""
    minutes = max(0, (now - at).total_seconds() / 60)
    if minutes < 90:
        return f"{minutes:.0f} min ago"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} h ago"
    return f"{minutes / 1440:.0f} days ago"


def expected(hours):
    if hours < 48:
        return f"{hours:g} h"
    return f"{hours / 24:g} days"


def field(data, path):
    """A dotted path's value in a JSON object ("tracker.readAt"), or None."""
    for key in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _part(what, state, text, at=None, link=None):
    found = {"what": what, "state": state, "text": text}
    if at:
        found["at"] = at.isoformat()
    if link:
        found["link"] = link
    return found


def _run(part, gh, now):
    runs = gh.runs(part["repo"], part["workflow"])
    if not runs:
        return _part("runs", UNKNOWN, "no runs yet")
    newest = runs[0]
    at = parse_time(newest["created_at"])
    state = by_age(hours_since(at, now), part["green"], part["red"])
    if newest["status"] != "completed":
        text = f"last run started {{ago}}, {newest['status'].replace('_', ' ')}"
    else:
        text = f"last run {{ago}}: {newest['conclusion']}"
    if state != GREEN:
        text = f"last run {{ago}}, but one is expected within {expected(part['green'])}"
    # The last runs that passed or failed, newest first, up to one that
    # passed.
    failed, ran_out, first = 0, 0, None
    for r in runs:
        if r["status"] != "completed":
            continue
        out = r["conclusion"] == "cancelled" and _ran_out(gh, part["repo"], r)
        if r["conclusion"] in NEUTRAL and not out:
            continue
        first = first or r
        if r["conclusion"] not in FAILED and not out:
            break
        failed += 1
        ran_out += out
    link = newest["html_url"]
    if failed:
        state = worst([state, RED if failed >= 2 else YELLOW])
        link = first["html_url"]
        text += (
            f"; the last {failed} runs failed"
            if failed >= 2
            else "; the last run failed"
        )
        if ran_out:
            text += f" ({ran_out} ran out of time)"
    return _part("runs", state, text, at, link)


def _ran_out(gh, repo, r):
    """Whether cancelled run r's job ran RAN_OUT_MINUTES or more (its jobs
    unreadable: no)."""
    try:
        jobs = gh.jobs(repo, r["id"])
    except Unavailable:
        return False
    return any(
        j.get("started_at")
        and j.get("completed_at")
        and (
            parse_time(j["completed_at"]) - parse_time(j["started_at"])
        ).total_seconds()
        >= RAN_OUT_MINUTES * 60
        for j in jobs
    )


def _read(gh, cache, url):
    if url not in cache:
        try:
            cache[url] = gh.get(url)
        except Unavailable as e:
            cache[url] = e
    if isinstance(cache[url], Unavailable):
        raise cache[url]
    return cache[url]


def _data(part, gh, now, cache):
    what = part["what"]
    meta = _read(gh, cache, part["url"])
    value = field(meta, part["field"])
    if not value:
        return _part(what, YELLOW, f"{what}: no {part['field']} in its meta.json")
    at = parse_time(value)
    state = by_age(hours_since(at, now), part["green"], part["red"])
    late = f", but it's expected within {expected(part['green'])}"
    try:
        text = f"{part['say'](meta)}, as of {{ago}}" if part.get("say") else None
    except (KeyError, TypeError):
        text = None
    text = (text or f"{what} from {{ago}}") + (late if state != GREEN else "")
    return _part(what, state, text, at)


def _note(part, gh, cache):
    n = field(_read(gh, cache, part["url"]), part["field"])
    if not n:
        return None
    return _part("note", None, part["text"].format(n=f"{n:,}"))


def _source(part, gh, cache, before):
    """What nixkeeper's last sync read from a source (index.json's
    "sources"): a note while it's used. Not used, or no longer named: yellow,
    then red once another sync doesn't use it either, by the part the last
    check found (before: {key: part}), which says since which sync. When
    index.json can't be read, that part again, or None (the sync's own row
    says so; this never turns a digest's row grey)."""
    try:
        index = _read(gh, cache, checks.DASHBOARD + "index.json")
    except Unavailable:
        # Not known to be used again: a failed read doesn't close its issue.
        return None if part["optional"] else before.get(part["key"])
    key, label = part["key"], part["label"]
    found = (index.get("sources") or {}).get(key)
    if not found and part["optional"]:
        return None
    if not found or not found.get("used"):
        why = (found or {}).get("why") or "the sync doesn't say why"
        text = f"{label}: not used, {why}"
        if part["optional"]:
            return _part("source", None, text)
        sync = index.get("checkedAt")
        since = (before.get(key) or {}).get("unusedSince") or sync
        again = since != sync
        if again:
            text += f" (since the sync of {since[:16].replace('T', ' ')} UTC)"
        state = RED if again else YELLOW
        return {**_part("source", state, text), "key": key, "unusedSince": since}
    try:
        said = part["say"](found)
    except (KeyError, TypeError):
        said = "read"
    at = parse_time(found["at"]) if found.get("at") else None
    return _part(
        "source", None, f"{label}: {said}" + (", as of {ago}" if at else ""), at
    )


# The days before the newest that a count is compared with, and how few
# are enough.
COUNT_DAYS = 14
COUNT_DAYS_NEEDED = 7


def _count(part, gh, cache):
    """A total of history.json's newest day against the days before it."""
    history = _read(gh, cache, checks.DASHBOARD + "history.json")
    key, label = part["key"], part["label"]
    try:
        *days, n = [p.get(key) for p in history["points"][-COUNT_DAYS - 1 :]]
        days = [d for d in days if d is not None]
        usual = median(days) if len(days) >= COUNT_DAYS_NEEDED else None
        off = 100 * (n - usual) / usual if usual else 0
        said = f"{n:,} {label}"
    except (AttributeError, KeyError, TypeError, ValueError):
        # No days, no such count, or another shape.
        return _part("count", YELLOW, f"{label}: not in the page's history")
    if not usual:
        return _part("count", GREEN, said)
    text = f"{said}, usually {usual:,.0f}"
    if abs(off) <= part["limit"]:
        return _part("count", GREEN, text)
    text += f" ({off:+.0f}% from the last two weeks): is the data right?"
    return _part("count", RED, text)


def _channel(part, gh, now, cache):
    """When a channel last moved, from a Prometheus query's answer."""
    name = part["name"]
    try:
        _, moved = _read(gh, cache, part["url"])["data"]["result"][0]["value"]
        at = datetime.fromtimestamp(float(moved), UTC)
    except (IndexError, KeyError, OverflowError, TypeError, ValueError):
        # No such channel, or another shape.
        return _part("channel", UNKNOWN, f"{name}: no update time found")
    state = by_age(hours_since(at, now), part["green"], None)
    text = f"{name} last moved {{ago}}"
    if state != GREEN:
        text += (
            f", but it's expected within {expected(part['green'])}: updates merged "
            "since aren't in the counts"
        )
    return _part("channel", state, text, at)


# How many problems the snapshot keeps, and how many characters of each:
# status.json stays small (about 60 kB at most) whatever the data says.
ITEMS_KEPT = 200
ITEM_LENGTH = 300


def shorten(text):
    """A problem as one line of at most ITEM_LENGTH characters."""
    text = " ".join(str(text).split())
    return text if len(text) <= ITEM_LENGTH else text[: ITEM_LENGTH - 1] + "…"


def _problems(part, gh, cache):
    """The problems a JSON field lists: counted in the part's text (short,
    for an issue's title) and its "count", each one in its "items" (for the
    issue's body and the page), up to ITEMS_KEPT."""
    found = field(_read(gh, cache, part["url"]), part["field"]) or []
    what = part["what"]
    if not found:
        return {**_part(what, GREEN, "no problems"), "items": [], "count": 0}
    text = f"{len(found)} problem{'s' if len(found) > 1 else ''}"
    items = [shorten(p) for p in found[:ITEMS_KEPT]]
    return {**_part(what, RED, text), "items": items, "count": len(found)}


def _ci(part, gh):
    runs = gh.runs(part["repo"], part["workflow"], branch="main", event="push")
    done = [
        r for r in runs if r["status"] == "completed" and r["conclusion"] not in NEUTRAL
    ]
    if not done:
        return _part("tests", UNKNOWN, "no tests on main yet")
    newest = done[0]
    at = parse_time(newest["created_at"])
    if newest["conclusion"] in FAILED:
        return _part(
            "tests", RED, "failing on main, since {ago}", at, newest["html_url"]
        )
    return _part(
        "tests", GREEN, f"{newest['conclusion']} {{ago}}", at, newest["html_url"]
    )


def _started(part, gh, now):
    """The newest run started through the API (workflow_dispatch) of the
    workflows start-runs starts: by hand counts too, but that's rare."""
    newest = None
    for repo, workflow in part["workflows"]:
        for r in gh.runs(repo, workflow):
            if r["event"] == "workflow_dispatch":
                at = parse_time(r["created_at"])
                if not newest or at > newest[0]:
                    newest = (at, repo.split("/")[-1])
                break
    if not newest:
        return _part("starts", RED, "no run started through the API lately")
    at, repo = newest
    state = by_age(hours_since(at, now), part["green"], part["red"])
    late = "; GitHub's own schedules run instead" if state != GREEN else ""
    return _part("starts", state, f"last start {{ago}} ({repo}){late}", at)


def _expiry(part, gh, now, cache):
    meta = None
    if "date" in part:
        day = part["date"]
    else:
        meta = _read(gh, cache, part["url"])
        day = field(meta, part["field"])
    if part.get("state") == "tracker":
        tracker = (meta or {}).get("tracker") or {}
        if tracker.get("token") == "refused":
            return _part(
                "expiry",
                RED,
                "refused: expired, revoked or replaced; the digest "
                "goes on at the tracker's slower pace without it",
            )
        if tracker.get("tokenRenewal") == "failed":
            return _part("expiry", RED, f"couldn't be renewed: it expires on {day}")
        if not tracker.get("token"):
            return _part(
                "expiry", YELLOW, "not set: the digest reads the tracker slowly"
            )
    if not day:
        return _part("expiry", UNKNOWN, "expiry unknown")
    left = (date.fromisoformat(day) - now.date()).days
    if left > part["green"]:
        state = GREEN
    elif left > part["red"]:
        state = YELLOW
    else:
        state = RED
    text = f"expires on {day}, in {left} days" if left >= 0 else f"expired on {day}"
    return _part("expiry", state, text)


def check_row(row, gh, now, cache, before=None):
    """A row, checked. before: the sources' parts the last check found, by
    key."""
    parts = []
    for part in row["parts"]:
        kind = part["kind"]
        try:
            if kind == "run":
                found = _run(part, gh, now)
            elif kind == "data":
                found = _data(part, gh, now, cache)
            elif kind == "note":
                found = _note(part, gh, cache)
            elif kind == "problems":
                found = _problems(part, gh, cache)
            elif kind == "source":
                found = _source(part, gh, cache, before or {})
            elif kind == "count":
                found = _count(part, gh, cache)
            elif kind == "channel":
                found = _channel(part, gh, now, cache)
            elif kind == "ci":
                found = _ci(part, gh)
            elif kind == "started":
                found = _started(part, gh, now)
            elif kind == "expiry":
                found = _expiry(part, gh, now, cache)
            else:
                raise ValueError(f"no such kind of part: {kind}")
        except Unavailable as e:
            found = _part(kind, UNKNOWN, f"couldn't be read ({e})")
        if found:
            parts.append(found)
    return {
        "id": row["id"],
        "group": row["group"],
        "name": row["name"],
        "every": row["every"],
        "link": row["link"],
        "state": worst(p["state"] for p in parts) or UNKNOWN,
        "parts": parts,
    }


def _last_unused(gh):
    """The sources the last check found unused, {key: part}, from the
    status.json it published; {} when that can't be read, or has another
    shape."""
    try:
        return {
            p["key"]: p
            for row in gh.get(checks.LAST_STATUS)["rows"]
            for p in row["parts"]
            if isinstance(p.get("unusedSince"), str)
        }
    except (Unavailable, AttributeError, KeyError, TypeError):
        return {}


def check(gh, now=None, rows=None):
    """Every row, checked: status.json's content."""
    now = now or datetime.now(UTC)
    cache = {}
    before = _last_unused(gh)
    found = [check_row(row, gh, now, cache, before) for row in rows or checks.ROWS]
    return {
        "format": 1,
        "checkedAt": now.isoformat(),
        "state": worst(r["state"] for r in found) or UNKNOWN,
        "groups": checks.GROUPS,
        "rows": found,
    }


def text_of(part, now):
    """A part's text with its time written in."""
    at = part.get("at")
    return part["text"].replace("{ago}", ago(parse_time(at), now) if at else "")
