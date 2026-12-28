"""The coordinator's work list (workflow/coordinator.py), in simulation.

Each case builds a situation in the SQLite world, checks that the right task
appears, does what the task says, and checks that the task is gone. If the
coordinator's list is wrong, work piles up unseen, so every rule is here.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import timedelta

from workflow import coordinator
from workflow.gh import github_incidents, human_reviews, only_no_runner
from workflow.sim import World

R = "obs-studio"


class Case(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.shutdown)

    def work(self):
        return coordinator.tasks(
            self.w.gh.items("obs-rust"),
            self.w.gh.red_branches("obs-rust"),
            self.w.now,
            no_runner=self.w.gh.no_runner_runs("obs-rust"),
        )

    def kinds(self, number=None):
        return [t.kind for t in self.work() if number is None or t.number == number]

    def green_pr(self, closes=(), author="alice"):
        n = self.w.open_pr(R, author, closes=closes)
        self.w.review(R, n)
        self.w.ci(R, n, passed=True)
        return n


class PullRequestTasks(Case):
    def test_current_change_request_overrides_green_merge_advice(self):
        from unittest.mock import patch

        from workflow.gh import GhBackend

        # obs-studio#8145 was CLEAN with a SUCCESS rollup and a live veto.
        node = {
            "id": "pr",
            "number": 8145,
            "title": "Docs",
            "state": "OPEN",
            "createdAt": self.w.now.isoformat(),
            "updatedAt": self.w.now.isoformat(),
            "closedAt": None,
            "labels": {"nodes": []},
            "assignees": {"nodes": []},
            "isDraft": False,
            "isInMergeQueue": False,
            "mergeStateStatus": "CLEAN",
            "reviews": {"nodes": [{"author": {"__typename": "User"}}]},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
            "reviewDecision": "CHANGES_REQUESTED",
        }
        backend = GhBackend()
        backend.queued = {R}
        with patch.object(backend, "_paged", side_effect=[[], [node]]) as pages:
            (item,) = backend._repo_items("obs-rust", R)
        self.assertEqual(coordinator.pr_task(item, self.w.now), "review")
        self.assertIn("reviewDecision", pages.call_args.args[3])
        later = self.w.now + timedelta(hours=coordinator.STALLED_HOURS)
        self.assertEqual(coordinator.pr_task(item, later), "stalled")
        after_grace = self.w.now + coordinator.START_CI_GRACE
        item.checks = ""
        self.assertEqual(coordinator.pr_task(item, after_grace), "start-ci")
        item.checks = "SUCCESS"
        item.merge_state = "UNSTABLE"
        self.assertEqual(coordinator.pr_task(item, after_grace), "start-ci")
        item.merge_state = "DIRTY"
        self.assertEqual(coordinator.pr_task(item, after_grace), "review")
        item.merge_state = "CLEAN"
        item.merge_queue = False
        self.assertEqual(coordinator.pr_task(item, self.w.now), "review")
        item.checks = ""
        self.assertEqual(coordinator.pr_task(item, self.w.now), "review")
        item.checks = "FAILURE"
        self.assertEqual(coordinator.pr_task(item, self.w.now), "fix-ci")
        item.checks = "SUCCESS"
        item.review_decision = "APPROVED"
        self.assertEqual(coordinator.pr_task(item, self.w.now), "merge")

    def test_green_pr_is_enqueued_then_leaves_the_list(self):
        n = self.green_pr()
        self.assertEqual(self.kinds(n), ["enqueue"])
        self.w.enqueue(R, n)
        self.assertEqual(self.kinds(n), [])

    def test_ejected_pr_is_requeued(self):
        n = self.green_pr()
        self.w.enqueue(R, n)
        self.w.eject(R, n, conflict=True)
        self.assertEqual(self.kinds(n), ["requeue"])
        self.w.push(R, n)  # the rebase
        self.w.ci(R, n, passed=True)
        self.assertEqual(self.kinds(n), ["enqueue"])

    def test_unmergeable_queue_entry_is_requeued_while_still_queued(self):
        # obs-studio#2324: a new lint on master failed its merge group, and
        # #2316 behind it failed too, while the list showed neither.
        n = self.green_pr()
        self.w.enqueue(R, n)
        self.assertEqual(self.kinds(n), [])
        self.w.queue_fails(R, n)
        self.assertEqual(self.kinds(n), ["requeue"])

    def test_failing_ci_is_fix_ci(self):
        n = self.w.open_pr(R, "alice")
        self.w.ci(R, n, passed=False)
        self.assertEqual(self.kinds(n), ["fix-ci"])
        self.w.push(R, n)
        self.w.ci(R, n, passed=True)
        self.assertNotIn("fix-ci", self.kinds(n))

    def test_conflict_before_ci_passed_is_a_rebase(self):
        n = self.w.open_pr(R, "alice")
        self.w.gh.x("UPDATE items SET merge_state='DIRTY' WHERE id=?", self.w.gh.node(R, n))
        self.assertEqual(self.kinds(n), ["rebase"])

    def test_behind_is_a_rebase(self):
        n = self.w.open_pr(R, "alice")
        self.w.gh.x(
            "UPDATE items SET merge_state='BEHIND', checks='SUCCESS' WHERE id=?",
            self.w.gh.node(R, n),
        )
        self.assertEqual(self.kinds(n), ["rebase"])

    def test_unreviewed_pr_needs_review(self):
        n = self.w.open_pr(R, "alice")
        self.assertEqual(self.kinds(n), ["review"])
        self.w.review(R, n)
        self.assertEqual(self.kinds(n), [])

    def test_green_pr_is_enqueued_even_without_a_review(self):
        """A green PR has passed the merge gate; queuing beats waiting for review."""
        n = self.w.open_pr(R, "alice")
        self.w.ci(R, n, passed=True)
        self.assertEqual(self.kinds(n), ["enqueue"])

    def test_draft_is_left_to_its_author_until_it_stalls(self):
        n = self.w.open_pr(R, "alice", draft=True)
        self.assertEqual(self.kinds(n), [])
        self.w.advance(hours=72)
        self.assertEqual(self.kinds(n), ["stalled"])

    def test_reviewed_pr_with_pending_ci_stalls_after_72h(self):
        n = self.w.open_pr(R, "alice")
        self.w.review(R, n)
        self.w.advance(hours=71)
        self.assertEqual(self.kinds(n), [])
        self.w.advance(hours=1)
        self.assertEqual(self.kinds(n), ["stalled"])
        self.w.push(R, n)
        self.assertEqual(self.kinds(n), [])

    def test_change_request_after_enqueue_needs_review_not_requeue(self):
        # obs-studio#8130 remained in the queue with CHANGES_REQUESTED.
        n = self.green_pr()
        self.w.enqueue(R, n)
        (item,) = self.w.gh.items("obs-rust")
        item.review_decision = "CHANGES_REQUESTED"
        for state in ("QUEUED", "AWAITING_CHECKS", "UNMERGEABLE"):
            with self.subTest(state=state):
                item.queue_state = state
                work = coordinator.tasks([item], [], self.w.now)
                self.assertEqual([task.kind for task in work], ["review"])
        item.review_decision = "APPROVED"
        self.assertEqual(coordinator.pr_task(item, self.w.now), "requeue")
        item.queue_state = "AWAITING_CHECKS"
        self.assertIsNone(coordinator.pr_task(item, self.w.now))

    def test_queued_pr_needs_nothing(self):
        n = self.green_pr()
        self.w.enqueue(R, n)
        self.w.advance(hours=100)
        self.assertEqual(self.kinds(n), [])

    def test_pr_with_a_decision_is_left_to_the_decision(self):
        n = self.green_pr()
        self.w.gh.x("INSERT INTO labels VALUES (?, 'decision-needed')", self.w.gh.node(R, n))
        self.assertEqual(self.kinds(n), [])

    def test_merged_pr_leaves_the_list(self):
        n = self.green_pr()
        self.w.merge(R, n)
        self.assertEqual(self.kinds(n), [])


class NoMergeQueueRepos(Case):
    """obs-deps and friends have no merge queue: `gh pr merge --auto` fails there."""

    def test_green_reviewed_pr_is_merged_not_enqueued(self):
        self.w.no_merge_queue(R)
        n = self.green_pr()
        self.assertEqual(self.kinds(n), ["merge"])

    def test_green_unreviewed_pr_is_reviewed_first(self):
        self.w.no_merge_queue(R)
        n = self.w.open_pr(R, "alice")
        self.w.ci(R, n, passed=True)
        self.assertEqual(self.kinds(n), ["review"])


class NoCiRepos(Case):
    """obs-studio-libs#12: the repo runs no CI on PRs, so nothing ever turns green."""

    def test_unreviewed_pr_is_reviewed_then_merged_locally(self):
        self.w.no_merge_queue(R)
        n = self.w.open_pr(R, "alice")
        self.w.no_ci(R, n)
        self.assertEqual(self.kinds(n), ["review"])
        self.w.review(R, n)
        self.assertEqual(self.kinds(n), ["merge-local"])

    def test_queue_repos_never_merge_locally(self):
        n = self.w.open_pr(R, "alice")
        self.w.no_ci(R, n)
        self.w.review(R, n)
        self.assertNotIn("merge-local", self.kinds(n))

    def test_checks_gate_is_closed_without_ci(self):
        self.assertFalse(coordinator.green(0, 0, 0))


