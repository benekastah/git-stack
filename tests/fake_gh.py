#!/usr/bin/env python3
"""Stands in for the gh CLI in tests.

Keeps pull requests and the calls it got in the JSON file at $FAKE_GH_STATE,
and fails for commands whose first argument is listed in its "fail" key, for
opening pull requests of the branches in its "fail_heads" key, and for editing
the pull requests numbered in its "fail_edits" key; "edited" lists the pull
requests it changed, in order. A pull
request's "author" is "me", the gh user, unless it says otherwise (None for a
deleted account).

GitHub's stacks of pull requests are in its "stacks" key, each a "number" and
the "prs" in it, bottom first; "next_stack" is the next one's number, so,
as on GitHub, none is reused. Without a "stacks" key, the repository doesn't
have them, so the stacks API is Not Found, and with a true "no_stack_field"
key, GraphQL doesn't even know pull requests' stack field, like GitHub
Enterprise without them.

A pull request's "baseChanges" are its timeline's base changes, as GraphQL
gives them. Changing its base adds one, a "previousRefName" and a
"createdAt" from the "clock" key, a count of the base changes so far, as a
timestamp. A merged pull request's "mergedAt" is earlier than any of them
unless it says otherwise.
"""

import json
import os
import re
import sys
from collections.abc import Callable
from typing import Any

PR_FIELDS = (
    "number",
    "state",
    "isDraft",
    "isCrossRepository",
    "headRefOid",
    "baseRefName",
    "mergeCommit",
    "mergedAt",
)


def opt(args: list[str], name: str) -> str:
    """The value of the `name value` option in args."""
    return args[args.index(name) + 1]


def opt_value(args: list[str], key: str) -> str:
    """The value of the -f key=value argument in args."""
    return next(a for a in args if a.startswith(f"{key}=")).removeprefix(f"{key}=")


class GhError(Exception):
    """gh fails, printing the message."""


def respond(args: list[str], state: dict[str, Any]) -> str | None:
    """Handle the gh command args, updating state. Return what gh would print, or None."""
    if args[:2] == ["api", "graphql"]:
        return respond_graphql(args, state)
    path = next((a for a in args if "/stacks" in a), None)
    if args[0] == "api" and path is not None:
        return stacks_api(path, state)
    if args[0] == "api" and "user" in args:
        return "me"
    sys.exit(f"fake gh: unexpected {args}")


def respond_graphql(args: list[str], state: dict[str, Any]) -> str:
    prs: list[dict[str, Any]] = state["prs"]
    query = opt_value(args, "query")
    if "pullRequests(baseRefName: $base, states: MERGED" in query:
        base = opt_value(args, "base")
        nodes = [{"number": p["number"]} for p in prs if p["baseRefName"] == base and p["state"] == "MERGED"]
        return json.dumps({"data": {"repository": {"pullRequests": {"nodes": nodes[:1]}}}})
    if "search(" in query:
        return open_pull_requests(opt_value(args, "q"), prs)
    if "pullRequest(number: $number)" in query:
        return pull_request(int(opt_value(args, "number")), prs)
    if "pullRequest(number:" in query or 'pullRequests(baseRefName: "' in query:
        if " stack {" in query and "stacks" not in state and state.get("no_stack_field"):
            raise GhError("gh: Field 'stack' doesn't exist on type 'PullRequest'")
        return pull_requests_by_number(args, query, state)
    return pull_requests_by_ref(args, query, prs)


def open_pull_requests(q: str, prs: list[dict[str, Any]]) -> str:
    """The open pull requests of the author the search q names ("@me" is
    "me", the gh user), all on one page."""
    author = re.search(r"author:(\S+)", q)
    login = "me" if author is None or author[1] == "@me" else author[1]
    theirs = [p for p in prs if p["state"] == "OPEN" and p.get("author", "me") == login]
    nodes = [
        {**{k: p[k] for k in ("number", "headRefName", "baseRefName", "isCrossRepository")}, "author": {"login": login}}
        for p in theirs
    ]
    search = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
    repository = {"defaultBranchRef": {"name": "main"}}
    return json.dumps({"data": {"viewer": {"login": "me"}, "repository": repository, "search": search}})


