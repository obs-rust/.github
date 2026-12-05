"""PR claim validation through the same backend as issue-comment events."""

import unittest
from unittest.mock import Mock, patch

from workflow import claim_bot, coordinator, pr_claims
from workflow.sim import World

R = "obs-studio"


class PrEvents:
    """A simulated world and the PR events the claim bot gets."""

    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.shutdown)
        self.w.gh.pr_files = Mock(return_value=["rust/obs-util/src/lib.rs"])

    def event(self, body, author="alice", action="opened", labels=(), title="A change"):
        pr = self.w.open_pr(R, author)
        return {
            "action": action,
            "pull_request": {
                "number": pr,
                "title": title,
                "body": body,
                "user": {"login": author},
                "labels": [{"name": label} for label in labels],
                "state": "open",
            },
        }

    def check(self, event):
        return claim_bot.on_pull_request(self.w.gh, R, event, self.w.now)


class PullRequestClaims(PrEvents, unittest.TestCase):
    def test_closed_duplicate_is_flagged_even_with_same_account_assignment(self):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, "alice", "Claiming: original")
        self.w.close(R, issue)
        event = self.event(f"Fixes #{issue}")
        self.check(event)
        pr = event["pull_request"]["number"]
        self.assertNotIn("claim-conflict", self.w.labels(R, pr))
        self.assertIn("closed", self.w.bot_comments(R, pr)[0])

    def test_an_event_that_runs_after_the_merge_writes_nothing(self):
        # obs-rust/.github#36: an `edited` event queued before #35 merged ran
        # after the merge had closed #34, read the payload's `open` and
        # labelled the merged PR with a false "is closed" conflict.
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, "alice", "Claiming: fix")
        event = self.event(f"Fixes #{issue}", action="edited")
        pr = event["pull_request"]["number"]
        self.w.merge(R, pr)
        self.w.close(R, issue)
        self.assertTrue(self.check(event))
        self.assertNotIn("claim-conflict", self.w.labels(R, pr))
        self.assertEqual(self.w.bot_comments(R, pr), [])

    def test_ready_assignee_without_claim_comment_is_flagged(self):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.gh.apply_issue(R, issue, ("assign", "alice"))
        event = self.event(f"Closes #{issue}")
        self.check(event)
        self.assertNotIn("claim-conflict", self.w.labels(R, event["pull_request"]["number"]))

    def test_claimed_issue_without_ready_is_flagged(self):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, "alice", "Claiming: fix")
        self.w.label(R, issue, "ready", remove=True)
        event = self.event(f"Resolves #{issue}")
        self.check(event)
        self.assertIn("not ready", self.w.bot_comments(R, event["pull_request"]["number"])[0])

    def test_other_authors_claim_is_flagged(self):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, "bob", "Claiming: fix")
        event = self.event(f"Fixes #{issue}")
        self.check(event)
        self.assertIn("bob", self.w.bot_comments(R, event["pull_request"]["number"])[0])

    def test_valid_claim_passes_and_refs_do_not_require_a_claim(self):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, "alice", "Claiming: fix")
        event = self.event(f"Fixes #{issue}; Refs #999")
        self.check(event)
        self.assertNotIn("claim-conflict", self.w.labels(R, event["pull_request"]["number"]))

    def test_comment_is_idempotent_and_corrected_body_clears_label(self):
        issue = self.w.open_issue(R)
        event = self.event(f"Fixes #{issue}")
        self.check(event)
        event["action"] = "synchronize"
        self.check(event)
        pr = event["pull_request"]["number"]
        self.assertEqual(len(self.w.bot_comments(R, pr)), 1)
        event["action"] = "edited"
        event["pull_request"]["body"] = f"Refs #{issue}"
        self.check(event)
        self.assertNotIn("claim-conflict", self.w.labels(R, pr))

    def test_only_docs_and_ci_paths_are_exempt(self):
        for files in (
            ["docs/guide.md"],
            ["ci/check.py", ".github/workflows/existing.yml", "ci.toml"],
        ):
            with self.subTest(files=files):
                self.w.gh.pr_files.return_value = files
                issue = self.w.open_issue(R)
                event = self.event(f"Fixes #{issue}")
                self.check(event)
                self.assertNotIn(
                    "claim-conflict", self.w.labels(R, event["pull_request"]["number"])
                )

    def test_coordinator_does_not_enqueue_a_flagged_green_pr(self):
        event = self.event("Fixes #1")
        pr = event["pull_request"]["number"]
        self.w.label(R, pr, "claim-conflict")
        self.w.ci(R, pr, True)
        item = next(i for i in self.w.gh.items("obs-rust") if i.number == pr)
        self.assertEqual(coordinator.pr_task(item, self.w.now), "claim-conflict")

    def test_unavailable_reference_is_a_conflict_not_an_exception(self):
        event = self.event("Fixes #999999")
        self.assertTrue(self.check(event))
        pr = event["pull_request"]["number"]
        self.assertIn("could not be read", self.w.bot_comments(R, pr)[0])

    def test_accepted_stale_takeover_is_a_claim(self):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, "bob", "Claiming: original")
        self.w.advance(hours=25)
        self.w.comment(R, issue, "alice", "Taking over stale claim from @bob")
        event = self.event(f"Fixes #{issue}")
        self.assertTrue(self.check(event))

    def test_cross_repo_reference_and_fenced_example(self):
        self.assertEqual(
            __import__("workflow.pr_claims", fromlist=["references"]).references(
                R, "Fixes obs-rust/.github#26\n```\nFixes #999\n```\nRefs #100"
            ),
            [("obs-rust/.github", 26)],
        )

    def test_rejected_comment_does_not_become_accepted_on_later_assignment(self):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, "bob", "Claiming: original")
        self.w.comment(R, issue, "alice", "Claiming: parallel")
        self.w.advance(hours=1)
        self.w.gh.apply_issue(R, issue, ("unassign", "bob"))
        self.w.gh.apply_issue(R, issue, ("assign", "alice"))
        event = self.event(f"Fixes #{issue}")
        self.assertTrue(self.check(event))
        self.assertIn(
            "no accepted Claiming", self.w.bot_comments(R, event["pull_request"]["number"])[0]
        )