class ForkPullRequests(Case):
    """Fork PRs wait for a maintainer to approve their runs (obs-studio#6441, #6482)."""

    def test_reviewed_pr_without_ci_in_a_queue_repo_needs_its_ci_started(self):
        # Approval-pending runs report no checks at all, not PENDING, and a
        # reviewed PR then fell off the list until it went 72 h stale.
        n = self.w.open_pr(R, "alice")
        self.w.no_ci(R, n)
        self.w.review(R, n)
        self.assertEqual(self.kinds(n), [])  # checks may simply not have registered yet
        self.w.advance(minutes=15)
        self.assertEqual(self.kinds(n), ["start-ci"])
        self.w.push(R, n)  # the runs were approved: checks are PENDING
        self.assertEqual(self.kinds(n), [])

    def test_reviewed_green_but_unstable_pr_needs_other_workflows_checked(self):
        # obs-studio#8128: Pull passed, but Claim bot awaited fork approval
        # and did not register a check until approved.
        n = self.w.open_pr(R, "alice")
        self.w.review(R, n)
        self.w.ci(R, n, True)
        self.w.gh.x("UPDATE items SET merge_state='UNSTABLE' WHERE id=?", self.w.gh.node(R, n))
        self.assertEqual(self.kinds(n), [])
        self.w.advance(minutes=15)
        self.assertEqual(self.kinds(n), ["start-ci"])
        self.w.push(R, n)
        self.w.advance(minutes=15)
        self.assertEqual(self.kinds(n), [])  # pending checks need no approval
        self.w.ci(R, n, True)
        self.assertEqual(self.kinds(n), ["enqueue"])

    def test_possible_hidden_approval_does_not_mask_review_or_stall(self):
        n = self.w.open_pr(R, "alice")
        self.w.ci(R, n, True)
        self.w.gh.x("UPDATE items SET merge_state='UNSTABLE' WHERE id=?", self.w.gh.node(R, n))
        self.w.advance(minutes=15)
        self.assertEqual(self.kinds(n), ["review"])
        self.w.review(R, n)
        self.w.advance(hours=coordinator.STALLED_HOURS)
        self.assertEqual(self.kinds(n), ["stalled"])

    def test_start_ci_ranks_before_review(self):
        n = self.w.open_pr(R, "alice")
        self.w.no_ci(R, n)
        self.w.advance(minutes=15)
        self.assertEqual(self.kinds(n), ["start-ci"])
        self.assertLess(coordinator.ORDER.index("start-ci"), coordinator.ORDER.index("review"))

    def test_bot_reviews_do_not_count(self):
        # Copilot posts "unable to review ... insufficient quota" as a review.
        nodes = [{"author": {"__typename": "Bot", "login": "copilot-pull-request-reviewer"}}]
        self.assertEqual(human_reviews(nodes), 0)
        nodes.append({"author": {"__typename": "User", "login": "zackees"}})
        self.assertEqual(human_reviews(nodes), 1)
        self.assertEqual(human_reviews([{"author": None}]), 1)  # a deleted account


