"""The bot in .github/claim_bot.py, with GitHub replaced by a small fake."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

BOT = Path(__file__).parents[1] / ".github" / "claim_bot.py"
pytestmark = pytest.mark.skipif(not BOT.exists(), reason="the bot is not part of the source package")
NOW = datetime(2027, 1, 20, tzinfo=UTC)


@pytest.fixture
def bot(monkeypatch):
    spec = importlib.util.spec_from_file_location("claim_bot", BOT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("DRY_RUN", raising=False)
    mod.assigned, mod.comments = {7: [], 8: [], 9: []}, []  # issue -> people, and (number, text)

    def gh(*args, body=None):
        if args[0] == "-X":
            number, what = args[2].split("/issues/")[1].split("/")
            people = mod.assigned.get(int(number), [])
            if what == "comments":
                mod.comments.append((int(number), body["body"]))
            elif args[1] == "POST":
                people += body["assignees"]
            else:
                people.remove(body["assignees"][0])
            return {"assignees": [{"login": p} for p in people]}
        if "assignee=" in args[0]:
            user = args[0].split("assignee=")[1].split("&")[0]
            return [{"number": n} for n, people in mod.assigned.items() if user in people]
        if "--paginate" in args:
            return [{"body": text} for _, text in mod.comments]
        return {"assignees": [{"login": p} for p in mod.assigned[int(args[0].rsplit("/", 1)[1])]]}

    monkeypatch.setattr(mod, "gh", gh)
    return mod


def comment(text, user="ana", number=7, kind="User", association="NONE", **issue):
    who = {"login": user, "type": kind}
    return {
        "issue": {"number": number, "state": "open", **issue},
        "comment": {"user": who, "body": text, "author_association": association},
    }


@pytest.mark.parametrize("text", ["/claim", "  /Claim please", "I would add a test for tuples.\n/claim"])
def test_claim_assigns_a_free_issue(bot, text):
    bot.on_comment(comment(text))
    assert bot.assigned[7] == ["ana"]
    assert "It is yours, @ana" in bot.comments[-1][1] and "Closes #7" in bot.comments[-1][1]


def test_claim_does_not_take_an_issue_from_somebody(bot):
    bot.assigned[7] = ["bo"]
    bot.on_comment(comment("/claim"))
    assert bot.assigned[7] == ["bo"] and "@bo is already working" in bot.comments[-1][1]


def test_third_issue_is_refused_until_one_is_given_back(bot):
    bot.assigned.update({8: ["ana"], 9: ["ana"]})
    bot.on_comment(comment("/claim"))
    assert bot.assigned[7] == [] and "#8 and #9" in bot.comments[-1][1]
    bot.on_comment(comment("/unclaim", number=8))
    bot.on_comment(comment("/claim"))
    assert bot.assigned == {7: ["ana"], 8: [], 9: ["ana"]}


def test_unclaim_by_somebody_else_changes_nothing(bot):
    bot.assigned[7] = ["bo"]
    bot.on_comment(comment("/unclaim"))
    assert bot.assigned[7] == ["bo"]


def test_the_slower_of_two_people_steps_back(bot, monkeypatch):
    real = bot.gh

    def slow(*args, body=None):
        if args[0] == "-X" and args[1] == "POST" and args[2].endswith("assignees"):
            bot.assigned[7].insert(0, "bo")
        return real(*args, body=body)

    monkeypatch.setattr(bot, "gh", slow)
    bot.on_comment(comment("/claim"))
    assert bot.assigned[7] == ["bo"] and "@bo was a moment faster" in bot.comments[-1][1]


def test_asking_in_words_gets_one_hint_and_no_assignment(bot):
    for text in ("Hi, I'd like to work on this!", "I’ll take this and add a test.", "Could you assign it to me?"):
        bot.on_comment(comment(text))
    assert bot.assigned[7] == [] and len(bot.comments) == 1 and "`/claim`" in bot.comments[0][1]


@pytest.mark.parametrize(
    "event",
    [
        comment("The example also fails on 3.12."),
        comment("> /claim\nWhat does this do?"),
        comment("see docs/claim for details"),
        comment("I would like to work on this", association="OWNER"),
        comment("/claim", kind="Bot"),
        comment("/claim", state="closed"),
        comment("/claim", pull_request={}),
    ],
)
def test_other_comments_get_no_answer(bot, event):
    bot.on_comment(event)
    assert bot.comments == [] and bot.assigned[7] == []


def ago(days):
    return (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def assigned(days, user="ana"):
    return {"__typename": "AssignedEvent", "createdAt": ago(days), "assignee": {"login": user}}


def said(days, user="ana", body="still on it"):
    return {"__typename": "IssueComment", "createdAt": ago(days), "author": {"login": user}, "body": body}


def reminder(days, user="ana"):
    return said(days, "github-actions", f"still there? <!-- claim-bot:reminder:{user} -->")


def pull(state, days=None, user="ana"):
    source = {"state": state, "closedAt": ago(days) if days is not None else None, "author": {"login": user}}
    return {"__typename": "CrossReferencedEvent", "source": source}


@pytest.mark.parametrize(
    "timeline, step",
    [
        ([assigned(4)], ""),
        ([assigned(5)], "remind"),
        ([assigned(6), reminder(1)], ""),
        ([assigned(7), reminder(2)], "free"),
        ([assigned(9), reminder(4), said(3)], ""),  # an answer starts the time again
        ([assigned(19), reminder(14), said(13)], "remind"),  # ... and later there is a new reminder
        ([assigned(9), reminder(4), said(3, "bo")], "free"),  # somebody else's comment does not
        ([assigned(9), reminder(4, "bo")], "remind"),  # nor does a reminder for an earlier holder
        ([assigned(30), pull("OPEN")], ""),
        ([assigned(30), pull("OPEN", user="bo")], "remind"),
        ([assigned(30), pull("MERGED", 3)], ""),  # one part merged, time for the next part
        ([assigned(30), pull("CLOSED", 6)], "remind"),
        ([assigned(30), {"__typename": "CrossReferencedEvent", "source": {}}], "remind"),  # an issue, not a PR
    ],
)
def test_deadline(bot, timeline, step):
    assert bot.next_step("ana", timeline, NOW) == step


def test_issues_from_before_the_bot_get_the_full_time(bot):
    old = {"__typename": "AssignedEvent", "createdAt": "2026-11-01T00:00:00Z", "assignee": {"login": "ana"}}
    assert bot.next_step("ana", [old], bot.when(bot.RULE_START) + timedelta(days=4)) == ""


def test_sweep_frees_a_quiet_issue_and_leaves_the_owner_alone(bot, monkeypatch):
    issues = [
        {
            "number": n,
            "assignees": {"nodes": [{"login": user}]},
            "timelineItems": {"nodes": [assigned(9, user), reminder(3, user)]},
        }
        for n, user in ((7, "ana"), (8, bot.REPO.split("/")[0]))
    ]
    bot.assigned.update({7: ["ana"], 8: [bot.REPO.split("/")[0]]})
    monkeypatch.setattr(bot, "nodes", lambda query, kind: issues if kind == "issues" else [])
    bot.sweep(NOW)
    assert bot.assigned[7] == [] and len(bot.assigned[8]) == 1 and [n for n, _ in bot.comments] == [7]


@pytest.mark.parametrize(
    "holders, seen, association, words",
    [
        ([], "", "NONE", "write `/claim` on #7"),
        (["bo"], "", "CONTRIBUTOR", "@bo is working on it"),
        (["ana"], "", "NONE", None),
        ([], "<!-- claim-bot:unclaimed -->", "NONE", None),
        ([], "", "OWNER", None),
    ],
)
def test_note_on_a_pull_request_without_an_assignment(bot, holders, seen, association, words):
    issue = {"number": 7, "state": "OPEN", "assignees": {"nodes": [{"login": h} for h in holders]}}
    bot.note_missing_claim(
        {
            "number": 50,
            "author": {"login": "ana", "__typename": "User"},
            "authorAssociation": association,
            "comments": {"nodes": [{"body": seen}]},
            "closingIssuesReferences": {"nodes": [issue]},
        }
    )
    assert [n for n, _ in bot.comments] == ([50] if words else [])
    assert words is None or words in bot.comments[0][1]


def test_dry_run_writes_nothing(bot, monkeypatch, capsys):
    monkeypatch.setenv("DRY_RUN", "1")
    bot.on_comment(comment("/claim"))
    assert bot.assigned[7] == [] and bot.comments == [] and "would POST issues/7/assignees" in capsys.readouterr().out