def pull_request(number: int, prs: list[dict[str, Any]]) -> str:
    """Pull request number, as a lookup of one by number gets it, or
    GraphQL's error if there's none. An author of None is a deleted account."""
    pr = next((p for p in prs if p["number"] == number), None)
    if pr is None:
        raise GhError(f"gh: Could not resolve to a PullRequest with the number of {number}.")
    author = pr.get("author", "me")
    node = {
        **{k: pr[k] for k in ("number", "state", "headRefName", "baseRefName", "isCrossRepository")},
        "author": None if author is None else {"login": author},
    }
    repository = {"defaultBranchRef": {"name": "main"}, "pullRequest": node}
    return json.dumps({"data": {"viewer": {"login": "me"}, "repository": repository}})


def pull_requests_by_number(args: list[str], query: str, state: dict[str, Any]) -> str:
    """The fields query asks for of the pull requests it names by number. Of
    a stack, all of them, whichever query asks for."""
    prs: list[dict[str, Any]] = state["prs"]
    by_alias: dict[str, Any] = {}
    for alias, variable, fields in re.findall(
        r"(\w+): pullRequest\(number: \$(\w+)\) \{ (.*?) \}(?= \w+: pullRequests?\(| \}(?: \w+: viewer \{ login \})?\s*\}$)",
        query,
    ):
        number = int(opt_value(args, variable))
        pr = next((p for p in prs if p["number"] == number), None)
        by_alias[alias] = None if pr is None else {f: field_of(pr, f, state) for f in top_level(fields)}
    for alias, literal in re.findall(r'(\w+): pullRequests\(baseRefName: ("(?:[^"\\]|\\.)*")', query):
        base = json.loads(literal)
        nodes = [{"number": pr["number"]} for pr in prs if pr["baseRefName"] == base and pr["state"] == "OPEN"]
        by_alias[alias] = {"nodes": nodes[:1]}
    data: dict[str, Any] = {"repository": by_alias}
    if viewer := re.search(r"(\w+): viewer \{ login \}", query):
        data[viewer[1]] = {"login": "me"}
    return json.dumps({"data": data})


def top_level(fields: str) -> list[str]:
    """The names of the fields in fields, without their arguments or
    subfields."""
    depth = 0
    flat = ""
    for c in fields:
        depth += c in "({["
        if depth == 0:
            flat += c
        depth -= c in ")}]"
    return flat.split()


def field_of(pr: dict[str, Any], name: str, state: dict[str, Any]) -> object:
    """pr's field name, as GraphQL gives it."""
    if name == "author":
        author = pr.get("author", "me")
        return None if author is None else {"login": author}
    if name == "id":
        return f"PR_{pr['number']}"
    if name == "url":
        return f"https://github.com/acme/widgets/pull/{pr['number']}"
    if name == "stack":
        return stack_of(pr["number"], state)
    if name == "timelineItems":
        return {"nodes": pr.get("baseChanges", [])}
    if name == "isInMergeQueue":
        return pr.get(name, False)
    if name == "latestOpinionatedReviews":
        return {"nodes": [{"state": review} for review in pr.get(name, [])], "pageInfo": {"hasNextPage": False}}
    if name in ("reviewDecision", "mergeStateStatus"):
        return pr.get(name, "UNKNOWN" if name == "mergeStateStatus" else None)
    if name == "isDraft":
        return pr.get(name, False)
    return pr.get(name, "")


def stack_of(number: int, state: dict[str, Any]) -> object:
    """The stack that pull request number is in, as GraphQL gives it, or None."""
    for stack in state.get("stacks", []):
        if number in stack["prs"]:
            states = {p["number"]: p["state"] for p in state["prs"]}
            nodes = [
                {"position": i + 1, "pullRequest": {"number": n, "state": states[n]}}
                for i, n in enumerate(stack["prs"])
            ]
            return {"number": stack["number"], "entries": {"nodes": nodes}}
    return None


