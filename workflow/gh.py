"""Production backend: GitHub through the `gh` CLI (GH_TOKEN in CI)."""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from workflow import ghcache, log
from workflow.claims import BOT, CLAIMED, COMMANDS, REACTION, is_bot
from workflow.model import Board, Comment, Field, Issue, Item, LinkedPR

# Few parallel calls: GitHub's secondary (burst) limit trips on concurrency
# long before the hourly points run out, and writes trip it soonest.
READ_WORKERS = 4
WRITE_WORKERS = 3
RED_DAYS = 7


def ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


class GhError(RuntimeError):
    """A failed gh operation, including its endpoint and HTTP status if available."""

    def __init__(self, method: str, path: str, status: int | None, detail: str):
        self.method = method
        self.path = path
        self.status = status
        super().__init__(f"gh kept failing: {method} {path} -> HTTP {status}: {detail}")


def run(args: list[str]) -> str:
    """Retry transient failures; deterministic client errors fail immediately."""
    method = "GET"
    explicit_method = False
    path = " ".join(args[1:4])
    if args[1:2] == ["api"]:
        positional = []
        flags = iter(args[2:])
        for arg in flags:
            if arg in {"-X", "--method"}:
                method = next(flags)
                explicit_method = True
            elif arg in {
                "-H",
                "--header",
                "-f",
                "--raw-field",
                "-F",
                "--field",
                "--input",
                "--jq",
                "-q",
                "--template",
                "-t",
                "--cache",
                "--hostname",
            }:
                next(flags)
            elif not arg.startswith("-"):
                positional.append(arg)
        if positional:
            path = positional[0]
        if not explicit_method and any(
            arg in args for arg in ("-f", "-F", "--field", "--raw-field")
        ):
            method = "POST"
    else:
        method = "CLI"
    for attempt in range(4):
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode == 0:
            return proc.stdout
        match = re.search(r"HTTP (\d{3})", proc.stderr)
        status = int(match[1]) if match else None
        detail = proc.stderr.strip().splitlines()
        error = GhError(method, path, status, detail[-1] if detail else "gh exited without stderr")
        if (status is not None and 400 <= status < 500 and status != 429) or attempt == 3:
            raise error
        print(f"gh failed (try {attempt + 1}): {proc.stderr.strip()}")
        limited = status == 429 or "rate limit" in proc.stderr.lower()
        time.sleep((60 if limited else 5) * 2**attempt)
    raise error


def rest(path: str, paginate: bool = True) -> Any:
    args = ["gh", "api", "-H", "Accept: application/vnd.github+json", path]
    if paginate:
        args[2:2] = ["--paginate", "--slurp"]
    out = json.loads(run(args))
    return [x for page in out for x in page] if paginate else out


def graphql(query: str, **variables: Any) -> dict[str, Any]:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        flag = "-F" if isinstance(value, int) else "-f"
        args += [flag, f"{key}={value}"]
    return json.loads(run(args))["data"]


def only_no_runner(jobs: list[dict]) -> bool:
    """Every job that did not pass got no runner: `cancelled`, no runner and
    no steps, as GitHub reports "The job was not acquired by Runner of type
    hosted even after multiple attempts". Any other failed job is a real
    failure (obs-rust/.github#29)."""
    failed = [j for j in jobs if j.get("conclusion") not in ("success", "skipped", "neutral")]
    return bool(failed) and all(
        j.get("conclusion") == "cancelled" and not j.get("runner_id") and not j.get("steps")
        for j in failed
    )


def human_reviews(nodes: list[dict]) -> int:
    """Reviews by people. Copilot posts "unable to review ... insufficient
    quota" as a review, and counting it hid unreviewed fork PRs from the work
    list (obs-studio#6431, #6482)."""
    return sum(1 for n in nodes if ((n.get("author") or {}).get("__typename")) != "Bot")


INCIDENTS_URL = "https://www.githubstatus.com/api/v2/incidents/unresolved.json"
INCIDENTS_TIMEOUT = 5  # seconds; the work list must not wait on a status page