class FlowTestFindings(Case):
    """Gaps a coordinator hit on its first live tick."""

    def test_legacy_claimed_label_is_not_triaged(self):
        # A repo without the claim bot never migrates its `claimed` labels.
        n = self.w.open_issue(R, labels={"claimed"})
        item = next(i for i in self.w.gh.items("obs-rust") if i.number == n)
        item.created -= timedelta(hours=2)
        self.assertIsNone(coordinator.issue_task(item, self.w.now))
        item.labels.add("needs-investigation")
        self.assertIsNone(coordinator.issue_task(item, self.w.now))

    def test_tracker_label_without_sub_issues_leaves_triage(self):
        n = self.w.open_issue(R, labels={"tracker"})
        self.w.advance(hours=2)
        self.assertEqual(self.kinds(n), [])
        self.w.sync()
        self.assertEqual(self.w.status(R, n), "Tracker")

    def test_tracker_titles_leave_triage(self):
        for title in ("meta: Phase 6 core", "Phase 3 remaining ports: utf8", "Tracker: CI"):
            n = self.w.open_issue(R)
            self.w.gh.x("UPDATE items SET title=? WHERE id=?", title, self.w.gh.node(R, n))
            self.w.advance(hours=2)
            self.assertEqual(self.kinds(n), [], title)
        n = self.w.open_issue(R)
        self.w.gh.x(
            "UPDATE items SET title='metadata loss in mp4' WHERE id=?", self.w.gh.node(R, n)
        )
        self.w.advance(hours=2)
        self.assertEqual(self.kinds(n), ["triage"])

    def test_report_shows_labels(self):
        n = self.w.open_issue(R, labels={"docs"})
        self.w.advance(hours=2)
        self.assertIn(f"#{n} (2 h) ", coordinator.report(self.work()))
        self.assertIn("[docs]", coordinator.report(self.work()))

    def test_json_output_is_only_json(self):
        import contextlib
        import io
        import json
        import sys
        from unittest import mock

        with tempfile.TemporaryDirectory() as d:
            db = f"{d}/w.db"
            w = World(db)
            w.open_issue(R)
            w.advance(hours=2)
            w.shutdown()
            out = io.StringIO()
            with mock.patch.object(sys, "argv", ["c", "--json", "--sim", db]):
                with contextlib.redirect_stdout(out):
                    coordinator.main()
            self.assertEqual(json.loads(out.getvalue())[0]["kind"], "triage")


