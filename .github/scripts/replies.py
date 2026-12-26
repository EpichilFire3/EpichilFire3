"""Tell the owner when somebody else comments on one of their projects or in a thread they joined elsewhere.

    python3 .github/scripts/replies.py                                          # report what is new since the last run
    python3 .github/scripts/replies.py --since 2026-12-18T14:00:00Z             # report from a given time
    python3 .github/scripts/replies.py --since 2026-12-18T14:00:00Z --dry-run   # print the report, post nothing

It reads two kinds of thread: every issue and pull request of the owner's public repositories, and every public issue
and pull request elsewhere that the owner opened or commented on. New comments, reviews and, in the owner's
repositories, new issues and pull requests are reported. The owner's own and bots' are not.

A report is one comment on the inbox issue of this repository, which mentions the owner, so GitHub notifies them. The
issue is made on the first report. The time window starts an hour before the last successful run, because search lags
behind the threads, and each report carries hidden ids, so nothing is reported twice.

What others wrote is shown as code and links go through redirect.github.com: the report then mentions nobody else and
leaves no backlink on their threads.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

OWNER = "EpichilFire3"
INBOX = f"{OWNER}/{OWNER}"
WORKFLOW = "replies.yml"
TITLE = "Replies inbox"
BOT = "github-actions[bot]"
OVERLAP = timedelta(hours=1)
FIRST_WINDOW = timedelta(days=1)  # when no run has succeeded yet
BATCH = 50  # items in one report comment
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def gh(*arguments: str, attempts: int = 1) -> Any:
    """The JSON that one gh api call prints. A call that keeps failing stops the run with gh's own message."""
    for attempt in range(1, attempts + 1):
        result = subprocess.run(["gh", "api", *arguments], capture_output=True, text=True)
        if result.returncode == 0:
            return json.loads(result.stdout) if result.stdout.strip() else None
        if attempt < attempts:
            time.sleep(5 * attempt)
    sys.exit(f"gh api {arguments[0]} failed:\n{result.stderr.strip()}")


def read(path: str, **query: str) -> list[dict[str, Any]]:
    """Every item of a listing or a search, over all its pages."""
    fields = [part for name, value in query.items() for part in ("-f", f"{name}={value}")]
    pages = gh(path, "-X", "GET", "--paginate", "--slurp", "-f", "per_page=100", *fields, attempts=3)
    return [item for page in pages for item in (page["items"] if isinstance(page, dict) else page)]


def read_threads(since: str) -> list[tuple[str, dict[str, Any], bool]]:
    """(repository, issue or pull request, whether the repository is the owner's), for each updated since then."""
    threads = {}
    for repo in read(f"users/{OWNER}/repos"):
        if not repo["fork"] and repo["has_issues"]:
            for thread in read(f"repos/{repo['full_name']}/issues", state="all", since=since):
                threads[thread["id"]] = (repo["full_name"], thread, True)
    for role in ("commenter", "author"):
        for thread in read("search/issues", q=f"{role}:{OWNER} -user:{OWNER} is:public updated:>={since}"):
            threads[thread["id"]] = (thread["repository_url"].split("/repos/")[1], thread, False)
    return list(threads.values())


def read_replies(repo: str, thread: dict[str, Any], own: bool, since: str) -> list[dict[str, Any]]:
    """What others added to one thread since then."""
    number = thread["number"]
    found = [("comment", item) for item in read(f"repos/{repo}/issues/{number}/comments", since=since)]
    if own:
        found.append(("opened", thread))
    if "pull_request" in thread:
        found += [("line", item) for item in read(f"repos/{repo}/pulls/{number}/comments", since=since)]
        found += [("review", item) for item in read(f"repos/{repo}/pulls/{number}/reviews") if item["body"]]
    replies = []
    for kind, item in found:
        user, when = item["user"] or {"login": "ghost", "type": "User"}, item.get("created_at") or item.get("submitted_at")
        if when and when >= since and user["login"] != OWNER and user["type"] != "Bot":
            replies.append({"key": f"{kind}-{item['id']}", "when": when, "who": user["login"], "url": item["html_url"],
                            "text": item["body"], "thread": f"{repo}#{number}: {thread['title']}"})
    return replies


def code(text: str | None, limit: int) -> str:
    """The text as one line of inline code, where mentions, references and markup do nothing."""
    line = " ".join((text or "").replace("`", "'").split()) or "(no text)"
    return f"`{line[:limit - 3] + '...' if len(line) > limit else line}`"


def render(replies: list[dict[str, Any]]) -> str:
    lines = [f"@{OWNER} {len(replies)} new {'reply' if len(replies) == 1 else 'replies'}", ""]
    for reply in replies:
        url = reply["url"].replace("https://github.com/", "https://redirect.github.com/", 1)
        lines.append(f"- {code(reply['who'], 50)} on [{code(reply['thread'], 150)}]({url}), {reply['when'][:16]}Z"
                     f" <!-- seen: {reply['key']} -->\n  {code(reply['text'], 300)}")
    return "\n".join(lines)


def find_inbox() -> int | None:
    """The inbox issue's number. Closing the issue does not retire it."""
    made = read(f"repos/{INBOX}/issues", state="all", creator=BOT)
    return min((issue["number"] for issue in made if issue["title"] == TITLE), default=None)


def make_inbox() -> int:
    body = ("New comments on my projects, and in threads I joined elsewhere, are reported here by the Replies workflow"
            " (`.github/workflows/replies.yml`).")
    return gh(f"repos/{INBOX}/issues", "-f", f"title={TITLE}", "-f", f"body={body}")["number"]


def read_start() -> str:
    """An hour before the last successful run, or a day ago when there is none."""
    runs = gh(f"repos/{INBOX}/actions/workflows/{WORKFLOW}/runs?status=success&per_page=1", attempts=3)["workflow_runs"]
    if runs:
        start = datetime.strptime(runs[0]["created_at"], STAMP) - OVERLAP
    else:
        start = datetime.now(timezone.utc) - FIRST_WINDOW
    return start.strftime(STAMP)


def main() -> None:
    parser = argparse.ArgumentParser(description="Report new comments by others to the inbox issue.")
    parser.add_argument("--since", help="report from this UTC time, as 2026-12-18T14:00:00Z")
    parser.add_argument("--dry-run", action="store_true", help="print the report and post nothing")
    arguments = parser.parse_args()
    if arguments.since:
        datetime.strptime(arguments.since, STAMP)  # a malformed time stops here
    since = arguments.since or read_start()

    threads = read_threads(since)
    for repo, count in sorted(Counter(repo for repo, _, _ in threads).items()):
        print(f"{repo}: {count} threads updated", file=sys.stderr)
    replies = [reply for repo, thread, own in threads for reply in read_replies(repo, thread, own, since)]
    inbox = find_inbox()
    reports = read(f"repos/{INBOX}/issues/{inbox}/comments", since=since) if inbox else []
    seen = {key for report in reports if report["user"]["login"] == BOT
            for key in re.findall(r"<!-- seen: ([a-z]+-\d+) -->", report["body"])}
    fresh = sorted((reply for reply in replies if reply["key"] not in seen), key=lambda reply: reply["when"])

    for start in range(0, len(fresh), BATCH):
        report = render(fresh[start : start + BATCH])
        if arguments.dry_run:
            print(report)
            continue
        inbox = inbox or make_inbox()
        gh(f"repos/{INBOX}/issues/{inbox}/comments", "-f", f"body={report}")
    print(f"{len(threads)} threads updated since {since}, {len(replies)} replies, {len(fresh)} new", file=sys.stderr)


if __name__ == "__main__":
    main()