def stacks_api(path: str, state: dict[str, Any]) -> str | None:
    """Handle a call to the stacks REST API's path."""
    if "stacks" not in state:
        raise GhError("gh: Not Found (HTTP 404)")
    if "?pull_request=" in path:
        return stacks_of(int(path.rpartition("=")[2]), state)
    if path.endswith("/unstack"):
        unstack(int(path.split("/")[-2]), state)
        return None
    return link_stack(path, json.loads(read_stdin())["pull_requests"], state)


def stacks_of(number: int, state: dict[str, Any]) -> str:
    """The stacks pull request number is in, as the REST API lists them."""
    stacks = [stack for stack in state["stacks"] if number in stack["prs"]]
    return json.dumps(
        [{"number": stack["number"], "pull_requests": [{"number": n} for n in stack["prs"]]} for stack in stacks]
    )


def unstack(number: int, state: dict[str, Any]) -> None:
    """Take the open pull requests out of stack number, dropping it if that
    leaves none."""
    stack = next(stack for stack in state["stacks"] if stack["number"] == number)
    merged = {p["number"] for p in state["prs"] if p["state"] == "MERGED"}
    stack["prs"] = [n for n in stack["prs"] if n in merged]
    state["stacks"] = [stack for stack in state["stacks"] if stack["prs"]]


def link_stack(path: str, numbers: list[int], state: dict[str, Any]) -> str:
    """Make a stack of numbers (POST .../stacks), or add them to the top of
    one (POST .../stacks/<number>/add), checking what GitHub would."""
    if any(n in stack["prs"] for stack in state["stacks"] for n in numbers):
        raise GhError("gh: Validation Failed (HTTP 422): a pull request is already in a stack")
    match = re.search(r"/stacks/(\d+)/add$", path)
    if match is None:
        if len(numbers) < 2:
            raise GhError("gh: Validation Failed (HTTP 422): a stack needs two pull requests")
        # Like GitHub's, a stack's number is never reused.
        number = state.get("next_stack", 1000)
        state["next_stack"] = number + 1
        stack = {"number": number, "prs": numbers}
        state["stacks"].append(stack)
    else:
        stack = next((stack for stack in state["stacks"] if stack["number"] == int(match.group(1))), None)
        if stack is None:
            raise GhError("gh: Not Found (HTTP 404)")
        stack["prs"].extend(numbers)
    return json.dumps({"number": stack["number"], "pull_requests": [{"number": n} for n in stack["prs"]]})


def pull_requests_by_ref(args: list[str], query: str, prs: list[dict[str, Any]]) -> str:
    """The pull requests of the branches query names, and the default branch."""
    found: dict[str, Any] = {"id": "REPO_ID", "defaultBranchRef": {"name": "main"}}
    for alias in re.findall(r"(\w+): defaultBranchRef", query):
        found[alias] = found["defaultBranchRef"]
    for alias in re.findall(r"(\w+): id\b", query):
        found[alias] = found["id"]
    connections = [
        (alias, ref_field, variable, False)
        for alias, ref_field, variable in re.findall(r"(\w+): pullRequests\((headRefName|baseRefName): \$(\w+)", query)
    ]
    connections.extend(
        (alias, "headRefName", variable, True)
        for alias, variable in re.findall(r"(\w+): ref\(qualifiedName: \$(\w+)", query)
    )
    for alias, ref_field, variable, associated in connections:
        repository = f"{opt_value(args, 'owner')}/{opt_value(args, 'name')}"
        ref = opt_value(args, variable).removeprefix("refs/heads/") if associated else opt_value(args, variable)
        states: list[str] = ["OPEN"] if associated else []
        if match := re.search(rf"\b{alias}: pullRequests\([^)]*states: (\$?\w+)", query):
            selected = match[1]
            states = json.loads(opt_value(args, selected[1:])) if selected.startswith("$") else [selected]
        # Newest first, taking higher numbers as newer.
        matching = sorted(
            (
                p
                for p in prs
                if p[ref_field] == ref
                and (
                    not associated
                    or p["state"] == "OPEN"
                    and p.get("headRepository", repository if not p["isCrossRepository"] else "") == repository
                )
                and (not states or p["state"] in states)
            ),
            key=lambda p: p["number"],
            reverse=True,
        )
        if "pageInfo { hasNextPage endCursor }" in query:
            connection = r"ref\([^)]*\) \{ associatedPullRequests" if associated else "pullRequests"
            cursor = re.search(rf"\b{alias}: {connection}\([^)]*after: \$(\w+)", query)
            key = (cursor[1] if cursor else "after") + "="
            start = int(next((a.removeprefix(key) for a in args if a.startswith(key)), "0"))
            end = start + 10
            found[alias] = {
                "nodes": [
                    {
                        "isDraft": False,
                        "mergedAt": "",
                        "repository": {"nameWithOwner": p.get("baseRepository", repository)},
                        **{k: p[k] for k in PR_FIELDS if k in p},
                        **{
                            k: field_of(p, k, {})
                            for k in (
                                "isInMergeQueue",
                                "reviewDecision",
                                "mergeStateStatus",
                                "latestOpinionatedReviews",
                            )
                            if k in query
                        },
                    }
                    for p in matching[start:end]
                ],
                "pageInfo": {"hasNextPage": end < len(matching), "endCursor": str(end)},
            }
        else:
            found[alias] = {
                "nodes": [
                    {"isDraft": False, "mergedAt": "", **{k: p[k] for k in PR_FIELDS if k in p}} for p in matching
                ]
            }
        if associated:
            found[alias] = {"associatedPullRequests": found[alias]}
    return json.dumps({"data": {"repository": found}})