class TitleOnlyClosingKeyword(PrEvents, unittest.TestCase):
    """obs-rust/.github#38: GitHub links issues only from closing keywords in
    the PR body. obs-rust/obs-studio#5982, #5969 and #5987 named their issue
    only in the title, and the issues stayed open after the merge."""

    def claimed(self, user="alice"):
        issue = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, issue, user, "Claiming: fix")
        return issue

    def title_notes(self, pr):
        return [b for b in self.w.bot_comments(R, pr) if b.startswith(pr_claims.TITLE_MARKER)]

    def test_a_title_only_keyword_gets_one_comment(self):
        issue = self.claimed()
        event = self.event("Summary of the change", title=f"win-capture: a fix (Fixes #{issue})")
        self.assertTrue(self.check(event))
        event["action"] = "synchronize"
        self.assertTrue(self.check(event))
        pr = event["pull_request"]["number"]
        notes = self.title_notes(pr)
        self.assertEqual(len(notes), 1)
        self.assertIn(f"`Fixes #{issue}`", notes[0])
        self.assertIn("body", notes[0])
        self.assertNotIn("claim-conflict", self.w.labels(R, pr))

    def test_a_body_with_fixes_or_refs_gets_no_comment(self):
        for body in ("Fixes #{n}", "Refs #{n}", "Refs: #{n}"):
            with self.subTest(body=body):
                issue = self.claimed()
                event = self.event(body.format(n=issue), title=f"A fix (Fixes #{issue})")
                self.check(event)
                self.assertEqual(self.title_notes(event["pull_request"]["number"]), [])

    def test_a_bare_reference_in_the_body_still_gets_a_comment(self):
        # obs-rust/obs-studio#5969: "(#4455)" in the body links nothing.
        issue = self.claimed()
        event = self.event(f"Follow-up (#{issue})", title=f"A fix (Fixes #{issue})")
        self.check(event)
        self.assertEqual(len(self.title_notes(event["pull_request"]["number"])), 1)

    def test_a_fixed_body_removes_the_comment(self):
        issue = self.claimed()
        event = self.event("", title=f"A fix (Fixes #{issue})")
        self.check(event)
        pr = event["pull_request"]["number"]
        self.assertEqual(len(self.title_notes(pr)), 1)
        event["action"] = "edited"
        event["pull_request"]["body"] = f"Fixes #{issue}"
        self.check(event)
        self.assertEqual(self.title_notes(pr), [])

    def test_a_keyword_in_backticks_in_the_title_is_ignored(self):
        issue = self.claimed()
        event = self.event("", title=f"docs: explain `Fixes #{issue}`")
        self.check(event)
        self.assertEqual(self.title_notes(event["pull_request"]["number"]), [])

    def test_a_title_only_reference_gets_the_claim_check(self):
        issue = self.claimed(user="bob")
        event = self.event("", title=f"A fix (Fixes #{issue})")
        self.assertTrue(self.check(event))
        pr = event["pull_request"]["number"]
        self.assertNotIn("claim-conflict", self.w.labels(R, pr))
        self.assertTrue(any("bob" in b for b in self.w.bot_comments(R, pr)))

    def test_a_revert_of_a_fixes_title_gets_no_note_and_no_conflict(self):
        # The issue the reverted PR fixed is closed; a revert must still land.
        issue = self.claimed()
        self.w.close(R, issue)
        event = self.event(
            "Reverts obs-rust/obs-studio#1234", title=f'Revert "A fix (Fixes #{issue})"'
        )
        self.assertTrue(self.check(event))
        pr = event["pull_request"]["number"]
        self.assertEqual(self.w.bot_comments(R, pr), [])
        self.assertNotIn("claim-conflict", self.w.labels(R, pr))

    def test_an_exempt_docs_pr_still_gets_the_note(self):
        self.w.gh.pr_files.return_value = ["docs/guide.md"]
        issue = self.w.open_issue(R)
        event = self.event("", title=f"docs: a guide (Fixes #{issue})")
        self.assertTrue(self.check(event))
        pr = event["pull_request"]["number"]
        self.assertEqual(len(self.title_notes(pr)), 1)
        self.assertNotIn("claim-conflict", self.w.labels(R, pr))

    def test_a_changed_title_replaces_the_note(self):
        first, second = self.claimed(), self.claimed()
        event = self.event("", title=f"A fix (Fixes #{first})")
        self.check(event)
        event["action"] = "edited"
        event["pull_request"]["title"] = f"A fix (Fixes #{second})"
        self.check(event)
        notes = self.title_notes(event["pull_request"]["number"])
        self.assertEqual(len(notes), 1)
        self.assertIn(f"#{second}", notes[0])
        self.assertNotIn(f"`Fixes #{first}`", notes[0])


