import json
import os
import tempfile
import unittest
from unittest import mock

from nixkeeper_status import check, cli, issues
from nixkeeper_status.github import Unavailable

from .fakes import NOW, FakeGitHub, at


def row(id_, state, text="last run {ago}: success"):
    return {
        "id": id_,
        "group": "runs",
        "name": id_,
        "every": "every hour",
        "link": f"https://github.com/{id_}",
        "state": state,
        "parts": [{"what": "runs", "state": state, "text": text, "at": at(5)}],
    }


def status(*rows):
    return {"rows": list(rows)}


def issue(number, id_):
    return {"number": number, "body": f"{issues.MARKER.format(id_)}\nsomething"}


class Plan(unittest.TestCase):
    def test_opens_once(self):
        found = issues.plan(status(row("a", check.RED), row("b", check.GREEN)), [])
        self.assertEqual([(a[0], a[1]["id"]) for a in found], [("open", "a")])
        self.assertEqual(issues.plan(status(row("a", check.RED)), [issue(7, "a")]), [])

    def test_closes_when_on_time(self):
        found = issues.plan(status(row("a", check.GREEN)), [issue(7, "a")])
        self.assertEqual([(a[0], a[2]["number"]) for a in found], [("close", 7)])

    def test_late_keeps_it_open(self):
        self.assertEqual(
            issues.plan(status(row("a", check.YELLOW)), [issue(7, "a")]), []
        )
        self.assertEqual(
            issues.plan(status(row("a", check.UNKNOWN)), [issue(7, "a")]), []
        )

    def test_github_down(self):
        rows = [row("a", check.RED), row("b", check.UNKNOWN), row("c", check.UNKNOWN)]
        self.assertEqual(issues.plan(status(*rows), []), [])

    def test_other_issues_left_alone(self):
        others = [{"number": 3, "body": "a person's"}, issue(4, "gone")]
        self.assertEqual(issues.plan(status(row("a", check.GREEN)), others), [])


class Apply(unittest.TestCase):
    def test_open_and_close(self):
        red = row("a", check.RED, "last run {ago}, but one is expected within 2 h")
        gh = FakeGitHub(issues=[issue(7, "b")])
        issues.apply(
            gh,
            "nixkeeper/status",
            status(red, row("b", check.GREEN)),
            NOW,
            "https://run",
            log=lambda _: None,
        )
        kinds = [d[0] for d in gh.done]
        self.assertEqual(kinds, ["label", "create", "comment", "close"])
        _, title, body, labels = gh.done[1]
        self.assertEqual(title, "a: last run 5.0 h ago, but one is expected within 2 h")
        self.assertIn(issues.MARKER.format("a"), body)
        self.assertIn("[this check](https://run)", body)
        self.assertEqual(labels, ["status"])
        self.assertEqual(issues.row_of({"body": body}), "a")
        self.assertIn("On time again", gh.done[2][2])

    def test_problems(self):
        """status#39, 2026-12-15: a short title, each problem on its line,
        and "Fixed" when they're gone."""
        found = ["extraPackages.gaming: a is gone", "extraPackages.gaming: b is gone"]
        part = {"what": "lists", "state": check.RED, "text": "2 problems"}
        red = {**row("lists", check.RED), "parts": [{**part, "items": found}]}
        self.assertEqual(issues.title(red, NOW), "lists: 2 problems")
        body = issues.body(red, NOW)
        self.assertIn(
            "- 2 problems\n  - extraPackages.gaming: a is gone\n"
            "  - extraPackages.gaming: b is gone",
            body,
        )
        self.assertIn("closes itself once it's fixed.", body)
        clear = {"what": "lists", "state": check.GREEN, "text": "no problems"}
        green = {**red, "state": check.GREEN, "parts": [{**clear, "items": []}]}
        self.assertTrue(
            issues.recovered(green, NOW).startswith("Fixed:\n\n- no problems")
        )

    def test_many_problems(self):
        """Past ITEMS_SHOWN, the rest are counted: GitHub caps a body."""
        found = [f"extraPackages.gaming: p{i} is gone" for i in range(500)]
        part = {"what": "lists", "state": check.RED, "text": "500 problems"}
        red = {**row("lists", check.RED), "parts": [{**part, "items": found}]}
        body = issues.body(red, NOW)
        self.assertIn("p29 is gone", body)
        self.assertNotIn("p30 is gone", body)
        self.assertIn(f"and 470 more, on the [status page]({issues.PAGE})", body)
        # The count says how many there are, past the snapshot's ITEMS_KEPT
        # (205: 30 listed, 175 more; nixkeeper/status#40's review).
        kept = {**part, "items": found[:200], "count": 205}
        body = issues.body({**red, "parts": [kept]}, NOW)
        self.assertIn("and 175 more, on the [status page]", body)
        self.assertIn("(its first 200)", body)
        # However long each one is.
        long = {**part, "items": ["x" * 100_000] * 500}
        body = issues.body({**red, "parts": [long]}, NOW)
        self.assertLess(len(body), 20_000)
        self.assertIn("x" * (check.ITEM_LENGTH - 1) + "…", body)

    def test_refused_in_the_middle(self):
        """GitHub refusing one row's issue leaves the others' to be done."""
        gh = FakeGitHub(
            issues=[issue(7, "c"), issue(8, "d")],
            refuse={"b: last run 5.0 h ago: success", 7},
        )
        said = []
        rows = [
            row("a", check.RED),
            row("b", check.RED),
            row("c", check.GREEN),
            row("d", check.GREEN),
        ]
        with self.assertRaises(issues.Failed) as raised:
            issues.apply(gh, "r", status(*rows), NOW, log=said.append)
        self.assertEqual(
            [d[:2] for d in gh.done if d[0] != "comment"],
            [
                ("label", "status"),
                ("create", "a: last run 5.0 h ago: success"),
                ("close", 8),
            ],
        )
        self.assertEqual(len(raised.exception.failures), 2)
        errors = [s for s in said if s.startswith("::error::")]
        self.assertEqual(len(errors), 2)
        self.assertIn("opening b's issue", errors[0])
        self.assertIn("closing #7 (c)", errors[1])

    def test_dry_run(self):
        gh = FakeGitHub()
        said = []
        found = issues.apply(
            gh, "r", status(row("a", check.RED)), NOW, dry_run=True, log=said.append
        )
        self.assertEqual(len(found), 1)
        self.assertEqual(gh.done, [])
        self.assertTrue(said[0].startswith("opening an issue: a:"))