def github_incidents(fetch: Callable[..., Any] = urllib.request.urlopen) -> list[str] | None:
    """GitHub's unresolved incidents, or None when they cannot be read."""
    try:
        with fetch(INCIDENTS_URL, timeout=INCIDENTS_TIMEOUT) as reply:
            incidents = json.load(reply)["incidents"]
        return [f"{i['name']} ({i['status']})" for i in incidents]
    except (OSError, ValueError, KeyError, TypeError):
        return None


LEASE_REPO = "obs-rust/.github"


class GhBackend:
    # ---- claims -------------------------------------------------------

    def issue(self, repo: str, number: int) -> Issue:
        raw = rest(f"repos/{repo}/issues/{number}", paginate=False)
        comments = []
        for c in rest(f"repos/{repo}/issues/{number}/comments?per_page=100"):
            com = Comment(
                c["user"]["login"],
                c["author_association"],
                c["body"] or "",
                ts(c["created_at"]),
                c["id"],
            )
            command = any(r.match(com.first_line()) for r in COMMANDS)
            if not is_bot(com.author) and command and c.get("reactions", {}).get(REACTION):
                reactions = rest(
                    f"repos/{repo}/issues/comments/{c['id']}/reactions"
                    f"?content={REACTION}&per_page=100"
                )
                com.granted = any(r["user"]["login"] == BOT for r in reactions)
            comments.append(com)
        prs, assigned_at = [], {}
        for ev in rest(f"repos/{repo}/issues/{number}/timeline?per_page=100"):
            if ev.get("event") == "assigned":
                assigned_at[ev["assignee"]["login"]] = ts(ev["created_at"])
            src = (ev.get("source") or {}).get("issue") or {}
            if (
                ev.get("event") == "cross-referenced"
                and src.get("pull_request")
                and src.get("state") == "open"
                and src.get("repository", {}).get("full_name", repo) == repo
            ):
                prs.append(self._pr(repo, src["number"]))
        assignees = [a["login"] for a in raw["assignees"]]
        deps = raw.get("issue_dependencies_summary") or {}
        return Issue(
            number=number,
            closed=raw["state"] == "closed",
            labels={lbl["name"] for lbl in raw["labels"]},
            assignees=assignees,
            comments=comments,
            prs=prs,
            assigned_at={a: t for a, t in assigned_at.items() if a in assignees},
            open_blockers=deps.get("blocked_by", 0),
        )

    def pr_files(self, repo: str, number: int) -> list[str]:
        return [f["filename"] for f in rest(f"repos/{repo}/pulls/{number}/files?per_page=100")]

    def pull_request(self, repo: str, number: int) -> dict:
        return rest(f"repos/{repo}/pulls/{number}", paginate=False)

    def _pr(self, repo: str, number: int) -> LinkedPR:
        pr = rest(f"repos/{repo}/pulls/{number}", paginate=False)
        activity = [ts(pr["created_at"])]
        author = pr["user"]["login"].lower()
        for ev in rest(f"repos/{repo}/issues/{number}/timeline?per_page=100"):
            if ev.get("event") == "committed":
                activity.append(ts(ev["committer"]["date"]))
            elif ev.get("event") in (
                "commented",
                "reviewed",
                "ready_for_review",
                "head_ref_force_pushed",
            ):
                stamp = ev.get("created_at") or ev.get("submitted_at")
                actor = (ev.get("user") or ev.get("actor") or {}).get("login", "")
                if stamp and actor.lower() == author:
                    activity.append(ts(stamp))
        return LinkedPR(number, pr["user"]["login"], activity)

    def claimed_issues(self, repo: str) -> list[int]:
        found = set()
        for query in ("assignee=*", f"labels={CLAIMED}"):
            for i in rest(f"repos/{repo}/issues?state=open&{query}&per_page=100"):
                if "pull_request" not in i:
                    found.add(i["number"])
        return sorted(found)

    def issues_commented_since(self, repo: str, since: datetime) -> list[int]:
        stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return sorted(
            i["number"]
            for i in rest(f"repos/{repo}/issues?state=open&since={stamp}&per_page=100")
            if "pull_request" not in i and i["comments"]
        )

    def apply_issue(self, repo: str, number: int, action: tuple) -> None:
        kind, arg = action
        base = ["gh", "issue", "edit", str(number), "--repo", repo]
        cmd = {
            # PR label writes require pull-requests:write even on the issues REST endpoint.
            "label_add": [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{repo}/issues/{number}/labels",
                "-f",
                f"labels[]={arg}",
            ],
            "label_remove": [
                "gh",
                "api",
                "-X",
                "DELETE",
                f"repos/{repo}/issues/{number}/labels/{quote(str(arg), safe='')}",
            ],
            "assign": base + ["--add-assignee", arg],
            "unassign": base + ["--remove-assignee", arg],
            "react": [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{repo}/issues/comments/{arg}/reactions",
                "-f",
                f"content={REACTION}",
            ],
            "comment": [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{repo}/issues/{number}/comments",
                "-f",
                f"body={arg}",
            ],
            "delete_comment": ["gh", "api", "-X", "DELETE", f"repos/{repo}/issues/comments/{arg}"],
        }[kind]
        try:
            run(cmd)
        except GhError as error:
            # The label or assignee is already gone: the issue is in the state
            # the bot wants, and the actions after this one must still run.
            if kind in {"label_remove", "unassign", "delete_comment"} and error.status == 404:
                print(f"{repo}#{number}: {kind} {arg!r} already done (HTTP 404)")
                return
            raise

    # ---- leases -------------------------------------------------------

    def create_lease(self, key: str, owner: str, now: datetime) -> bool:
        """Create refs/leases/<key>. GitHub refuses an existing ref (422),
        which is what makes a lease atomic."""
        head = rest(f"repos/{LEASE_REPO}/commits/HEAD", paginate=False)
        commit = json.loads(
            run(
                [
                    "gh",
                    "api",
                    "-X",
                    "POST",
                    f"repos/{LEASE_REPO}/git/commits",
                    "-f",
                    f"message={json.dumps({'owner': owner, 'at': now.isoformat()})}",
                    "-f",
                    f"tree={head['commit']['tree']['sha']}",
                ]
            )
        )
        proc = subprocess.run(
            [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{LEASE_REPO}/git/refs",
                "-f",
                f"ref=refs/leases/{key}",
                "-f",
                f"sha={commit['sha']}",
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return True
        if "already exists" in proc.stdout + proc.stderr:
            return False
        raise RuntimeError(f"create lease {key}: {proc.stderr.strip()}")

    def leases(self, key: str = "") -> dict[str, tuple[str, datetime]]:
        # Only the org inventory needs every commit. For take/done GitHub
        # matches prefixes, so discard sibling refs before loading metadata.
        refs = rest(f"repos/{LEASE_REPO}/git/matching-refs/leases/{quote(key)}", paginate=False)
        out = {}
        for ref in refs:
            if key and ref["ref"] != f"refs/leases/{key}":
                continue
            commit = rest(f"repos/{LEASE_REPO}/git/commits/{ref['object']['sha']}", paginate=False)
            try:
                meta = json.loads(commit["message"])
                out[ref["ref"].removeprefix("refs/leases/")] = (meta["owner"], ts(meta["at"]))
            except (ValueError, KeyError):
                continue
        return out

    def delete_lease(self, key: str) -> None:
        # A retry could delete a new holder's lease if the first delete
        # succeeded but its response was lost. Report the error instead.
        path = f"repos/{LEASE_REPO}/git/refs/leases/{quote(key)}"
        proc = subprocess.run(["gh", "api", "-X", "DELETE", path], capture_output=True, text=True)
        if proc.returncode:
            match = re.search(r"HTTP (\d{3})", proc.stderr)
            status = int(match[1]) if match else None
            # Another coordinator may have removed the expired ref first.
            if status in (404, 422) and key not in self.leases(key):
                return
            raise GhError("DELETE", path, status, proc.stderr.strip())

    # ---- board --------------------------------------------------------

    queued: set[str] = set()  # repos whose default branch has a merge queue

    def items(self, org: str) -> list[Item]:
        self.queued = set()
        repos = self._repos(org)
        with ThreadPoolExecutor(READ_WORKERS) as pool:
            return [
                i for chunk in pool.map(lambda r: self._repo_items(org, r), repos) for i in chunk
            ]

    def repos(self, org: str) -> list[str]:
        self.queued = set()
        return [f"{org}/{r}" for r in self._repos(org)]

    def _repos(self, org: str) -> list[str]:
        repos, cursor = [], None
        while True:
            d = graphql(
                """query($o: String!, $c: String) { organization(login: $o) {
                  repositories(first: 100, after: $c, isArchived: false) {
                    pageInfo { hasNextPage endCursor } nodes { name mergeQueue { id } } } } }""",
                o=org,
                **({"c": cursor} if cursor else {}),
            )["organization"]["repositories"]
            # Private advisory forks never reach the public board.
            repos += [n["name"] for n in d["nodes"] if "-ghsa-" not in n["name"]]
            self.queued |= {n["name"] for n in d["nodes"] if n["mergeQueue"]}
            if not d["pageInfo"]["hasNextPage"]:
                return repos
            cursor = d["pageInfo"]["endCursor"]

    def _paged(
        self, org: str, repo: str, connection: str, fields: str, volatile: str = ""
    ) -> list[dict]:
        def fetch(args: str, cursor: str | None) -> dict:
            return graphql(
                f"""query($o: String!, $r: String!, $c: String) {{
                  repository(owner: $o, name: $r) {{
                    {connection}(first: 50, after: $c, {args}) {{
                      pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }} }} }}""",
                o=org,
                r=repo,
                **({"c": cursor} if cursor else {}),
            )["repository"][connection]

        nodes, fetched = ghcache.read(org, repo, connection, fields, fetch, volatile)
        log(f"{repo} {connection}: {fetched} fetched, {len(nodes)} cached")
        return nodes

    def _repo_items(self, org: str, repo: str) -> list[Item]:
        common = (
            "id number title state createdAt updatedAt closedAt author { login } "
            "labels(first: 30) { nodes { name } } assignees(first: 5) { nodes { login } }"
        )
        issues = self._paged(
            org,
            repo,
            "issues",
            common
            + """
            issueDependenciesSummary { blockedBy } subIssuesSummary { total }
            closedByPullRequestsReferences(first: 10, includeClosedPrs: false) {
              nodes { isInMergeQueue } }""",
            volatile="states: OPEN",
        )
        prs = self._paged(
            org,
            repo,
            "pullRequests",
            common
            + """
            isDraft isInMergeQueue mergeQueueEntry { state } mergeStateStatus reviewDecision reviews(first: 20) { nodes { author { __typename } } }
            commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }""",
            volatile="states: OPEN",
        )
        out = []
        for n in issues:
            out.append(
                self._item(
                    repo,
                    n,
                    "issue",
                    open_blockers=(n["issueDependenciesSummary"] or {}).get("blockedBy", 0),
                    sub_issues=(n["subIssuesSummary"] or {}).get("total", 0),
                    linked_prs_in_queue=[
                        p["isInMergeQueue"] for p in n["closedByPullRequestsReferences"]["nodes"]
                    ],
                )
            )
        for n in prs:
            commits = n["commits"]["nodes"]
            rollup = (commits[0]["commit"]["statusCheckRollup"] or {}) if commits else {}
            out.append(
                self._item(
                    repo,
                    n,
                    "pr",
                    draft=n["isDraft"],
                    in_queue=n["isInMergeQueue"],
                    queue_state=(n.get("mergeQueueEntry") or {}).get("state", ""),
                    merge_state=n["mergeStateStatus"],
                    review_decision=n.get("reviewDecision") or "",
                    checks=rollup.get("state", ""),
                    reviews=human_reviews(n["reviews"]["nodes"]),
                    merge_queue=repo in self.queued,
                )
            )
        return out

    @staticmethod
    def _item(repo: str, n: dict, kind: str, **extra: Any) -> Item:
        return Item(
            n["id"],
            repo,
            n["number"],
            kind,
            n["state"],
            ts(n["createdAt"]),
            ts(n["updatedAt"]),
            ts(n["closedAt"]),
            {lbl["name"] for lbl in n["labels"]["nodes"]},
            [a["login"] for a in n["assignees"]["nodes"]],
            author=(n.get("author") or {}).get("login", ""),
            title=n["title"],
            **extra,
        )

    def check_counts(self, repo: str, number: int) -> tuple[int, int, int]:
        """(passed, failed, running) over the head commit's check runs and
        commit statuses."""
        full = repo if "/" in repo else f"obs-rust/{repo}"
        sha = rest(f"repos/{full}/pulls/{number}", paginate=False)["head"]["sha"]
        runs = rest(f"repos/{full}/commits/{sha}/check-runs?per_page=100", paginate=False)[
            "check_runs"
        ]
        statuses = rest(f"repos/{full}/commits/{sha}/status", paginate=False)["statuses"]
        passed = failed = pending = 0
        for r in runs:
            if r["status"] != "completed":
                pending += 1
            elif r["conclusion"] in ("success", "neutral", "skipped"):
                passed += 1
            else:
                failed += 1
        for st in statuses:
            state = st["state"]
            pending += state == "pending"
            passed += state == "success"
            failed += state in ("failure", "error")
        return passed, failed, pending

    def _failed_pushes(self, org: str) -> dict[str, dict]:
        """Each repo's latest finished push run on the default branch, if it
        failed in the last RED_DAYS. Older failures are dormant copies of
        upstream repos, not a master anyone is merging into."""
        cached = getattr(self, "_failed_pushes_cache", None)
        if cached is not None:
            return cached

        def failed(repo: str) -> dict | None:
            meta = rest(f"repos/{org}/{repo}", paginate=False)
            runs = rest(
                f"repos/{org}/{repo}/actions/runs?branch={meta['default_branch']}"
                "&event=push&status=completed&per_page=1",
                paginate=False,
            )
            latest = runs.get("workflow_runs") or []
            if not latest or latest[0]["conclusion"] != "failure":
                return None
            age = datetime.now(timezone.utc) - ts(latest[0]["created_at"])
            return latest[0] if age < timedelta(days=RED_DAYS) else None

        def jobs(repo: str, run: dict) -> list[dict]:
            page = rest(
                f"repos/{org}/{repo}/actions/runs/{run['id']}/jobs?per_page=100", paginate=False
            )
            # More jobs than one page: not all seen, so it stays a red master.
            return page["jobs"] if page["total_count"] <= len(page["jobs"]) else []

        repos = self._repos(org)
        with ThreadPoolExecutor(READ_WORKERS) as pool:
            runs = {r: run for r, run in zip(repos, pool.map(failed, repos)) if run}
            for (repo, run), run_jobs in zip(
                runs.items(), pool.map(lambda kv: jobs(*kv), runs.items())
            ):
                run["only_no_runner"] = only_no_runner(run_jobs)
        self._failed_pushes_cache = runs
        return runs

    def red_branches(self, org: str) -> list[str]:
        """Repos whose latest push run failed, except a run that only lacked a
        runner: no PR broke that one (no_runner_runs)."""
        return [r for r, run in self._failed_pushes(org).items() if not run["only_no_runner"]]

    def no_runner_runs(self, org: str) -> dict[str, int]:
        """Repo to run id, for a latest push run that failed only because jobs
        got no runner."""
        return {
            r: run["id"] for r, run in self._failed_pushes(org).items() if run["only_no_runner"]
        }

    def incidents(self) -> list[str] | None:
        return github_incidents()

    def board(self, org: str, number: int) -> Board:
        item_ids: dict[str, str] = {}
        values: dict[str, dict[str, str]] = {}
        cursor = None
        while True:
            d = graphql(
                """query($o: String!, $n: Int!, $c: String) {
                  organization(login: $o) { projectV2(number: $n) { id
                    fields(first: 50) { nodes {
                      ... on ProjectV2SingleSelectField { id name dataType options { id name } }
                      ... on ProjectV2Field { id name dataType } } }
                    items(first: 100, after: $c) {
                      pageInfo { hasNextPage endCursor }
                      nodes { id
                        content { ... on Issue { id } ... on PullRequest { id } }
                        fieldValues(first: 20) { nodes {
                          ... on ProjectV2ItemFieldSingleSelectValue {
                            name field { ... on ProjectV2FieldCommon { name } } }
                          ... on ProjectV2ItemFieldDateValue {
                            date field { ... on ProjectV2FieldCommon { name } } } } } } } } } }""",
                o=org,
                n=number,
                **({"c": cursor} if cursor else {}),
            )["organization"]["projectV2"]
            for node in d["items"]["nodes"]:
                cid = (node.get("content") or {}).get("id")
                if not cid:
                    continue
                item_ids[cid] = node["id"]
                vals = values.setdefault(cid, {})
                for fv in node["fieldValues"]["nodes"]:
                    name = (fv.get("field") or {}).get("name")
                    value = fv.get("name") or fv.get("date")
                    if name and value:
                        vals[name] = value
            if not d["items"]["pageInfo"]["hasNextPage"]:
                break
            cursor = d["items"]["pageInfo"]["endCursor"]
        fields = {}
        for f in d["fields"]["nodes"]:
            if f.get("name"):
                fields[f["name"]] = Field(
                    f["id"],
                    f["name"],
                    f["dataType"],
                    {o["name"]: o["id"] for o in f.get("options", [])},
                )
        return Board(d["id"], fields, item_ids, values)

    def ensure_fields(self, board: Board, ops: list[tuple]) -> None:
        from workflow.board import STATUS_HELP

        def option(name: str, oid: str | None = None) -> str:
            desc = STATUS_HELP.get(name, "")
            head = f'id: "{oid}", ' if oid else ""
            return f'{{{head}name: "{name}", color: GRAY, description: "{desc}"}}'

        for op in ops:
            if op[0] == "create_field":
                _, name, kind, options = op
                opts = (
                    f", singleSelectOptions: [{', '.join(option(o) for o in options)}]"
                    if options
                    else ""
                )
                graphql(
                    f"""mutation($p: ID!) {{ createProjectV2Field(input: {{
                    projectId: $p, dataType: {kind}, name: "{name}"{opts} }}) {{
                    projectV2Field {{ ... on ProjectV2FieldCommon {{ id }} }} }} }}""",
                    p=board.id,
                )
            else:
                _, name, lacking = op
                field = board.fields[name]
                # Existing options keep their ids, so no item loses its value.
                kept = [option(n, oid) for n, oid in field.options.items()]
                graphql(
                    f"""mutation($f: ID!) {{ updateProjectV2Field(input: {{
                    fieldId: $f, singleSelectOptions: [{", ".join(kept + [option(o) for o in lacking])}]
                    }}) {{ projectV2Field {{ ... on ProjectV2FieldCommon {{ id }} }} }} }}""",
                    f=field.id,
                )

    def apply_board(self, board: Board, ops: list[tuple]) -> dict[str, int]:
        per_item: dict[str, list[tuple]] = {}
        for op in ops:
            per_item.setdefault(op[1], []).append(op)
        counts = {"added": 0, "changed": 0, "failed": 0}

        def one(cid: str, item_ops: list[tuple]) -> tuple[int, int]:
            added = changed = 0
            item_id = board.item_ids.get(cid)
            for op in item_ops:
                if op[0] == "add":
                    item_id = graphql(
                        """mutation($p: ID!, $c: ID!) { addProjectV2ItemById(
                          input: {projectId: $p, contentId: $c}) { item { id } } }""",
                        p=board.id,
                        c=cid,
                    )["addProjectV2ItemById"]["item"]["id"]
                    added = 1
                    continue
                field = board.fields[op[2]]
                if op[0] == "clear":
                    graphql(
                        """mutation($p: ID!, $i: ID!, $f: ID!) {
                      clearProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i,
                        fieldId: $f}) { projectV2Item { id } } }""",
                        p=board.id,
                        i=item_id,
                        f=field.id,
                    )
                elif field.type == "DATE":
                    graphql(
                        """mutation($p: ID!, $i: ID!, $f: ID!, $d: Date!) {
                      updateProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i,
                        fieldId: $f, value: {date: $d}}) { projectV2Item { id } } }""",
                        p=board.id,
                        i=item_id,
                        f=field.id,
                        d=op[3],
                    )
                else:
                    graphql(
                        """mutation($p: ID!, $i: ID!, $f: ID!, $o: String!) {
                      updateProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i,
                        fieldId: $f, value: {singleSelectOptionId: $o}}) {
                        projectV2Item { id } } }""",
                        p=board.id,
                        i=item_id,
                        f=field.id,
                        o=field.options[op[3]],
                    )
                changed = 1
            return added, changed

        with ThreadPoolExecutor(WRITE_WORKERS) as pool:
            futures = [pool.submit(one, cid, item_ops) for cid, item_ops in per_item.items()]
            for future in as_completed(futures):
                try:
                    added, changed = future.result()
                    counts["added"] += added
                    counts["changed"] += changed and not added
                except RuntimeError:
                    counts["failed"] += 1
        return counts