class RestClaimActions(unittest.TestCase):
    def test_pr_label_add_uses_the_issues_rest_permission(self):
        from workflow.gh import GhBackend

        with patch("workflow.gh.run", return_value="") as run:
            GhBackend().apply_issue("obs-rust/obs-studio", 3519, ("label_add", "claim-conflict"))
        self.assertEqual(
            run.call_args.args[0],
            [
                "gh",
                "api",
                "-X",
                "POST",
                "repos/obs-rust/obs-studio/issues/3519/labels",
                "-f",
                "labels[]=claim-conflict",
            ],
        )

    def test_pr_comment_uses_the_issues_rest_permission(self):
        from workflow.gh import GhBackend

        with patch("workflow.gh.run", return_value="") as run:
            GhBackend().apply_issue("obs-rust/obs-studio", 3519, ("comment", "one\ntwo"))
        self.assertEqual(
            run.call_args.args[0],
            [
                "gh",
                "api",
                "-X",
                "POST",
                "repos/obs-rust/obs-studio/issues/3519/comments",
                "-f",
                "body=one\ntwo",
            ],
        )

    def test_delete_comment_uses_the_issues_rest_permission(self):
        from workflow.gh import GhBackend

        with patch("workflow.gh.run", return_value="") as run:
            GhBackend().apply_issue("obs-rust/obs-studio", 3519, ("delete_comment", 42))
        self.assertEqual(
            run.call_args.args[0],
            ["gh", "api", "-X", "DELETE", "repos/obs-rust/obs-studio/issues/comments/42"],
        )

    def test_label_remove_encodes_its_path_component(self):
        from workflow.gh import GhBackend

        with patch("workflow.gh.run", return_value="") as run:
            GhBackend().apply_issue("obs-rust/obs-studio", 3519, ("label_remove", "a/b c"))
        self.assertEqual(
            run.call_args.args[0],
            ["gh", "api", "-X", "DELETE", "repos/obs-rust/obs-studio/issues/3519/labels/a%2Fb%20c"],
        )
