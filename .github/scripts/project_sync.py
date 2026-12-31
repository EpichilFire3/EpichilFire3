"""Keep the roadmap board (github.com/users/EpichilFire3/projects/1) in step with the issues of every repository in REPOS.

    python3 .github/scripts/project_sync.py            # sync every issue of every repository
    python3 .github/scripts/project_sync.py --dry-run  # print what would change, write nothing

For each issue it adds the issue to the board if it is not there and sets three fields: Status (Done when closed, In
Progress when open and labelled `in-progress`, Todo otherwise), Start (the day it was opened) and End (the day it was
closed, cleared while it is open). Days are UTC dates. A field that already holds the right value is not written again.
Board items from repositories outside REPOS are left alone.

An issue filed after the work it records says when the work was done, in a hidden line of its body:
`<!-- epf3:worked start=2026-12-18 end=2026-12-24 -->`. For such an issue Start and End are those two days (End once the
issue is closed), so the board shows the work on the days it happened. The dates GitHub itself shows are not changed.

The board is read once, a page of items per GraphQL query, and each repository's issues in one `gh issue list`. The
writes go out as GraphQL mutations under aliases, BATCH to a request: the adds first, then the field writes.

It calls the `gh` CLI, so it runs wherever `gh` is logged in with the `project` scope. In GitHub Actions the workflow's
own token cannot write a user's project, so `GH_TOKEN` there is the `PROJECT_TOKEN` secret: a token of the board's
owner with read access to the repositories' issues and read and write access to projects.
"""

import argparse
import json
import re
import subprocess
import sys
from typing import Any

OWNER = "EpichilFire3"
NUMBER = 1  # the board's number under its owner
REPOS = [
    "EpichilFire3/jsonrag",
    "EpichilFire3/epf3-skills",
    "EpichilFire3/cachewise",
    "EpichilFire3/natspeak",
    "EpichilFire3/panini-website",
]
BATCH = 20  # mutations in one GraphQL request; GitHub refused 50 once with RESOURCE_LIMITS_EXCEEDED
WORKED = re.compile(r"<!-- epf3:worked start=(\d{4}-\d{2}-\d{2}) end=(\d{4}-\d{2}-\d{2}) -->")  # see the module docstring

BOARD = """
query($owner: String!, $number: Int!, $after: String) {
  user(login: $owner) {
    projectV2(number: $number) {
      id
      fields(first: 50) {
        nodes {
          ... on ProjectV2FieldCommon { id name }
          ... on ProjectV2SingleSelectField { options { id name } }
        }
      }
      items(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          content { ... on Issue { number repository { nameWithOwner } } }
          fieldValues(first: 30) {
            nodes {
              ... on ProjectV2ItemFieldDateValue { date field { ... on ProjectV2FieldCommon { name } } }
              ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } }
            }
          }
        }
      }
    }
  }
}
"""

Key = tuple[str, int]  # (repository, issue number)


def errors_of(output: str) -> str:
    """The errors of a GraphQL response, one line each with where and why; empty when there are none."""
    try:
        errors = json.loads(output).get("errors") or []
    except (json.JSONDecodeError, AttributeError):
        return ""
    return "\n".join(f"{error.get('type')} at {error.get('path')}: {error.get('message')}" for error in errors)