def create_pull_requests(request: dict[str, Any], state: dict[str, Any]) -> str:
    data = {}
    errors = []
    for alias, value in request["variables"].items():
        assert value["repositoryId"] == "REPO_ID"
        if value["headRefName"] in state.get("fail_heads", []):
            data[alias] = None
            errors.append({"message": "fake gh: failing as asked", "path": [alias]})
            continue
        number = max((p["number"] for p in state["prs"]), default=0) + 1
        state["prs"].append(
            {
                "number": number,
                "state": "OPEN",
                "isCrossRepository": False,
                "headRefName": value["headRefName"],
                "headRefOid": "",
                "baseRefName": value["baseRefName"],
                "mergeCommit": None,
                "title": value["title"],
                "body": value["body"],
                "isDraft": value["draft"],
                "maintainerCanModify": value.get("maintainerCanModify", False),
            }
        )
        data[alias] = {"pullRequest": selected(state["prs"][-1], request["query"], "createPullRequest", state)}
    return json.dumps({"data": data, **({"errors": errors} if errors else {})})


def selected(pr: dict[str, Any], query: str, mutation: str, state: dict[str, Any]) -> dict[str, object]:
    """The fields of pr that query's mutations of that name select, as GitHub answers them."""
    selection = re.search(rf"\{{ pullRequest \{{ (.*?) \}} \}}(?= \w+: {mutation}| \}}$)", query)
    assert selection is not None, query
    return {f: field_of(pr, f, state) for f in top_level(selection[1])}


def update_pull_requests(request: dict[str, Any], state: dict[str, Any]) -> str:
    data = {}
    errors = []
    for alias, value in request["variables"].items():
        pr = next(p for p in state["prs"] if f"PR_{p['number']}" == value["pullRequestId"])
        number = pr["number"]
        try:
            if number in state.get("fail_edits", []):
                raise GhError("fake gh: failing as asked")
            if "baseRefName" in value:
                retarget(pr, value["baseRefName"], state)
            if "body" in value:
                pr["body"] = value["body"]
            state.setdefault("edited", []).append(number)
            data[alias] = {"pullRequest": selected(pr, request["query"], "updatePullRequest", state)}
        except GhError as e:
            errors.append({"path": [alias], "message": str(e)})
            data[alias] = None
    return json.dumps({"data": data, **({"errors": errors} if errors else {})})


def close_pull_requests(request: dict[str, Any], state: dict[str, Any]) -> str:
    data = {}
    errors = []
    for alias, value in request["variables"].items():
        pr = next(p for p in state["prs"] if f"PR_{p['number']}" == value["pullRequestId"])
        if pr["number"] in state.get("fail_edits", []):
            errors.append({"path": [alias], "message": "fake gh: failing as asked"})
            data[alias] = None
            continue
        close(pr, state)
        data[alias] = {"pullRequest": selected(pr, request["query"], "closePullRequest", state)}
    return json.dumps({"data": data, **({"errors": errors} if errors else {})})


