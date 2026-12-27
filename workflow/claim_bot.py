"""Claim bot entry point: apply ``claims`` decisions through a backend.

    uv run -m workflow.claim_bot auto               # from GITHUB_EVENT_NAME (Actions)
    uv run -m workflow.claim_bot comment            # an issue_comment event
    uv run -m workflow.claim_bot sweep              # the hourly expiry sweep
    uv run -m workflow.claim_bot sweep --sim w.db   # against a simulated GitHub
    uv run -m workflow.claim_bot sweep --org obs-rust  # every repo (coordinator tick)

The repo comes from --repo or GITHUB_REPOSITORY, the comment event from
GITHUB_EVENT_PATH. The comment body is only ever read from the event file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from workflow import claims, log, pr_claims
from workflow.gh import GhError, ts
from workflow.model import Comment


def apply(gh, repo: str, number: int, actions: list[tuple], dry_run: bool = False) -> None:
    for action in actions:
        kind, arg = action
        log(f"{repo}#{number}: {kind} {arg if kind != 'comment' else arg[:80]!r}")
        if not dry_run:
            gh.apply_issue(repo, number, action)


def on_comment(gh, repo: str, event: dict, now: datetime, dry_run: bool = False) -> None:
    if "pull_request" in event["issue"]:
        return
    # A caller may subscribe to more than `created`; an edit never re-runs a
    # command (it would re-claim or re-refuse on every typo fix).
    if event.get("action", "created") != "created":
        return
    c = event["comment"]
    comment = Comment(
        c["user"]["login"],
        c["author_association"],
        c["body"] or "",
        ts(c["created_at"]) if isinstance(c["created_at"], str) else c["created_at"],
        c["id"],
    )
    labels = {lbl["name"] for lbl in event["issue"].get("labels", [])}
    if claims.is_bot(comment.author) or not claims.handles(comment.body, labels):
        return
    number = event["issue"]["number"]
    issue = gh.issue(repo, number)
    # The new comment is already in the history; decide as of just before it.
    issue.comments = [x for x in issue.comments if x.id != comment.id]
    # Labels and assignees are those at run time, so leave out what they
    # already reflect: removing an absent label is a 404 that fails the run.
    acts = claims.effective(issue, claims.decide_comment(issue, comment, now))
    apply(gh, repo, number, acts, dry_run)


def on_pull_request(gh, repo: str, event: dict, now: datetime, dry_run: bool = False) -> bool:
    """Check untrusted PR data without executing anything from its branch."""
    if event.get("action") not in {
        "opened",
        "edited",
        "synchronize",
        "ready_for_review",
        "reopened",
    }:
        return
    pr = event["pull_request"]
    if pr.get("state", "open") != "open":
        return
    # The payload is from when the event fired. A run that waited for a
    # runner can start after the merge, which closes the issues the PR fixes:
    # check the live state, or the merged PR gets a false conflict (#36).
    current = gh.issue(repo, pr["number"])
    if current.closed:
        log(f"{repo}#{pr['number']}: closed since the event; nothing to check")
        return True
    # Claims are a voluntary coordination aid, not a merge policy: a PR that
    # closes an unready, unclaimed or someone else's issue gets one advisory
    # note and a check warning, never a failed check or a blocking label.
    reasons = pr_claims.conflicts(gh, repo, pr)
    actions = []
    if pr_claims.LABEL in current.labels:
        actions.append(("label_remove", pr_claims.LABEL))
    if reasons and not any(c.body.startswith(pr_claims.MARKER) for c in current.comments):
        actions.append(
            (
                "comment",
                pr_claims.MARKER
                + "\nClaim note (advisory, does not block merging):\n\n"
                + "\n".join("- " + reason for reason in reasons),
            )
        )
    actions += title_note_actions(repo, pr, current)
    for action in actions:
        try:
            apply(gh, repo, pr["number"], [action], dry_run)
        except GhError as error:
            if action[0] not in {"label_add", "label_remove", "comment", "react", "delete_comment"}:
                raise
            log(f"::warning::{repo}#{pr['number']}: {action[0]} failed: {error}")
    if reasons:
        report(reasons)
    return True


def title_note_actions(repo: str, pr: dict, current) -> list[tuple]:
    """Keep one comment while a closing keyword is only in the title (#38).

    A note, not a conflict: it never fails the check. A fork PR's token
    cannot comment, so the note also goes to the check as a warning.
    """
    refs = pr_claims.title_only(repo, pr)
    notes = [c for c in current.comments if c.body.startswith(pr_claims.TITLE_MARKER)]
    note = pr_claims.title_note(repo, refs) if refs else None
    if note:
        data = note.removeprefix(pr_claims.TITLE_MARKER).strip()
        print(f"::warning title=Closing keyword in the title::{data}", flush=True)
    # The same note stays; a stale one (other issues, or none) goes.
    actions = [("delete_comment", c.id) for c in notes if c.body != note]
    if note and not any(c.body == note for c in notes):
        actions.append(("comment", note))
    return actions


HOW_TO_FIX = (
    "Claims are voluntary and this does not block merging. To coordinate, comment "
    "`Claiming: <plan>` on the issue, or use `Refs #N` for partial work."
)


def report(reasons: list[str]) -> None:
    """Show the advisory claim note on the check itself (#34).

    A fork PR's token cannot label or comment (HTTP 403), so the annotation
    and the step summary are the only places a fork author sees the reasons.
    """
    listed = "\n".join("- " + reason for reason in reasons)
    # Workflow command data: escape % and line breaks, one command per line.
    data = f"{listed}\n\n{HOW_TO_FIX}"
    data = data.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::warning title=Claim note::{data}", flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Claim note (advisory)\n\n{listed}\n\n{HOW_TO_FIX}\n")


def sweep(gh, repo: str, now: datetime, dry_run: bool = False) -> None:
    for number in gh.claimed_issues(repo):
        issue = gh.issue(repo, number)
        apply(gh, repo, number, claims.effective(issue, claims.decide_sweep(issue, now)), dry_run)
    catch_up(gh, repo, now, dry_run)


def catch_up(gh, repo: str, now: datetime, dry_run: bool = False) -> None:
    """Replay commands whose comment event never reached the bot."""
    for number in gh.issues_commented_since(repo, now - claims.CATCH_UP):
        issue = gh.issue(repo, number)
        for c in claims.missed(issue, now):
            issue = gh.issue(repo, number)  # the state the previous replay left
            before = [x for x in issue.comments if x.created < c.created or x.id < c.id]
            issue.comments = [x for x in before if x.id != c.id]
            acts = claims.effective(issue, claims.decide_comment(issue, c, now))
            log(f"{repo}#{number}: replaying comment {c.id} by {c.author}")
            apply(gh, repo, number, acts, dry_run)


def backend(sim: str | None):
    if sim:
        from workflow.sim import SimBackend

        return SimBackend(sim)
    from workflow.gh import GhBackend

    return GhBackend()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["auto", "comment", "pr", "sweep"])
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--org", help="sweep every repo of this org (repos with no caller)")
    ap.add_argument("--sim", help="SQLite world to run against instead of GitHub")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.mode == "auto":
        args.mode = {"issue_comment": "comment", "pull_request": "pr"}.get(
            os.environ.get("GITHUB_EVENT_NAME"), "sweep"
        )
    gh = backend(args.sim)
    now = gh.now if args.sim else datetime.now(timezone.utc)
    if args.mode in {"comment", "pr"}:
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            result = (on_comment if args.mode == "comment" else on_pull_request)(
                gh, args.repo, json.load(f), now, args.dry_run
            )
        if args.mode == "pr" and result is False:
            return 1
    elif args.org:
        # Repos without a claim-bot caller get claims handled here, on the
        # coordinator's tick; repos with one see only no-op replays.
        for repo in gh.repos(args.org):
            sweep(gh, repo, now, args.dry_run)
    else:
        sweep(gh, args.repo, now, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