def gh(*arguments: str) -> Any:
    """The JSON that one gh command prints. A failed command stops the run with gh's own message."""
    result = subprocess.run(["gh", *arguments], capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"gh {arguments[0]} {arguments[1]} failed:\n{errors_of(result.stdout) or result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def read_board() -> tuple[str, dict[str, dict[str, Any]], dict[Key, dict[str, Any]]]:
    """The board's id, its fields by name and its issue items by (repository, number), with the values they hold."""
    project, fields, items, after = "", {}, {}, None
    while True:
        page = ["api", "graphql", "-f", f"query={BOARD}", "-f", f"owner={OWNER}", "-F", f"number={NUMBER}"]
        if after:
            page += ["-f", f"after={after}"]
        board = gh(*page)["data"]["user"]["projectV2"]
        project = board["id"]
        fields = {field["name"]: field for field in board["fields"]["nodes"] if field}
        for node in board["items"]["nodes"]:
            content = node["content"] or {}
            if "number" not in content:
                continue  # a draft or a pull request
            held = {"id": node["id"], "Status": None, "Start": None, "End": None}
            for value in node["fieldValues"]["nodes"]:
                name = (value.get("field") or {}).get("name")
                if name in held:
                    held[name] = value.get("date") or value.get("name")
            items[(content["repository"]["nameWithOwner"], content["number"])] = held
        if not board["items"]["pageInfo"]["hasNextPage"]:
            return project, fields, items
        after = board["items"]["pageInfo"]["endCursor"]


def read_issues(repo: str) -> list[dict[str, Any]]:
    keys = "id,number,state,createdAt,closedAt,labels,body"
    return gh("issue", "list", "--repo", repo, "--state", "all", "--limit", "5000", "--json", keys)


def want(issue: dict[str, Any]) -> dict[str, str | None]:
    """The values the board should hold for the issue."""
    labels = {label["name"] for label in issue["labels"]}
    if issue["state"] == "CLOSED":
        status = "Done"
    else:
        status = "In Progress" if "in-progress" in labels else "Todo"
    closed = issue["closedAt"] if issue["state"] == "CLOSED" else None
    start, end = issue["createdAt"][:10], closed[:10] if closed else None
    worked = WORKED.search(issue.get("body") or "")
    if worked:
        start, end = worked.group(1), worked.group(2) if closed else None
    return {"Status": status, "Start": start, "End": end}


def mutate(calls: list[str], failures: list[str]) -> list[Any]:
    """Run the mutation fields under aliases, BATCH to a request, and return each one's result in order: None for a
    call that failed, whose error goes on failures. A refused call does not stop the others."""
    results = []
    for start in range(0, len(calls), BATCH):
        chunk = calls[start : start + BATCH]
        body = "\n".join(f"m{index}: {call}" for index, call in enumerate(chunk))
        result = subprocess.run(["gh", "api", "graphql", "-f", f"query=mutation {{\n{body}\n}}"],
                                capture_output=True, text=True)
        try:
            data = json.loads(result.stdout).get("data") or {}
        except (json.JSONDecodeError, AttributeError):
            data = {}
        if result.returncode != 0:
            failures.append(errors_of(result.stdout) or result.stderr.strip())
        results += [data.get(f"m{index}") for index in range(len(chunk))]
    return results


def literal(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid GraphQL string literal


def field_write(project: str, item: str, field: dict[str, Any], value: str | None) -> str:
    target = f"projectId: {literal(project)}, itemId: {literal(item)}, fieldId: {literal(field['id'])}"
    if value is None:
        return f"clearProjectV2ItemFieldValue(input: {{{target}}}) {{ clientMutationId }}"
    if "options" in field:
        option = next(option["id"] for option in field["options"] if option["name"] == value)
        typed = f"singleSelectOptionId: {literal(option)}"
    else:
        typed = f"date: {literal(value)}"
    return f"updateProjectV2ItemFieldValue(input: {{{target}, value: {{{typed}}}}}) {{ clientMutationId }}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Keep the roadmap board in step with the issues of REPOS.")
    parser.add_argument("--dry-run", action="store_true", help="print what would change and write nothing")
    arguments = parser.parse_args()
    project, fields, items = read_board()
    issues = {(repo, issue["number"]): issue for repo in REPOS for issue in read_issues(repo)}

    missing = [key for key in issues if key not in items]
    failures: list[str] = []
    if missing and not arguments.dry_run:
        calls = [
            f"addProjectV2ItemById(input: {{projectId: {literal(project)}, contentId: {literal(issues[key]['id'])}}})"
            " { item { id } }"
            for key in missing
        ]
        for key, added in zip(missing, mutate(calls, failures)):
            if added and added.get("item"):  # GitHub can answer an add with no item; the next run adds it
                items[key] = {"id": added["item"]["id"], "Status": None, "Start": None, "End": None}

    changes: dict[Key, list[str]] = {key: ["added"] for key in missing if key in items or arguments.dry_run}
    changes |= {key: ["add refused"] for key in missing if key not in changes}  # its fields wait for the next run
    writes: list[tuple[Key, str, str]] = []  # (issue, what changes, mutation)
    for key, issue in issues.items():
        held = items.get(key)
        if held is None and not arguments.dry_run:
            continue
        held = held or {"id": "", "Status": None, "Start": None, "End": None}
        for name, value in want(issue).items():
            if held[name] != value:
                writes.append((key, f"{name}={value or 'cleared'}", field_write(project, held["id"], fields[name], value)))
    done = mutate([call for _, _, call in writes], failures) if writes and not arguments.dry_run else []
    for index, (key, change, _) in enumerate(writes):
        refused = not arguments.dry_run and done[index] is None
        changes.setdefault(key, []).append(f"{change} refused" if refused else change)

    for (repo, number), changed in changes.items():
        print(f"{repo}#{number}: {', '.join(changed)}")
    applied = sum(1 for changed in changes.values() if any(not part.endswith("refused") for part in changed))
    verb = "would change" if arguments.dry_run else "changed"
    print(f"{len(issues)} issues in {len(REPOS)} repositories, {applied} {verb}, board {NUMBER} of {OWNER}",
          file=sys.stderr)
    if failures:
        sys.exit("some writes failed:\n" + "\n".join(failures))

if __name__ == "__main__":
    main()