class ChecksGate(Case):
    """obs-deps#6 merged while four FFmpeg builds were still running."""

    def test_green_needs_every_check_finished_and_none_failed(self):
        self.assertTrue(coordinator.green(5, 0, 0))
        self.assertFalse(coordinator.green(16, 0, 4))
        self.assertFalse(coordinator.green(16, 1, 0))
        self.assertFalse(coordinator.green(0, 0, 0))

    def test_checks_command_exits_nonzero_while_running(self):
        import contextlib
        import io
        import sys
        from unittest import mock

        with tempfile.TemporaryDirectory() as d:
            db = f"{d}/w.db"
            w = World(db)
            n = w.open_pr(R, "alice")
            w.shutdown()
            argv = ["c", "checks", "obs-studio", str(n), "--sim", db]
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(coordinator.main(), 1)
            w = World(db)
            w.ci(R, n, passed=True)
            w.shutdown()
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(coordinator.main(), 0)

    def test_merge_and_review_instructions_require_the_gate(self):
        for kind in ("merge", "review"):
            self.assertIn("workflow.coordinator checks", coordinator.HOW[kind])


class IssueTasks(Case):
    def test_new_issue_is_triaged_after_an_hour(self):
        n = self.w.open_issue(R)
        self.assertEqual(self.kinds(n), [])
        self.w.advance(hours=1)
        self.assertEqual(self.kinds(n), ["triage"])
        self.w.comment(R, n, "zackees", "/ready", "OWNER")
        self.assertEqual(self.kinds(n), [])

    def test_triage_can_send_it_to_investigation(self):
        n = self.w.open_issue(R)
        self.w.advance(hours=2)
        self.w.comment(R, n, "zackees", "/investigate repro missing", "OWNER")
        self.assertEqual(self.kinds(n), ["investigating"])
        self.w.comment(R, n, "bob", "Claiming: investigation")
        self.assertEqual(self.kinds(n), [])

    def test_expired_investigation_returns_to_the_list(self):
        n = self.w.open_issue(R)
        self.w.advance(hours=2)
        self.w.comment(R, n, "bob", "Claiming: investigation")
        self.assertEqual(self.kinds(n), [])
        self.w.advance(hours=25)
        self.assertEqual(self.w.assignees(R, n), [])
        self.assertEqual(self.kinds(n), ["investigating"])

    def test_decision_is_decided_then_leaves(self):
        n = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, n, "bob", "Decision needed: A or B?")
        self.assertEqual(self.kinds(n), ["decide"])
        self.w.comment(R, n, "zackees", "Decided: A.", "OWNER")
        self.assertEqual(self.kinds(n), [])

    def test_escalated_decision_is_reported_until_answered(self):
        n = self.w.open_issue(R, labels={"ready", "human-review-needed"})
        self.assertEqual(self.kinds(n), ["escalated"])
        self.w.comment(R, n, "zackees", "Decision: B.", "OWNER")
        self.assertEqual(self.kinds(n), [])

    def test_ready_claimed_blocked_and_reviewed_issues_need_nothing(self):
        ready = self.w.open_issue(R, labels={"ready"})
        claimed = self.w.open_issue(R, labels={"ready"})
        self.w.comment(R, claimed, "alice", "Claiming: it")
        blocker = self.w.open_issue(R, labels={"ready"})
        blocked = self.w.open_issue(R, labels={"ready"})
        self.w.block(R, blocked, by=blocker)
        p0 = self.w.open_issue(R, labels={"P0"})
        self.w.advance(hours=3)
        for n in (ready, claimed, blocked, p0):
            self.assertEqual(self.kinds(n), [], n)

    def test_tracker_is_not_triaged(self):
        parent = self.w.open_issue(R)
        child = self.w.open_issue(R, labels={"ready"})
        self.w.sub_issue(R, parent, child)
        self.w.advance(hours=2)
        self.assertEqual(self.kinds(parent), [])

    def test_report_caps_each_kind(self):
        for _ in range(20):
            self.w.open_issue(R)
        self.w.advance(hours=2)
        text = coordinator.report(self.work(), per_kind=15)
        self.assertIn("## triage (20)", text)
        self.assertIn("5 more", text)

    def test_closed_issue_leaves_the_list(self):
        n = self.w.open_issue(R)
        self.w.advance(hours=2)
        self.w.close(R, n)
        self.assertEqual(self.kinds(n), [])


