"""Give an issue to whoever writes `/claim` on it, and free the ones that went quiet.

Run by .github/workflows/claims.yml: once for every new comment on an issue, and on a schedule for the
deadlines and for pull requests without an assignment. It never closes anything.

Try it without writing anything: DRY_RUN=1 GH_TOKEN=$(gh auth token) python .github/claim_bot.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta

REPO = os.environ.get("GITHUB_REPOSITORY", "NAMAN-VERMA-02/wirecheck")
LIMIT = 2  # open issues per person
REMIND_AFTER = timedelta(days=5)
FREE_AFTER_REMINDER = timedelta(days=2)
RULE_START = "2026-12-26T00:00:00Z"  # issues assigned before the bot existed get the full time from here

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
BOT = "github-actions"
FREE_ISSUES = f"https://github.com/{REPO}/issues?q=is%3Aissue+state%3Aopen+no%3Aassignee+label%3A%22good+first+issue%22%2C%22help+wanted%22"
COMMAND = re.compile(r"^[ \t]*/(claim|unclaim)\b", re.MULTILINE | re.IGNORECASE)
ASKS = re.compile(
    r"\bassign\b.{0,20}\b(me|this|it)\b|\b(i['’]?d like|i would like|i want|can i|could i|may i|i['’]?ll|i will|let me)\b"
    r".{0,40}\b(take|work|fix|claim|pick|handle|do|try|contribute)\b|\btaking this\b|\bi can (take|work on|fix) (this|it)\b",
    re.IGNORECASE,
)


def gh(*args: str, body: dict | None = None):
    cmd = ["gh", "api", *args] + (["--input", "-"] if body is not None else [])
    run = subprocess.run(
        cmd, input=json.dumps(body) if body is not None else None, capture_output=True, text=True, encoding="utf-8"
    )
    if run.returncode:
        raise RuntimeError(f"gh api {args[:3]}: {run.stderr.strip()}")
    return json.loads(run.stdout) if run.stdout.strip() else None


def write(method: str, path: str, body: dict):
    """The only way this script changes anything."""
    if os.environ.get("DRY_RUN"):
        print("would", method, path, json.dumps(body, ensure_ascii=False))
        return None
    return gh("-X", method, f"repos/{REPO}/{path}", body=body)


def say(number: int, text: str, marker: str = "") -> None:
    write("POST", f"issues/{number}/comments", {"body": text + (f"\n\n<!-- claim-bot:{marker} -->" if marker else "")})


def when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


# ----------------------------------------------------------------- comments
def on_comment(event: dict) -> None:
    number, comment = event["issue"]["number"], event["comment"]
    user, text = comment["user"]["login"], comment["body"] or ""
    if "pull_request" in event["issue"] or event["issue"]["state"] != "open" or comment["user"]["type"] == "Bot":
        return
    command = COMMAND.search(text)
    trusted = comment["author_association"] in TRUSTED
    if not command and (trusted or not ASKS.search(text)):
        return
    # Ask again: the event is a snapshot, somebody else may have been faster.
    holders = [a["login"] for a in gh(f"repos/{REPO}/issues/{number}")["assignees"]]

    if not command:
        hint = f"hint:{user}"
        seen = gh("--paginate", f"repos/{REPO}/issues/{number}/comments?per_page=100")
        if not holders and not any(f"<!-- claim-bot:{hint} -->" in (c["body"] or "") for c in seen):
            say(number, f"@{user}, write `/claim` in a comment here and the issue is yours right away.", hint)
    elif command[1].lower() == "unclaim":
        if user in holders:
            write("DELETE", f"issues/{number}/assignees", {"assignees": [user]})
            say(number, f"Thanks for saying so, @{user}. This issue is free again.")
    elif user in holders:
        say(number, f"It is already yours, @{user}.")
    elif holders:
        say(number, f"@{user}, @{holders[0]} is already working on this one. These are free: {FREE_ISSUES}")
    else:
        claim(number, user, trusted)


def claim(number: int, user: str, trusted: bool) -> None:
    mine = gh(f"repos/{REPO}/issues?state=open&assignee={user}&per_page=100")
    mine = [f"#{i['number']}" for i in mine if "pull_request" not in i]
    if len(mine) >= LIMIT and not trusted:
        say(
            number,
            f"@{user}, you already have {' and '.join(mine)}. Two at a time, so that there is something left for "
            "others. Finish one, or give one back with `/unclaim` there, then claim this one.",
        )
        return
    done = write("POST", f"issues/{number}/assignees", {"assignees": [user]})
    names = [a["login"] for a in done["assignees"]] if done else [user]
    if user not in names:
        say(number, f"@{user}, GitHub did not let me assign you. A maintainer will do it by hand.")
        return
    if len(names) > 1:  # two people in the same second: the one who sees both steps back
        write("DELETE", f"issues/{number}/assignees", {"assignees": [user]})
        other = next(n for n in names if n != user)
        say(number, f"@{user}, @{other} was a moment faster. These are free: {FREE_ISSUES}")
        return
    say(
        number,
        f"It is yours, @{user}. Please open a pull request with `Closes #{number}` within 7 days, a draft is fine. "
        "Need more time or stuck? A comment here is enough and the 7 days start again. `/unclaim` gives it back.",
    )


# ----------------------------------------------------------------- schedule
ISSUES = """query($owner:String!,$name:String!,$endCursor:String){repository(owner:$owner,name:$name){
issues(states:OPEN,first:50,after:$endCursor,filterBy:{assignee:"*"}){pageInfo{hasNextPage endCursor}nodes{number
assignees(first:10){nodes{login}}
timelineItems(last:100,itemTypes:[ASSIGNED_EVENT,CROSS_REFERENCED_EVENT,ISSUE_COMMENT]){nodes{__typename
...on AssignedEvent{createdAt assignee{...on User{login}}}
...on CrossReferencedEvent{source{...on PullRequest{state closedAt author{login}}}}
...on IssueComment{createdAt body author{login}}}}}}}}"""
PULLS = """query($owner:String!,$name:String!,$endCursor:String){repository(owner:$owner,name:$name){
pullRequests(states:OPEN,first:50,after:$endCursor){pageInfo{hasNextPage endCursor}nodes{number authorAssociation
author{login __typename}comments(last:100){nodes{body}}
closingIssuesReferences(first:10){nodes{number state assignees(first:10){nodes{login}}}}}}}}"""


def nodes(query: str, kind: str) -> list[dict]:
    owner, name = REPO.split("/")
    fields = ["-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
    pages = gh("graphql", "--paginate", "--slurp", *fields)
    return [node for page in pages for node in page["data"]["repository"][kind]["nodes"]]


def next_step(user: str, timeline: list[dict], now: datetime) -> str:
    """ "remind", "free" or "" for one person on one issue."""
    clock, reminded = when(RULE_START), None
    for item in timeline:
        login = ((item.get("author") or {}).get("login")) or ""
        if item["__typename"] == "AssignedEvent":
            if (item["assignee"] or {}).get("login") == user:
                clock = max(clock, when(item["createdAt"]))
        elif item["__typename"] == "IssueComment":
            if login == user:
                clock = max(clock, when(item["createdAt"]))
            elif login == BOT and f"<!-- claim-bot:reminder:{user} -->" in item["body"]:
                reminded = when(item["createdAt"])
        elif item["source"] and (item["source"]["author"] or {}).get("login") == user:
            if item["source"]["state"] == "OPEN":
                return ""
            clock = max(clock, when(item["source"]["closedAt"]))  # one part is done, the next one gets full time
    if reminded and reminded > clock:
        return "free" if now - reminded >= FREE_AFTER_REMINDER else ""
    return "remind" if now - clock >= REMIND_AFTER else ""


def sweep(now: datetime) -> None:
    owner = REPO.split("/")[0]
    for issue in nodes(ISSUES, "issues"):
        number = issue["number"]
        for user in (a["login"] for a in issue["assignees"]["nodes"]):
            step = "" if user == owner else next_step(user, issue["timelineItems"]["nodes"], now)
            if step == "remind":
                say(
                    number,
                    f"@{user}, are you still on this one? A comment or a draft pull request is enough to keep it. "
                    "Otherwise it is free for others in 2 days.",
                    f"reminder:{user}",
                )
            elif step == "free":
                write("DELETE", f"issues/{number}/assignees", {"assignees": [user]})
                say(number, f"No news here, so this issue is free again. @{user}, you can `/claim` it any time.")
    for pull in nodes(PULLS, "pullRequests"):
        note_missing_claim(pull)


def note_missing_claim(pull: dict) -> None:
    author = pull["author"] or {}
    issues = [i for i in pull["closingIssuesReferences"]["nodes"] if i["state"] == "OPEN"]
    holders = {i["number"]: [a["login"] for a in i["assignees"]["nodes"]] for i in issues}
    if author.get("__typename") != "User" or pull["authorAssociation"] in TRUSTED or not issues:
        return
    if any(author["login"] in names for names in holders.values()):
        return
    if any("<!-- claim-bot:unclaimed -->" in c["body"] for c in pull["comments"]["nodes"]):
        return
    number, names = next(iter(holders.items()))
    text = f"@{author['login']}, #{number} is not assigned to you. "
    if names:
        text += f"@{names[0]} is working on it, so this may be double work. A maintainer will have a look."
    else:
        text += f"Please write `/claim` on #{number}, then this pull request can be reviewed."
    say(pull["number"], text, "unclaimed")


if __name__ == "__main__":
    if os.environ.get("GITHUB_EVENT_NAME") == "issue_comment":
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            on_comment(json.load(f))
    else:
        sweep(datetime.now(UTC))