class Cli(unittest.TestCase):
    def test_writes_status(self):
        with (
            tempfile.TemporaryDirectory() as out,
            mock.patch.dict(
                os.environ,
                {
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "nixkeeper/status",
                    "GITHUB_RUN_ID": "9",
                },
            ),
            mock.patch("builtins.print"),
        ):
            gh = FakeGitHub()
            self.assertEqual(
                cli.main(["check", "--out", out, "--issues"], gh=gh, now=NOW), 0
            )
            with open(os.path.join(out, "status.json")) as f:
                written = json.load(f)
        self.assertEqual(
            written["run"], "https://github.com/nixkeeper/status/actions/runs/9"
        )
        self.assertEqual(written["checkedAt"], NOW.isoformat())
        # Nothing readable: no issue opened.
        self.assertEqual(gh.done, [])

    def check(self, gh):
        """Runs the check with --issues; returns its exit code and the
        status.json it wrote."""
        with (
            tempfile.TemporaryDirectory() as out,
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "nixkeeper/status"}),
            mock.patch("builtins.print"),
        ):
            code = cli.main(["check", "--out", out, "--issues"], gh=gh, now=NOW)
            with open(os.path.join(out, "status.json")) as f:
                return code, json.load(f)

    def test_refused_issue(self):
        """status.json is written before the issues, so the workflow
        publishes it even when one is refused; the run still fails."""
        red = row("a", check.RED)
        gh = FakeGitHub(refuse={issues.title(red, NOW)})
        with mock.patch.object(issues, "plan", return_value=[("open", red)]):
            code, written = self.check(gh)
        self.assertEqual(code, 1)
        self.assertEqual(written["checkedAt"], NOW.isoformat())

    def test_issues_unreadable(self):
        gh = FakeGitHub()
        gh.open_issues = mock.Mock(side_effect=Unavailable("api.github.com: 502"))
        with mock.patch.object(issues, "plan", return_value=[]):
            code, written = self.check(gh)
        self.assertEqual(code, 1)
        self.assertEqual(written["checkedAt"], NOW.isoformat())