def no_runner_job(name="macos"):
    # As GitHub reports it: "The job was not acquired by Runner of type hosted".
    return {"name": name, "conclusion": "cancelled", "runner_id": 0, "runner_name": "", "steps": []}


def passed_job(name="linux"):
    return {
        "name": name,
        "conclusion": "success",
        "runner_id": 7,
        "runner_name": "GitHub Actions 7",
        "steps": [{"name": "build"}],
    }


class NoRunnerPush(Case):
    """obs-rust/.github#29: four master pushes in a row were red on 2026-11-04
    only because macOS jobs got no runner. No PR broke them, the failed-job log
    was empty, and every other repo's fix-ci stayed hidden behind fix-master."""

    def test_gives_a_rerun_task_and_no_fix_master(self):
        self.w.no_runner_push(R, run=41874818392)
        work = self.work()
        self.assertEqual([t.kind for t in work], ["rerun-master"])
        self.assertIn("41874818392", work[0].title)

    def test_keeps_fix_ci_on_the_list(self):
        n = self.w.open_pr(R, "alice")
        self.w.ci(R, n, passed=False)
        self.w.no_runner_push(R, run=1)
        self.assertEqual(self.kinds(n), ["fix-ci"])
        self.assertIn("rerun-master", self.kinds())

    def test_a_green_push_clears_it(self):
        self.w.no_runner_push(R, run=1)
        self.w.master(R, red=False)
        self.assertEqual(self.kinds(), [])

    def test_report_says_how(self):
        self.w.no_runner_push(R, run=1)
        text = coordinator.report(self.work())
        self.assertIn("## rerun-master (1)", text)
        self.assertIn("gh run rerun", text)