def close(pr: dict[str, Any], state: dict[str, Any]) -> None:
    pr["state"] = "CLOSED"
    state.setdefault("closed", []).append(pr["number"])


def mutate(request: dict[str, Any], state: dict[str, Any]) -> str:
    """Answer a batch of one kind of pull request mutation (handlers looked up as it runs, so a test
    can patch them)."""
    handlers = {
        "createPullRequest": create_pull_requests,
        "updatePullRequest": update_pull_requests,
        "closePullRequest": close_pull_requests,
    }
    mutation = re.search(r": (\w+)\(", request["query"])
    assert mutation is not None, request["query"]
    return handlers[mutation[1]](request, state)


def retarget(pr: dict[str, Any], base: str, state: dict[str, Any]) -> None:
    if any(pr["number"] in stack["prs"] for stack in state.get("stacks", [])):
        raise GhError("Cannot change the base branch because the pull request is part of a stack.")
    state["clock"] = state.get("clock", 0) + 1
    pr.setdefault("baseChanges", []).append(
        {"previousRefName": pr["baseRefName"], "createdAt": timestamp(state["clock"])}
    )
    pr["baseRefName"] = base


def timestamp(tick: int) -> str:
    """A GitHub timestamp, tick seconds into the fake's day."""
    return f"2026-01-01T{tick // 3600:02d}:{tick // 60 % 60:02d}:{tick % 60:02d}Z"


# Reads what gh was given on standard input, for the command run() is
# running; only called for a command that reads it, as gh would.
_stdin: Callable[[], bytes] = bytes


def read_stdin() -> str:
    """Standard input exactly as given, UTF-8, as gh reads it: no \r\n is
    turned into \n, so the tests see any that git-stack sends."""
    return _stdin().decode("utf-8")


def run(args: list[str], stdin: Callable[[], bytes] = bytes) -> tuple[int, bytes, bytes]:
    """`gh <args>` with stdin, against the state at $FAKE_GH_STATE: its exit
    status, stdout and stderr. The tests' gh fixture runs it in their own
    process, rather than starting Python for each gh command (see main)."""
    global _stdin
    _stdin = stdin
    path = os.environ["FAKE_GH_STATE"]
    with open(path) as f:
        state = json.load(f)
    state["calls"].append(args)
    failing = args[0] in state["fail"]
    error = "fake gh: failing as asked" if failing else None
    out = None
    if not failing:
        try:
            if args[:2] == ["api", "graphql"] and "--input" in args:
                request = json.loads(read_stdin())
                query = request["query"]
                if query.startswith("query"):
                    fields = [
                        entry
                        for key, value in request["variables"].items()
                        for entry in ("-f", f"{key}={json.dumps(value) if isinstance(value, list) else value}")
                    ]
                    read_args = [*fields, "-f", f"query={query}"]
                    # Keep selections visible to tests for both GraphQL transports.
                    state["calls"][-1] = [*args, *read_args]
                    out = respond_graphql(read_args, state)
                else:
                    out = mutate(request, state)
            else:
                out = respond(args, state)
        except GhError as e:
            error = str(e)
    with open(path, "w") as f:
        json.dump(state, f)
    if error is not None:
        return 1, b"", error.encode("utf-8") + b"\n"
    if "--input" in args and args[:2] == ["api", "graphql"] and out and "errors" in json.loads(out):
        return 1, out.encode("utf-8") + b"\n", b"fake gh: failing as asked\n"
    # As UTF-8, as gh writes, whatever the locale's encoding.
    return 0, b"" if out is None else out.encode("utf-8") + b"\n", b""


def main() -> None:
    """gh, as a command (see tests.helpers.install_command), for the tests
    that run git-stack as a process of its own."""
    status, out, err = run(sys.argv[1:], sys.stdin.buffer.read)
    sys.stdout.buffer.write(out)
    sys.stderr.buffer.write(err)
    sys.exit(status)


if __name__ == "__main__":
    main()