class NoRunnerClassification(unittest.TestCase):
    def test_only_no_runner_jobs(self):
        self.assertTrue(only_no_runner([passed_job(), no_runner_job(), no_runner_job("swift")]))

    def test_one_job_that_ran_and_failed_stays_red(self):
        failed = {**passed_job("cross"), "conclusion": "failure"}
        self.assertFalse(only_no_runner([no_runner_job(), failed]))

    def test_a_cancelled_job_that_had_a_runner_stays_red(self):
        cancelled = {**passed_job("cross"), "conclusion": "cancelled"}
        self.assertFalse(only_no_runner([cancelled]))

    def test_a_cancelled_job_with_steps_stays_red(self):
        self.assertFalse(only_no_runner([{**no_runner_job(), "steps": [{"name": "build"}]}]))

    def test_no_failed_job_is_not_this_case(self):
        self.assertFalse(only_no_runner([passed_job()]))
        self.assertFalse(only_no_runner([]))


class GitHubIncidents(Case):
    def test_incident_prints_at_the_top(self):
        self.green_pr()
        text = coordinator.report(self.work(), incidents=["Actions degraded (investigating)"])
        self.assertTrue(text.startswith("## GitHub incidents"), text)
        self.assertIn("- Actions degraded (investigating)", text)

    def test_incident_prints_on_a_quiet_list(self):
        text = coordinator.report([], incidents=["Actions degraded (investigating)"])
        self.assertTrue(text.startswith("## GitHub incidents"), text)
        self.assertIn("quiet: nothing to do", text)

    def test_failed_read_does_not_stop_the_list(self):
        self.green_pr()
        text = coordinator.report(self.work(), incidents=None)
        self.assertIn("could not read", text)
        self.assertIn("## enqueue (1)", text)

    def test_no_incident_adds_nothing(self):
        self.assertEqual(coordinator.report([], incidents=[]), "quiet: nothing to do")

    def test_read_failure_gives_none(self):
        def broken(url, timeout):
            raise OSError("no route")

        self.assertIsNone(github_incidents(broken))

    def test_read_formats_each_incident(self):
        body = io.BytesIO(
            json.dumps(
                {"incidents": [{"name": "Actions degraded", "status": "investigating"}]}
            ).encode()
        )
        self.assertEqual(
            github_incidents(lambda url, timeout: body), ["Actions degraded (investigating)"]
        )

    def test_a_malformed_reply_gives_none(self):
        self.assertIsNone(github_incidents(lambda url, timeout: io.BytesIO(b"<html>")))

    def test_sim_reads_no_status(self):
        self.assertEqual(self.w.gh.incidents(), [])


class OrderAndReport(Case):
    def test_red_master_comes_first(self):
        self.green_pr()
        self.w.master(R, red=True)
        self.assertEqual(self.kinds()[0], "fix-master")
        self.w.master(R, red=False)
        self.assertNotIn("fix-master", self.kinds())

    def test_red_master_hides_fix_ci_in_that_repo(self):
        # Tick 5: #2313 and #2322 failed only because master was red.
        n = self.w.open_pr(R, "alice")
        self.w.ci(R, n, passed=False)
        other = self.w.open_pr("obs-rust/obs-deps", "bob")
        self.w.ci("obs-rust/obs-deps", other, passed=False)
        self.w.master(R, red=True)

        def at(repo, number):
            return [t.kind for t in self.work() if (t.repo, t.number) == (repo, number)]

        self.assertEqual(at(R, n), [])
        self.assertEqual(at("obs-rust/obs-deps", other), ["fix-ci"])
        self.w.master(R, red=False)
        self.assertEqual(at(R, n), ["fix-ci"])

    def test_full_order(self):
        self.w.no_runner_push("obs-rust/obs-deps", run=1)
        conflict = self.w.open_pr(R, "alice")
        self.w.label(R, conflict, "claim-conflict")
        self.w.master(R, red=True)
        self.w.open_issue(R, labels={"human-review-needed"})
        inv = self.w.open_issue(R, labels={"needs-investigation"})
        stalled = self.w.open_pr(R, "dave", draft=True)
        self.w.advance(hours=73)
        tri = self.w.open_issue(R)
        dec = self.w.open_issue(R, labels={"decision-needed"})
        rev = self.w.open_pr(R, "erin")
        reb = self.w.open_pr(R, "frank")
        self.w.gh.x("UPDATE items SET merge_state='BEHIND' WHERE id=?", self.w.gh.node(R, reb))
        enq = self.w.open_pr(R, "gina")
        self.w.ci(R, enq, passed=True)
        fix = self.w.open_pr("obs-rust/obs-deps", "hal")  # R's master is red
        self.w.ci("obs-rust/obs-deps", fix, passed=False)
        req = self.green_pr(author="ivy")
        self.w.enqueue(R, req)
        self.w.eject(R, req)
        self.w.no_merge_queue("obs-rust/obs-deps")
        mrg = self.w.open_pr("obs-rust/obs-deps", "jo")
        self.w.review("obs-rust/obs-deps", mrg)
        self.w.ci("obs-rust/obs-deps", mrg, passed=True)
        loc = self.w.open_pr("obs-rust/obs-deps", "kim")
        self.w.no_ci("obs-rust/obs-deps", loc)
        self.w.review("obs-rust/obs-deps", loc)
        fork = self.w.open_pr(R, "lee")  # runs wait for approval
        self.w.no_ci(R, fork)
        self.w.advance(hours=1)
        self.assertEqual(self.kinds(), coordinator.ORDER)
        del inv, stalled, tri, dec, rev

    def test_oldest_first_within_a_kind(self):
        a = self.w.open_issue(R)
        self.w.advance(hours=5)
        b = self.w.open_issue(R)
        self.w.advance(hours=2)
        self.assertEqual([t.number for t in self.work()], [a, b])

    def test_report_names_each_kind_with_its_instructions(self):
        self.green_pr()
        text = coordinator.report(self.work())
        self.assertIn("## enqueue (1)", text)
        self.assertIn("gh pr merge", text)
        self.assertEqual(coordinator.report([]), "quiet: nothing to do")

    def test_every_kind_has_instructions(self):
        self.assertEqual(set(coordinator.ORDER), set(coordinator.HOW))


if __name__ == "__main__":
    unittest.main()
