import json
import sqlite3
import subprocess
import time
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mo_bot.config import Config, ModelFallback
from mo_bot.service import REVIEW_BUDGET_EXHAUSTED, Service
from mo_bot.store import Store
from mo_bot.github import GitHub, marker
from mo_bot.remote import CleanupPending
from mo_bot.rpc import Events


def candidate(pr=1, head="a" * 40):
    return {
        "repo": "matrixorigin/matrixone",
        "number": pr,
        "headRefOid": head,
        "forced": True,
    }


def assessment(job):
    return dict(
        job_id=job["id"],
        head_sha=job["head"],
        decision="approve",
        summary="Reviewed current source.",
        findings=[],
        validation=["Real entrance checked."],
        limitations=[],
    )


class TestWorkflow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = Config(
            "test-bot",
            self.root,
            "matrixorigin/matrixone",
            "me",
            self.root,
            self.root / "queue.py",
            minimum_free_gib=0,
        )
        self.gh = Mock()
        self.gh.author = "me"
        self.gh.find_comment.return_value = None
        self.gh.find_review.return_value = None

        def submit_review(job, event, text, *, before_post):
            before_post()
            review = {"id": 100}
            self.gh.find_review.return_value = review
            return review

        self.gh.submit_review.side_effect = submit_review
        self.gh.pr.return_value = {
            "state": "open",
            "head": {"sha": "a" * 40},
            "base": {"ref": "main", "sha": "b" * 40},
            "user": {"login": "other"},
        }
        self.workspace = Mock()
        self.workspace.clean.return_value = True
        self.workspace.ensure.return_value = self.root
        self.workspace.prepare.return_value = (self.root, "b" * 40, "c" * 40)
        self.workspace.review_policy.return_value = None
        self.service = Service(self.config, github=self.gh, workspace=self.workspace)
        self.store = self.service.store
        for i in range(2):
            self.store.slot_update(i, ready=1, session_id=f"thread-{i}")

    def tearDown(self):
        self.service.close()
        self.temp.cleanup()

    def job(self, pr=1, head="a" * 40):
        c = candidate(pr, head)
        self.store.enqueue(c)
        return self.store.job(self.store.key(c["repo"], pr, head))

    def test_python_sdk_route_survives_restart_and_pins_before_claim(self):
        self.service.close()
        self.config = replace(
            self.config,
            python_sdk_review_slot=1,
            python_sdk_path_prefixes=("clients/python/",),
        )
        self.service = Service(self.config, github=self.gh, workspace=self.workspace)
        self.store = self.service.store
        for i in range(2):
            self.store.slot_update(i, ready=1, session_id=f"thread-{i}")
        slots = self.store.slots()
        self.assertEqual(
            (slots[1]["model"], slots[1]["effort"]), ("gpt-6.1-sol", "xhigh")
        )
        job = self.job()
        self.gh.pr.return_value["changed_files"] = 1
        self.gh.pull_files.return_value = [
            {"filename": "docs/moved.py", "previous_filename": "clients/python/old.py"}
        ]
        claimed = self.store.claim(0, {job["id"]})
        self.assertIsNone(self.service.prepare_review(slots[0], claimed))
        routed = self.store.job(job["id"])
        self.assertEqual(
            (routed["state"], routed["slot_id"], routed["attempts"]), ("queued", 1, 0)
        )
        self.gh.create_comment.assert_not_called()
        self.assertIsNone(self.store.claim(0, {job["id"]}))
        self.assertEqual(self.store.claim(1, {job["id"]})["id"], job["id"])
        with self.assertRaisesRegex(ValueError, "pinned"):
            self.service.command("model", {"slot": 1, "model": "gpt-6-astra"})
        with self.assertRaisesRegex(ValueError, "retain"):
            self.service.command("resize_pool", {"role": "review", "sessions": 1})

    def test_python_sdk_fresh_retry_resets_and_reserves_the_routed_session(self):
        self.service.config = replace(
            self.config,
            python_sdk_review_slot=1,
            python_sdk_path_prefixes=("clients/python/",),
        )
        self.store.slot_update(1, model="gpt-6.1-sol", effort="xhigh")
        job = self.job()
        self.store.update(job["id"], state="failed", attempts=1, comment_id=101)
        self.gh.pr.return_value["changed_files"] = 1
        self.gh.pull_files.return_value = [{"filename": "clients/python/client.py"}]
        self.gh.evidence.return_value = {"discussion_index": [], "reviews": []}
        self.service.command("retry_job", {"job_id": job["id"], "fresh_session": True})
        slots = self.store.slots()
        self.assertEqual(self.store.job(job["id"])["slot_id"], 1)
        self.assertEqual(slots[0]["session_id"], "thread-0")
        self.assertIsNone(slots[1]["session_id"])
        self.store.slot_update(1, ready=1, session_id="fresh-sdk-thread")
        claimed = self.store.claim(1, {job["id"]})
        prepared = self.service.prepare_review(self.store.slots()[1], claimed)
        self.assertIsNotNone(prepared)
        self.assertEqual(prepared["job"]["state"], "reviewing")
        data = json.loads(prepared["job"]["data"])
        self.assertEqual(data["fresh_session_retry"]["slot"], 1)
        self.gh.pull_files.assert_called_once()

    def test_python_sdk_fresh_retry_refuses_busy_target_without_resetting_other_slots(
        self,
    ):
        self.service.config = replace(
            self.config,
            python_sdk_review_slot=1,
            python_sdk_path_prefixes=("clients/python/",),
        )
        job = self.job()
        self.store.update(job["id"], state="failed", attempts=1)
        other = self.job(pr=2)
        self.store.claim(1, {other["id"]})
        self.gh.pr.return_value["changed_files"] = 1
        self.gh.pull_files.return_value = [{"filename": "clients/python/client.py"}]
        with self.assertRaisesRegex(ValueError, "no idle"):
            self.service.command(
                "retry_job", {"job_id": job["id"], "fresh_session": True}
            )
        self.assertEqual(self.store.job(job["id"])["state"], "failed")
        self.assertEqual(
            [s["session_id"] for s in self.store.slots()], ["thread-0", "thread-1"]
        )

    def test_python_sdk_route_retries_incomplete_file_evidence_and_base_movement(self):
        self.service.config = replace(
            self.config,
            python_sdk_review_slot=1,
            python_sdk_path_prefixes=("clients/python/",),
        )
        job = self.job()
        pr = dict(self.gh.pr.return_value, changed_files=2)
        self.gh.pull_files.return_value = []
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.service.python_sdk_review(pr, job, {})
        self.gh.pull_files.return_value = [{"filename": "README.md"}]
        self.gh.pr.return_value = pr
        self.assertTrue(self.service.python_sdk_review(pr, job, {}))
        self.store.update(job["id"], data="{}")
        pr["changed_files"] = 1
        self.gh.pr.return_value = dict(pr, base={"sha": "c" * 40})
        with self.assertRaisesRegex(RuntimeError, "base advanced"):
            self.service.python_sdk_review(pr, job, {})
        self.assertNotIn("review_route", json.loads(self.store.job(job["id"])["data"]))
        self.gh.create_comment.assert_not_called()

    def test_python_sdk_route_cache_tracks_policy_and_general_changes(self):
        self.service.config = replace(
            self.config,
            python_sdk_review_slot=1,
            python_sdk_path_prefixes=("clients/python/",),
        )
        job = self.job()
        pr = dict(self.gh.pr.return_value, changed_files=1)
        self.gh.pr.return_value = pr
        self.gh.pull_files.return_value = [{"filename": "pkg/example.go"}]
        self.assertFalse(self.service.python_sdk_review(pr, job, {}))
        data = json.loads(self.store.job(job["id"])["data"])
        self.service.config = replace(
            self.service.config, python_sdk_path_prefixes=("pkg/",)
        )
        self.assertTrue(self.service.python_sdk_review(pr, job, data))
        self.assertEqual(self.gh.pull_files.call_count, 2)

    def test_drained_service_reclaims_terminal_scratch_without_deleting_evidence(self):
        job = self.job()
        directory = self.service.job_dir(job) / "attempt-1"
        (directory / "tmp").mkdir(parents=True)
        (directory / "tmp/cache").write_text("disposable")
        (directory / "events.jsonl").write_text("evidence")
        self.store.update(job["id"], state="done")
        self.service.dispatch_control["paused"] = True
        self.service.backend = Mock(dead=False)
        with patch("mo_bot.artifacts.referenced_jobs", return_value=set()):
            self.service.tick()
            self.service.artifacts.future.result(timeout=5)
            self.service.tick()
        self.assertFalse((directory / "tmp").exists())
        self.assertEqual((directory / "events.jsonl").read_text(), "evidence")
        self.service.refresh_status()
        self.assertEqual(self.service.status["scratch_cleanup"]["removed"], 1)

    def test_low_disk_blocks_dispatch_and_reports_recovery_once(self):
        job = self.job()
        self.service.config = replace(self.config, minimum_free_gib=1)
        self.service.backend = Mock(dead=False)
        self.service.next_scan = float("inf")
        self.service.eligible.add(job["id"])
        low = Mock(free=100)
        sufficient = Mock(free=2 * 1024**3)
        with (
            patch(
                "mo_bot.service.shutil.disk_usage", side_effect=[low, low, sufficient]
            ),
            patch("mo_bot.service.LOG.warning") as warning,
            patch("mo_bot.service.LOG.info") as info,
            patch.object(self.service.artifacts, "due", return_value=False),
            patch.object(self.service, "poll_discovery"),
            patch.object(self.service.worker, "poll"),
        ):
            self.service.tick()
            self.service.tick()
            self.service.refresh_status()
            item = next(j for j in self.service.status["jobs"] if j["id"] == job["id"])
            self.assertFalse(item["dispatchable"])
            self.assertEqual(item["wait_reason"], "insufficient disk space")
            self.assertEqual(self.service.status["disk_space"]["free_bytes"], 100)
            self.assertTrue(
                any(
                    a["kind"] == "disk_space_low" for a in self.service.status["alerts"]
                )
            )
            warning.assert_called_once_with("dispatch paused: insufficient disk space")
            self.service.dispatch_control["paused"] = True
            self.service.tick()
            self.service.refresh_status()
            self.assertFalse(self.service.status["disk_space"]["dispatch_blocked"])
            info.assert_called_once_with("dispatch resumed: sufficient disk space")

    def test_backend_reconnect_backoff_does_not_prevent_scratch_cleanup(self):
        job = self.job()
        directory = self.service.job_dir(job) / "attempt-1"
        (directory / "tmp").mkdir(parents=True)
        (directory / "tmp/cache").write_text("disposable")
        self.store.update(job["id"], state="done")
        self.service.backend = Mock(dead=True)
        self.service.cooldown = time.monotonic() + 60
        with patch("mo_bot.artifacts.referenced_jobs", return_value=set()):
            self.service.tick()
            self.service.artifacts.future.result(timeout=5)
        self.assertFalse((directory / "tmp").exists())

    def test_terminal_comment_selection_preserves_null_deadline_and_state_rules(self):
        cases = (
            ("failed", 10, None, 100, True),
            ("superseded", 11, "reviewing", 0, True),
            ("failed", 12, "failed", 0, False),
            ("superseded", 13, "superseded", 0, False),
            ("failed", None, None, 0, False),
            ("failed", 0, None, 0, False),
            ("failed", 14, "reviewing", 101, False),
            ("done", 15, "reviewing", 0, False),
            ("queued", 16, "reviewing", 0, False),
            ("publishing", 17, "reviewing", 0, False),
        )
        expected = set()
        terminal = set()
        for number, (state, comment_id, comment_state, retry_at, due) in enumerate(
            cases, 1
        ):
            job = self.job(pr=number)
            self.store.update(
                job["id"],
                state=state,
                comment_id=comment_id,
                comment_state=comment_state,
                retry_at=retry_at,
            )
            if due:
                expected.add(job["id"])
            if state in ("done", "failed", "superseded"):
                terminal.add(job["id"])
        self.assertEqual(
            {j["id"] for j in self.store.terminal_comments(now=100)}, expected
        )
        self.assertEqual({j["id"] for j in self.store.terminal_jobs()}, terminal)

    def test_terminal_polling_and_cleanup_do_not_read_large_evidence_columns(self):
        job = self.job()
        evidence = "x" * 3_000_000
        self.store.update(
            job["id"],
            state="failed",
            comment_id=99,
            metadata=json.dumps({"evidence": evidence}),
            data=json.dumps({"evidence": evidence}),
            result=evidence,
        )

        def deny_evidence(action, table, column, database, trigger):
            if (
                action == sqlite3.SQLITE_READ
                and table == "jobs"
                and column in {"metadata", "data", "result"}
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store.db.set_authorizer(deny_evidence)
        try:
            comments = self.store.terminal_comments()
            cleanup = self.store.terminal_jobs()
        finally:
            self.store.db.set_authorizer(None)
        self.assertEqual([j["id"] for j in comments], [job["id"]])
        self.assertEqual([j["id"] for j in cleanup], [job["id"]])
        self.assertEqual(self.store.job(job["id"])["result"], evidence)

    def test_terminal_comment_failure_retries_after_deadline_then_stops_polling_it(
        self,
    ):
        job = self.job()
        self.store.update(
            job["id"], state="failed", comment_id=99, error="review stopped"
        )
        self.service.backend = Mock(dead=False)
        self.service.next_scan = float("inf")
        self.gh.patch_comment.side_effect = [RuntimeError("GitHub unavailable"), None]
        self.service.tick()
        waiting = self.store.job(job["id"])
        self.assertGreater(waiting["retry_at"], time.time())
        self.assertIsNone(waiting["comment_state"])
        self.service.tick()
        self.assertEqual(self.gh.patch_comment.call_count, 1)
        self.store.update(job["id"], retry_at=time.time() - 1)
        self.service.tick()
        self.assertEqual(self.gh.patch_comment.call_count, 2)
        self.assertEqual(self.store.job(job["id"])["comment_state"], "failed")
        self.service.tick()
        self.assertEqual(self.gh.patch_comment.call_count, 2)

    def test_owner_wip_blocks_automatic_review_launch_and_publication_before_writes(
        self,
    ):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        job = self.store.job(job["id"])
        self.gh.pr.return_value["user"] = {"login": "me"}
        self.gh.pr.return_value["labels"] = [{"name": "do-not-merge/wip"}]
        self.service.launch(self.store.slots()[0], job)
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.gh.create_comment.assert_not_called()
        self.workspace.prepare.assert_not_called()
        self.service.save_result(
            job, self.store.slots()[0], assessment(job), "fake", "xhigh"
        )
        self.service.eligible.add(job["id"])
        self.service.publish(self.store.job(job["id"]))
        self.gh.submit_review.assert_not_called()
        self.assertEqual(self.store.job(job["id"])["state"], "publishing")
        self.gh.pr.return_value["labels"] = []
        self.service.publish(self.store.job(job["id"]))
        self.assertEqual(self.store.job(job["id"])["state"], "done")

    def test_finished_turn_is_retained_when_result_processing_unexpectedly_fails(self):
        job = self.job()
        self.store.update(job["id"], state="reviewing", slot_id=0)
        turn = Mock(completed=True, model="fake", effort="xhigh")
        turn.result.return_value = {"assessment": {}}
        self.service.turns[0] = (turn, job["id"])
        with patch.object(
            self.service.workspace,
            "clean",
            side_effect=subprocess.TimeoutExpired("git", 120),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.service.finish(0, turn, job["id"])
        self.assertIn(0, self.service.turns)
        turn.release.assert_not_called()
        self.assertEqual(self.store.job(job["id"])["state"], "reviewing")

    def test_owner_wip_interrupt_is_a_resumable_wait_for_automatic_review(self):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        job = self.store.job(job["id"])
        self.store.update(job["id"], state="reviewing", slot_id=0, attempts=99)
        turn = Mock(completed=True, model="fake", effort="xhigh")
        turn.result.side_effect = RuntimeError("owner-wip")
        self.service.turns[0] = (turn, job["id"])
        self.service.scan(
            {
                "heads": {"1": job["head"]},
                "candidates": [],
                "admission": {
                    "1": {
                        "head": job["head"],
                        "reason": "owner-wip",
                        "state": "excluded",
                    }
                },
            }
        )
        turn.stop.assert_called_once()
        self.assertNotIn(job["id"], self.service.eligible)
        self.service.finish(0, turn, job["id"])
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.service.scan(
            {
                "heads": {"1": job["head"]},
                "candidates": [candidate()],
                "admission": {
                    "1": {
                        "head": job["head"],
                        "reason": "own-unreviewed",
                        "state": "candidate",
                    }
                },
            }
        )
        self.assertIn(job["id"], self.service.eligible)

    def test_repeated_scan_unique_and_newer_commit_supersedes(self):
        snap = {
            "heads": {"1": "a" * 40},
            "candidates": [candidate()],
            "indeterminate": [],
        }
        self.service.scan(snap)
        self.service.scan(snap)
        self.assertEqual(len(self.store.jobs()), 1)
        snap["heads"]["1"] = "b" * 40
        snap["candidates"] = [candidate(head="b" * 40)]
        self.service.scan(snap)
        self.assertEqual(
            [j["state"] for j in self.store.jobs()], ["queued", "superseded"]
        )

    def test_scan_recovers_unpublished_superseded_round_once(self):
        c = {**candidate(), "forced": False}
        self.store.enqueue(c)
        first = self.store.job(self.store.key(c["repo"], c["number"], c["headRefOid"]))
        reason = "linked issue or PR description changed before publication"
        self.store.update(
            first["id"],
            state="superseded",
            error=reason,
            claim_attempted=1,
            comment_id=10,
        )
        second_candidate = {
            **c,
            "trigger_key": "review-context:old",
            "context_review": True,
        }
        self.store.enqueue(second_candidate)
        second = self.store.job(
            self.store.key(
                c["repo"], c["number"], c["headRefOid"], "review-context:old"
            )
        )
        self.store.update(
            second["id"],
            state="superseded",
            error=reason,
            claim_attempted=1,
            comment_id=11,
        )
        snap = {"heads": {"1": c["headRefOid"]}, "candidates": [c], "indeterminate": []}

        self.service.scan(snap)
        recovered = [j for j in self.store.jobs() if j["state"] == "queued"]
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["trigger_key"], f"recovery:{second['id']}")
        self.assertIn(recovered[0]["id"], self.service.eligible)
        self.service.scan(snap)
        self.assertEqual(len(self.store.jobs()), 3)
        self.assertIn(recovered[0]["id"], self.service.eligible)

    def test_scan_does_not_recover_other_terminal_or_uncertain_review(self):
        c = {**candidate(), "forced": False}
        self.store.enqueue(c)
        job = self.store.job(self.store.key(c["repo"], c["number"], c["headRefOid"]))
        snap = {"heads": {"1": c["headRefOid"]}, "candidates": [c], "indeterminate": []}
        for reason, attempted, claimed in (
            ("already-reviewed", 0, 0),
            ("discussion changed before publication", 1, 0),
            ("discussion changed before publication", 0, 1),
        ):
            self.store.update(
                job["id"],
                state="superseded",
                error=reason,
                review_attempted=attempted,
                claim_attempted=claimed,
            )
            self.service.scan(snap)
            self.assertEqual(len(self.store.jobs()), 1)

    def test_sqlite_cross_connection_dedup_and_active_fences(self):
        self.job()
        other = Store(self.root / "state.sqlite3", "test-bot", 2)
        try:
            self.assertFalse(other.enqueue(candidate()))
            j = self.store.claim(0)
            self.assertIsNotNone(j)
            self.assertIsNone(other.claim(1))
            self.job(head="b" * 40)
            self.assertIsNone(other.claim(1))
            self.store.update(j["id"], state="done")
            self.assertIsNotNone(other.claim(1))
        finally:
            other.close()

    def test_force_upgrades_existing_automatic_task_and_ignores_discovery_filters(self):
        job = self.job()
        self.store.update(
            job["id"],
            metadata=json.dumps({**candidate(), "forced": False}),
            error="owner-wip",
            retry_at=time.time() + 60,
        )
        self.gh.api.return_value = {
            **self.gh.pr.return_value,
            "user": {"login": "me"},
            "labels": [{"name": "do-not-merge/wip"}],
            "draft": True,
        }
        result = self.service.command("enqueue", {"pr": 1, "force": True})
        self.assertEqual(result["job"]["id"], job["id"])
        self.assertTrue(json.loads(result["job"]["metadata"])["forced"])
        self.assertIsNone(result["job"]["error"])
        self.assertEqual(result["job"]["retry_at"], 0)
        for reason in (
            "owner-wip",
            "already-reviewed",
            "merge-only-reviewed",
            "explicitly-excluded",
            "draft",
            "not-green",
        ):
            self.service.scan(
                {
                    "heads": {"1": job["head"]},
                    "candidates": [],
                    "admission": {
                        "1": {
                            "head": job["head"],
                            "state": "excluded",
                            "reason": reason,
                        }
                    },
                }
            )
            self.assertEqual(self.store.job(job["id"])["state"], "queued")
            self.assertIn(job["id"], self.service.eligible)
        changed = {"heads": {"1": "b" * 40}, "candidates": [], "admission": {}}
        self.service.scan(changed)
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.gh.pr.return_value["head"] = {"sha": "b" * 40}
        self.service.scan(changed)
        self.assertEqual(self.store.job(job["id"])["state"], "superseded")

    def test_force_admits_wip_draft_and_publishes_despite_policy_wait(self):
        self.gh.api.return_value = {
            **self.gh.pr.return_value,
            "user": {"login": "me"},
            "labels": [{"name": "do-not-merge/wip"}],
            "draft": True,
        }
        result = self.service.command("enqueue", {"pr": 1, "force": True})
        self.assertTrue(result["enqueued"])
        job = self.store.job(result["job"]["id"])
        self.gh.pr.return_value = self.gh.api.return_value
        self.service.backend = Mock()
        self.gh.owned_marker.return_value = {"state": "reviewing"}
        self.gh.create_comment.side_effect = lambda job, before_post: (
            before_post(),
            {"id": 99},
        )[1]
        self.gh.evidence.return_value = {}
        self.service.launch(self.store.slots()[0], job)
        self.workspace.prepare.assert_called_once()
        self.gh.create_comment.assert_called_once()
        self.service.save_result(
            job, self.store.slots()[0], assessment(job), "fake", "xhigh"
        )
        self.service.eligible.discard(job["id"])
        self.service.publish(self.store.job(job["id"]))
        self.gh.submit_review.assert_called_once()
        self.assertEqual(self.store.job(job["id"])["state"], "done")

    def test_draft_blocks_automatic_review_launch_and_publication(self):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        job = self.store.job(job["id"])
        self.gh.pr.return_value = {**self.gh.pr.return_value, "draft": True}
        self.service.launch(self.store.slots()[0], job)
        current = self.store.job(job["id"])
        self.assertEqual(current["state"], "queued")
        self.assertEqual(current["error"], "draft")
        self.workspace.prepare.assert_not_called()
        self.gh.create_comment.assert_not_called()
        self.store.update(job["id"], state="publishing")
        self.service.publish(self.store.job(job["id"]))
        self.gh.submit_review.assert_not_called()
        current = self.store.job(job["id"])
        self.assertEqual(current["state"], "publishing")
        self.assertEqual(current["error"], "draft")

    def test_draft_interrupts_automatic_review_and_resumes_when_ready(self):
        job = self.job()
        self.store.update(
            job["id"],
            metadata=json.dumps({**candidate(), "forced": False}),
            state="reviewing",
            slot_id=0,
            attempts=99,
        )
        turn = Mock(completed=True, model="fake", effort="xhigh")
        turn.result.side_effect = RuntimeError("draft")
        self.service.turns[0] = (turn, job["id"])
        self.service.scan(
            {
                "heads": {"1": job["head"]},
                "candidates": [],
                "admission": {
                    "1": {
                        "head": job["head"],
                        "reason": "draft",
                        "state": "excluded",
                    }
                },
            }
        )
        turn.stop.assert_called_once()
        self.assertNotIn(job["id"], self.service.eligible)
        self.service.finish(0, turn, job["id"])
        current = self.store.job(job["id"])
        self.assertEqual(current["state"], "queued")
        self.assertEqual(current["error"], "draft")
        self.service.scan(
            {
                "heads": {"1": job["head"]},
                "candidates": [candidate()],
                "admission": {
                    "1": {
                        "head": job["head"],
                        "reason": "own-unreviewed",
                        "state": "candidate",
                    }
                },
            }
        )
        self.assertIn(job["id"], self.service.eligible)
        current = self.store.job(job["id"])
        self.assertIsNone(current["error"])
        self.assertEqual(current["retry_at"], 0)

    def test_force_is_not_a_duplicate_review_override(self):
        self.gh.api.return_value = self.gh.pr.return_value
        first = self.service.command("enqueue", {"pr": 1, "force": True})
        second = self.service.command("enqueue", {"pr": 1, "force": True})
        self.assertTrue(first["enqueued"])
        self.assertFalse(second["enqueued"])
        self.assertEqual(first["job"]["id"], second["job"]["id"])
        self.assertEqual(len(self.store.jobs()), 1)

    def test_forced_review_checks_live_pr_when_snapshot_is_stale(self):
        self.gh.api.return_value = self.gh.pr.return_value
        job = self.service.command("enqueue", {"pr": 1, "force": True})["job"]
        self.service.scan({"heads": {}, "candidates": []})
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.assertIn(job["id"], self.service.eligible)
        self.gh.pr.return_value["state"] = "closed"
        self.service.scan({"heads": {}, "candidates": []})
        self.assertEqual(self.store.job(job["id"])["state"], "superseded")

    def test_force_recovers_unclaimed_snapshot_supersession(self):
        self.gh.api.return_value = self.gh.pr.return_value
        job = self.service.command("enqueue", {"pr": 1, "force": True})["job"]
        self.store.update(
            job["id"], state="superseded", error="PR closed or head changed"
        )
        result = self.service.command("enqueue", {"pr": 1, "force": True})
        self.assertTrue(result["enqueued"])
        self.assertEqual(result["job"]["state"], "queued")
        self.store.update(
            job["id"],
            state="superseded",
            error="PR closed or head changed",
            claim_attempted=1,
        )
        result = self.service.command("enqueue", {"pr": 1, "force": True})
        self.assertFalse(result["enqueued"])
        self.assertEqual(result["job"]["state"], "superseded")

    def test_merge_only_skipped_job_can_be_forced_without_replaying_remote_effects(
        self,
    ):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        self.service.scan(
            {
                "heads": {"1": job["head"]},
                "candidates": [],
                "admission": {
                    "1": {
                        "head": job["head"],
                        "state": "excluded",
                        "reason": "merge-only-reviewed",
                    }
                },
            }
        )
        self.assertEqual(self.store.job(job["id"])["state"], "superseded")
        self.gh.api.return_value = self.gh.pr.return_value
        result = self.service.command("enqueue", {"pr": 1, "force": True})
        self.assertTrue(result["enqueued"])
        self.assertEqual(result["job"]["state"], "queued")
        self.assertTrue(json.loads(result["job"]["metadata"])["forced"])
        self.assertIn(job["id"], self.service.eligible)
        # A previously claimed/published task retains its reconciliation fence.
        self.store.update(
            job["id"],
            state="superseded",
            error="merge-only-reviewed",
            claim_attempted=1,
        )
        result = self.service.command("enqueue", {"pr": 1, "force": True})
        self.assertFalse(result["enqueued"])
        self.assertEqual(result["job"]["state"], "superseded")

    def test_remote_done_prevents_review_after_database_loss(self):
        self.gh.find_comment.return_value = {"id": 99}
        self.gh.owned_marker.return_value = {"state": "done"}
        self.service.scan(
            {"heads": {"1": "a" * 40}, "candidates": [candidate()], "indeterminate": []}
        )
        job = self.store.claim(0, self.service.eligible)
        self.service.launch(self.store.slots()[0], job)
        self.assertEqual(self.store.jobs()[0]["state"], "done")
        self.assertIsNone(self.store.claim(0))

    def test_ambiguous_comment_post_does_not_post_again(self):
        j = self.job()
        self.store.update(j["id"], claim_attempted=1)
        j = self.store.claim(0)
        self.service.launch(self.store.slots()[0], j)
        self.gh.create_comment.assert_not_called()
        self.assertEqual(self.store.job(j["id"])["state"], "failed")

    def test_preflight_failure_does_not_fence_and_a_later_attempt_can_start(self):
        job = self.job()
        claimed = self.store.claim(0)
        self.gh.find_comment.side_effect = RuntimeError("TLS timeout on GET")
        with self.assertRaisesRegex(RuntimeError, "TLS timeout"):
            self.service.launch(self.store.slots()[0], claimed)
        self.assertEqual(self.store.job(job["id"])["claim_attempted"], 0)
        self.gh.create_comment.assert_not_called()

        self.store.update(job["id"], state="queued", slot_id=None)
        self.gh.find_comment.side_effect = None
        self.gh.create_comment.side_effect = lambda job, before_post: (
            before_post(),
            {"id": 99},
        )[1]
        self.gh.owned_marker.return_value = {"state": "reviewing"}
        self.gh.evidence.return_value = {}
        self.service.backend = Mock()
        self.service.launch(self.store.slots()[0], self.store.claim(0))
        self.assertEqual(self.store.job(job["id"])["comment_id"], 99)
        self.assertEqual(self.store.job(job["id"])["attempts"], 1)
        self.gh.create_comment.assert_called_once()

    def test_uncertain_initial_post_remains_fenced_and_status_requests_manual_action(
        self,
    ):
        job = self.job()

        def uncertain(job, before_post):
            before_post()
            raise RuntimeError("POST response lost")

        self.gh.create_comment.side_effect = uncertain
        with self.assertRaisesRegex(RuntimeError, "POST response lost"):
            self.service.launch(self.store.slots()[0], self.store.claim(0))
        self.assertEqual(self.store.job(job["id"])["claim_attempted"], 1)
        self.store.update(job["id"], state="queued", slot_id=None)
        self.service.launch(self.store.slots()[0], self.store.claim(0))
        self.assertEqual(self.store.job(job["id"])["state"], "failed")
        self.assertEqual(self.gh.create_comment.call_count, 1)
        self.service.refresh_status()
        alert = next(
            a for a in self.service.status["alerts"] if a["job_id"] == job["id"]
        )
        self.assertTrue(alert["manual_required"])
        self.assertIsNone(alert["next_retry_at"])
        self.assertEqual(self.service.status["unresolved_claim_count"], 1)

    def test_old_unresolved_claim_stays_visible_beyond_recent_job_limit(self):
        job = self.job()
        self.store.update(
            job["id"],
            state="failed",
            claim_attempted=1,
            error="ambiguous comment creation; remote marker absent; manual reconciliation required",
        )
        newer = self.job(pr=2)
        visible = {row["id"] for row in self.store.summaries(limit=1)}
        self.assertEqual(visible, {job["id"], newer["id"]})
        self.assertEqual(self.store.unresolved_claim_count(), 1)

    def test_lost_post_response_recovers_owned_marker_without_a_second_post(self):
        job = self.job()

        def uncertain(job, before_post):
            before_post()
            raise RuntimeError("response lost after write")

        self.gh.create_comment.side_effect = uncertain
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.service.launch(self.store.slots()[0], self.store.claim(0))
        self.store.update(job["id"], state="queued", slot_id=None)
        self.gh.find_comment.return_value = {"id": 99}
        self.gh.owned_marker.return_value = {"state": "reviewing"}
        self.gh.evidence.return_value = {}
        self.service.backend = Mock()
        self.service.launch(self.store.slots()[0], self.store.claim(0))
        recovered = self.store.job(job["id"])
        self.assertEqual(recovered["comment_id"], 99)
        self.assertEqual(recovered["attempts"], 1)
        self.assertEqual(self.gh.create_comment.call_count, 1)

    def test_claim_fence_survives_restart_and_blocks_a_second_post(self):
        job = self.job()

        def uncertain(job, before_post):
            before_post()
            raise RuntimeError("response lost")

        self.gh.create_comment.side_effect = uncertain
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.service.launch(self.store.slots()[0], self.store.claim(0))
        self.store.update(job["id"], state="queued", slot_id=None)
        self.service.close()
        self.service = Service(self.config, github=self.gh, workspace=self.workspace)
        self.store = self.service.store
        self.service.launch(self.store.slots()[0], self.store.claim(0))
        self.assertEqual(self.store.job(job["id"])["state"], "failed")
        self.assertEqual(self.gh.create_comment.call_count, 1)

    def test_legacy_initial_claim_can_be_resolved_only_with_explicit_evidence(self):
        job = self.job()
        self.store.update(
            job["id"],
            state="failed",
            claim_attempted=1,
            error="ambiguous comment creation; remote marker absent; manual reconciliation required",
        )
        args = {
            "job_id": job["id"],
            "head": job["head"],
            "post_not_sent": True,
            "reason": "service log proves GET failed before POST",
        }
        result = self.service.command("resolve_review_claim", args)
        self.assertEqual(result["state"], "queued")
        self.assertEqual(result["claim_attempted"], 0)
        self.assertEqual(
            result["data"]["claim_resolutions"][0]["reason"], args["reason"]
        )
        self.assertEqual(len(self.store.jobs()), 1)
        self.gh.create_comment.assert_not_called()
        self.gh.submit_review.assert_not_called()

    def test_legacy_claim_resolution_rejects_unproven_or_changed_targets(self):
        job = self.job()
        self.store.update(
            job["id"],
            state="failed",
            claim_attempted=1,
            error="ambiguous comment creation; remote marker absent; manual reconciliation required",
        )
        args = {
            "job_id": job["id"],
            "head": job["head"],
            "post_not_sent": True,
            "reason": "GET failed before the POST was issued",
        }
        for change in (
            {"head": "b" * 40},
            {"post_not_sent": False},
            {"reason": "short"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.service.command("resolve_review_claim", {**args, **change})
        self.gh.find_comment.return_value = {"id": 5}
        with self.assertRaisesRegex(ValueError, "remote claim exists"):
            self.service.command("resolve_review_claim", args)
        self.gh.find_comment.return_value = None
        self.gh.find_review.return_value = {"id": 6}
        with self.assertRaisesRegex(ValueError, "remote review exists"):
            self.service.command("resolve_review_claim", args)
        self.gh.find_review.return_value = None
        self.gh.pr.return_value["head"]["sha"] = "b" * 40
        with self.assertRaisesRegex(RuntimeError, "PR changed"):
            self.service.command("resolve_review_claim", args)
        self.gh.pr.return_value["head"]["sha"] = job["head"]
        self.store.update(job["id"], attempts=1)
        with self.assertRaisesRegex(ValueError, "effects or activity"):
            self.service.command("resolve_review_claim", args)
        self.assertEqual(self.store.job(job["id"])["claim_attempted"], 1)
        self.assertEqual(self.store.job(job["id"])["state"], "failed")

    def test_legacy_resolution_uses_fresh_policy_for_automatic_reviews(self):
        job = self.job()
        metadata = json.loads(job["metadata"])
        metadata["forced"] = False
        self.store.update(
            job["id"],
            state="failed",
            claim_attempted=1,
            metadata=json.dumps(metadata),
            error="ambiguous comment creation; remote marker absent; manual reconciliation required",
        )
        self.service.command(
            "resolve_review_claim",
            {
                "job_id": job["id"],
                "head": job["head"],
                "post_not_sent": True,
                "reason": "log identifies the failed GET before POST",
            },
        )
        self.assertNotIn(job["id"], self.service.eligible)
        self.service.scan(
            {
                "heads": {"1": job["head"]},
                "candidates": [{**candidate(), "forced": False}],
                "admission": {},
            }
        )
        self.assertIn(job["id"], self.service.eligible)

    def test_publication_checkpoint_survives_retry_without_model(self):
        j = self.job()
        j = self.store.claim(0)
        self.service.save_result(j, self.store.slots()[0], assessment(j))
        self.service.eligible.add(j["id"])
        self.gh.patch_comment.side_effect = RuntimeError("timeout")
        with self.assertRaises(RuntimeError):
            self.service.publish(self.store.job(j["id"]))
        self.assertEqual(self.store.job(j["id"])["state"], "publishing")
        self.assertIsNone(self.store.claim(0))
        self.gh.patch_comment.side_effect = None
        # A formal approval removes this PR from the manual queue predicate.
        self.service.eligible.clear()
        self.service.publish(self.store.job(j["id"]))
        self.assertEqual(self.store.job(j["id"])["state"], "done")
        self.gh.submit_review.assert_called_once()
        self.assertEqual(self.store.job(j["id"])["review_id"], 100)

    def test_complete_report_is_published_once_with_a_link_in_status_comment(self):
        for own in (False, True):
            with self.subTest(own=own):
                j = self.job(pr=2 if own else 1)
                j = self.store.claim(0)
                self.service.save_result(j, self.store.slots()[0], assessment(j))
                self.service.eligible.add(j["id"])
                self.gh.pr.return_value["user"]["login"] = "me" if own else "other"
                self.gh.find_review.return_value = None
                self.service.publish(self.store.job(j["id"]))
                formal = self.gh.submit_review.call_args.args
                status = self.gh.patch_comment.call_args.args
                self.assertEqual(formal[1], "COMMENT" if own else "APPROVE")
                self.assertIn("Real entrance checked.", formal[2])
                self.assertNotIn("Real entrance checked.", status[2])
                self.assertNotIn("Assessment:", status[2])
                self.assertIn("#pullrequestreview-100", status[2])
                self.assertEqual(self.store.job(j["id"])["state"], "done")

    def test_old_head_not_published_as_current_review(self):
        j = self.job()
        j = self.store.claim(0)
        self.service.save_result(j, self.store.slots()[0], assessment(j))
        self.gh.pr.return_value = {"state": "open", "head": {"sha": "c" * 40}}
        self.service.publish(self.store.job(j["id"]))
        self.assertEqual(self.store.job(j["id"])["state"], "superseded")
        self.assertEqual(self.gh.patch_comment.call_args.args[1], "superseded")

    def test_result_identity_and_shape_reject_invalid_verdict(self):
        j = self.job()
        for result in [
            dict(assessment(j), head_sha="bad"),
            dict(assessment(j), findings=["not-a-finding"]),
        ]:
            with self.assertRaises(ValueError):
                self.service.save_result(j, self.store.slots()[0], result)
        self.assertEqual(self.store.job(j["id"])["state"], "queued")

    def test_chat_steers_existing_session_instead_of_new_turn(self):
        turn = Mock()
        turn.steer.return_value = {"turnId": "turn-1"}
        self.service.backend = Mock(dead=False)
        self.service.turns[0] = (turn, None)
        response = self.service.command(
            "message", {"slot": 0, "text": "check unhappy paths"}
        )
        self.assertTrue(response["steered"])
        turn.steer.assert_called_once()
        self.service.backend.start.assert_not_called()

    def test_stale_progress_request_does_not_start_idle_conversation(self):
        self.service.backend = Mock(dead=False)
        with self.assertRaises(ValueError):
            self.service.command(
                "message",
                {"slot": 0, "expected_turn_id": "old-turn", "text": "progress"},
            )
        self.service.backend.start.assert_not_called()

    def test_model_switch_interrupts_and_continues_same_job_in_same_thread(self):
        self.service.models = [
            {
                "model": "gpt-6-astra",
                "supportedReasoningEfforts": [{"reasoningEffort": "xhigh"}],
            }
        ]
        self.service.backend = Mock(dead=False)
        job = self.job()
        job = self.store.claim(0)
        self.store.update(job["id"], comment_id=99)
        old_dir = self.root / "old-turn"
        old_dir.mkdir()
        (old_dir / "review-prompt.txt").write_text(
            f"Frozen review scope {job['head']} {old_dir}/evidence.json"
        )
        evidence = {"discussion_index": [{"body": "Unresolved question"}]}
        (old_dir / "evidence.json").write_text(json.dumps(evidence))
        (old_dir / "change.patch").write_text("diff")
        deadline = time.time() + 200
        self.store.update(job["id"], data=json.dumps({"review_deadline_at": deadline}))
        old = Mock(
            model="gpt-6.1-sol",
            effort="xhigh",
            turn_id="old-turn",
            completed=False,
            directory=old_dir,
        )
        old.completion.wait.return_value = True
        self.service.turns[0] = (old, job["id"])
        new = Mock(model="gpt-6-astra", effort="xhigh", turn_id="new-turn", started=0)
        self.service.backend.start.return_value = new
        result = self.service.command(
            "model", {"slot": 0, "model": "gpt-6-astra", "reasoning_effort": "xhigh"}
        )
        self.assertEqual(result["effective"], "native_turn_started")
        self.assertEqual(result["continued_job"], job["id"])
        old.stop.assert_called_once()
        old.completion.wait.assert_called_once_with(10)
        self.assertEqual(
            self.service.backend.start.call_args.args[0]["session_id"], "thread-0"
        )
        self.assertEqual(
            self.service.backend.start.call_args.args[0]["model"], "gpt-6-astra"
        )
        _, directory, _, prompt, _ = self.service.backend.start.call_args.args
        self.assertIn(job["head"], prompt)
        self.assertIn(str(directory / "evidence.json"), prompt)
        self.assertNotIn(str(old_dir / "evidence.json"), prompt)
        self.assertEqual(
            json.loads((directory / "evidence.json").read_text()), evidence
        )
        self.assertEqual((directory / "change.patch").read_text(), "diff")
        self.assertEqual(len(self.store.jobs()), 1)
        current = self.store.job(job["id"])
        self.assertEqual(current["comment_id"], 99)
        self.assertEqual(json.loads(current["data"])["review_deadline_at"], deadline)
        with self.assertRaisesRegex(
            ValueError, "discussion-assessment.json is required"
        ):
            self.service.save_result(
                current, self.store.slots()[0], assessment(current)
            )
        self.gh.submit_review.assert_not_called()
        self.gh.create_comment.assert_not_called()
        self.assertEqual(self.store.slots()[0]["session_id"], "thread-0")
        with self.assertRaises(ValueError):
            self.service.command("model", {"slot": 0, "model": "invalid"})

    def _begin_model_fallback(self):
        self.service.config = replace(
            self.config,
            model_fallbacks=(
                ModelFallback(
                    r"transient overload", "gpt-6-luna", "max", restore_seconds=5
                ),
            ),
        )
        self.service.models = [
            {
                "model": "gpt-6-astra",
                "supportedReasoningEfforts": [{"reasoningEffort": "xhigh"}],
            },
            {
                "model": "gpt-6-luna",
                "supportedReasoningEfforts": [{"reasoningEffort": "max"}],
            },
        ]
        self.service.backend = Mock(dead=False)
        starts = []

        def start_turn(slot, directory, workspace, prompt, schema):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "prompt.txt").write_text(prompt)
            turn = Mock(
                model=slot["model"],
                effort=slot["effort"],
                turn_id=f"turn-{len(starts) + 1}",
                directory=directory,
                session_id=slot["session_id"],
                completed=False,
                stopping_at=None,
                error=None,
                final=None,
                schema=schema,
            )
            turn.completion.wait.return_value = True
            starts.append(turn)
            return turn

        self.service.backend.start.side_effect = start_turn
        job = self.store.claim(0) if self.job() else None
        message = '{"message":"transient overload"}'
        old_dir = self.root / f"old-error-{time.time_ns()}"
        old_dir.mkdir()
        (old_dir / "review-prompt.txt").write_text("Frozen review scope " + job["head"])
        (old_dir / "evidence.json").write_text("{}")
        self.store.update(
            job["id"], data=json.dumps({"review_deadline_at": time.time() + 90})
        )
        old = Mock(
            completed=True,
            error=message,
            final=None,
            schema=None,
            directory=old_dir,
        )
        old.result.side_effect = RuntimeError(message)
        self.service.turns[0] = (old, job["id"])
        self.service.finish(0, old, job["id"])
        return job, old, self.service.turns[0][0]

    def test_fallback_cleanup_pending_retains_the_review_lease(self):
        self.service.config = replace(
            self.config,
            model_fallbacks=(ModelFallback("transient overload", "gpt-6-luna", "max"),),
        )
        self.service.models = [
            {
                "model": "gpt-6-luna",
                "supportedReasoningEfforts": [{"reasoningEffort": "max"}],
            }
        ]
        self.service.backend = Mock(dead=False)
        job = self.job()
        job = self.store.claim(0)
        previous_data = {"review_deadline_at": time.time() + 90}
        self.store.update(job["id"], data=json.dumps(previous_data))
        directory = self.root / "fallback-cleanup"
        directory.mkdir()
        (directory / "review-prompt.txt").write_text("Frozen review scope")
        (directory / "evidence.json").write_text("{}")
        turn = Mock(completed=True, error="transient overload", directory=directory)
        turn.result.side_effect = RuntimeError("transient overload")
        turn.release.side_effect = [
            CleanupPending("remote tools are still running"),
            None,
        ]
        self.service.turns[0] = (turn, job["id"])

        self.service.finish(0, turn, job["id"])
        current = self.store.job(job["id"])
        self.assertEqual((current["state"], current["slot_id"]), ("reviewing", 0))
        self.assertEqual(json.loads(current["data"]), previous_data)
        self.assertIs(self.service.turns[0][0], turn)
        self.service.backend.start.assert_not_called()
        self.assertEqual(list(self.service.job_dir(job).glob("model-fallback-*")), [])

        self.service.finish(0, turn, job["id"])
        self.assertEqual(turn.release.call_count, 2)
        self.service.backend.start.assert_called_once()
        self.assertEqual(self.store.job(job["id"])["state"], "reviewing")

    def test_cyber_policy_failure_retires_session_without_retry_or_fallback(self):
        self.service.config = replace(
            self.config, model_fallbacks=(ModelFallback("cyberPolicy", "gpt-6-luna"),)
        )
        self.service.backend = Mock(dead=False)
        job = self.job()
        claimed = self.store.claim(0)
        self.assertEqual(claimed["id"], job["id"])
        slot = self.store.slots()[0]
        self.assertEqual(slot["session_id"], "thread-0")
        message = '{"message":"upstream rejected by cyberPolicy"}'
        directory = self.root / f"policy-{time.time_ns()}"
        directory.mkdir()
        (directory / "prompt.txt").write_text("Frozen review scope " + claimed["head"])
        turn = Mock(
            completed=True,
            error=message,
            final=None,
            schema=None,
            directory=directory,
        )
        turn.result.side_effect = RuntimeError(message)
        self.service.turns[0] = (turn, claimed["id"])
        self.service.finish(0, turn, claimed["id"])

        updated = self.store.slots()[0]
        self.assertIsNone(updated["session_id"])
        self.assertEqual(updated["generation"], slot["generation"] + 1)
        current = self.store.job(claimed["id"])
        self.assertEqual(current["state"], "failed")
        self.assertIn("cyberPolicy", current["error"])
        self.service.backend.start.assert_not_called()
        for fresh in (False, True):
            with self.assertRaisesRegex(ValueError, "blocked by model safety policy"):
                self.service.command(
                    "retry_job", {"job_id": claimed["id"], "fresh_session": fresh}
                )
        with self.assertRaisesRegex(ValueError, "blocked by model safety policy"):
            self.service.command(
                "retry_job",
                {
                    "job_id": claimed["id"],
                    "fresh_session": True,
                    "allow_model_policy_rejection": True,
                },
            )

    def test_matching_turn_error_switches_and_restores_on_deadline(self):
        job, old, fallback = self._begin_model_fallback()
        self.assertEqual(fallback.model, "gpt-6-luna")
        self.assertEqual(fallback.effort, "max")
        current = self.store.job(job["id"])
        self.assertEqual(current["state"], "reviewing")
        self.assertEqual(current["attempts"], job["attempts"])
        deadline = json.loads(current["data"])["review_deadline_at"]
        self.assertIsNone(current["error"])
        slot = self.store.slots()[0]
        self.assertEqual(slot["model"], "gpt-6-astra")
        self.assertEqual(slot["effort"], "xhigh")
        old.release.assert_called_once()
        recovery = self.service.model_recoveries[0]
        self.assertLessEqual(recovery["due"] - time.monotonic(), 5)

        self.service.process_model_recoveries()
        fallback.stop.assert_not_called()
        self.assertEqual(self.service.backend.start.call_count, 1)

        recovery["due"] = 0
        self.service.process_model_recoveries()
        fallback.stop.assert_called_once()
        fallback.completion.wait.assert_called_once_with(10)
        self.assertEqual(self.service.backend.start.call_count, 2)
        restored = self.service.turns[0][0]
        self.assertEqual(restored.model, "gpt-6-astra")
        self.assertEqual(restored.effort, "xhigh")
        self.assertNotIn(0, self.service.model_recoveries)
        current = self.store.job(job["id"])
        self.assertEqual(current["state"], "reviewing")
        self.assertEqual(json.loads(current["data"])["review_deadline_at"], deadline)

    def test_fallback_restore_does_not_interrupt_replaced_turn(self):
        job, _, _ = self._begin_model_fallback()
        replacement = Mock(turn_id="operator-turn", completed=False)
        self.service.turns[0] = (replacement, job["id"])
        self.service.model_recoveries[0]["due"] = 0

        self.service.process_model_recoveries()

        replacement.stop.assert_not_called()
        self.assertEqual(self.service.backend.start.call_count, 1)
        self.assertNotIn(0, self.service.model_recoveries)

    def test_second_transient_error_in_same_attempt_does_not_loop_fallback(self):
        job, _, fallback = self._begin_model_fallback()
        message = '{"message":"transient overload"}'
        fallback.completed = True
        fallback.error = message
        fallback.final = None
        fallback.result.side_effect = RuntimeError(message)

        self.service.finish(0, fallback, job["id"])

        queued = self.store.job(job["id"])
        self.assertEqual(queued["state"], "queued")
        self.assertGreaterEqual(queued["retry_at"], time.time() + 50)
        self.assertEqual(self.service.backend.start.call_count, 1)
        self.assertNotIn(0, self.service.model_recoveries)

    def test_nonmatching_turn_error_keeps_normal_retry_and_model(self):
        self.service.config = replace(
            self.config,
            model_fallbacks=(ModelFallback(r"cyberPolicy", "gpt-6-luna"),),
        )
        job = self.store.claim(0) if self.job() else None
        message = '{"message":"ordinary transport failure"}'
        old = Mock(completed=True, error=message, final=None, schema=None)
        old.result.side_effect = RuntimeError(message)
        self.service.turns[0] = (old, job["id"])

        self.service.finish(0, old, job["id"])

        queued = self.store.job(job["id"])
        self.assertEqual(queued["state"], "queued")
        self.assertGreaterEqual(queued["retry_at"], time.time() + 50)
        self.assertNotIn(0, self.service.model_recoveries)
        self.assertEqual(self.store.slots()[0]["model"], "gpt-6-astra")

    def test_fallback_lookup_failure_requeues_completed_review(self):
        self.service.config = replace(
            self.config,
            model_fallbacks=(ModelFallback(r"transient overload", "gpt-6-luna"),),
        )
        self.service.models = [
            {
                "model": "gpt-6-luna",
                "supportedReasoningEfforts": [{"reasoningEffort": "xhigh"}],
            }
        ]
        self.service.backend = Mock(dead=False)
        self.gh.pr.side_effect = RuntimeError("GitHub unavailable")
        job = self.store.claim(0) if self.job() else None
        message = '{"message":"transient overload"}'
        old = Mock(completed=True, error=message, final=None, schema=None)
        old.result.side_effect = RuntimeError(message)
        self.service.turns[0] = (old, job["id"])

        self.service.finish(0, old, job["id"])

        queued = self.store.job(job["id"])
        self.assertEqual(queued["state"], "queued")
        self.assertGreaterEqual(queued["retry_at"], time.time() + 50)
        self.assertNotIn(0, self.service.turns)
        self.service.backend.start.assert_not_called()
        old.release.assert_called_once()

    def test_failed_native_interruption_fences_model_switch(self):
        self.service.models = [
            {
                "model": "gpt-6-astra",
                "supportedReasoningEfforts": [{"reasoningEffort": "xhigh"}],
            }
        ]
        self.service.backend = Mock(dead=False)
        old = Mock(model="gpt-6.1-sol", effort="xhigh", completed=False)
        old.completion.wait.return_value = False
        self.service.turns[0] = (old, None)
        with self.assertRaises(RuntimeError):
            self.service.command(
                "model",
                {"slot": 0, "model": "gpt-6-astra", "reasoning_effort": "xhigh"},
            )
        self.service.backend.start.assert_not_called()
        self.service.backend.close.assert_called_once()

    def test_actual_review_entry_includes_core_contract(self):
        from mo_bot.service import review_instructions

        self.service.backend = Mock(dead=False)
        self.gh.evidence.return_value = {"comments": []}
        job = self.job()
        work = {**candidate(pr=2), "kind": "work", "trigger_key": "repair"}
        self.store.enqueue(work)
        key = self.store.work_key(work)
        stage = self.root / "jobs" / key / "final_review-1"
        stage.mkdir(parents=True)
        (stage / "ledger.json").write_text('{"checks":[]}')
        self.store.update(
            key,
            state="done",
            phase="final_review",
            data=json.dumps(
                {
                    "candidate": job["head"],
                    "final_review": {
                        "artifact": str(stage),
                        "effort": "xhigh",
                        "result": {
                            "candidate_head": job["head"],
                            "accepted": True,
                            "validation_complete": True,
                        },
                    },
                }
            ),
        )
        self.store.update(job["id"], comment_id=99)
        self.service.launch(self.store.slots()[0], self.store.job(job["id"]))
        prompt = self.service.backend.start.call_args.args[3]
        self.assertIn(review_instructions(), prompt)
        self.assertIn("writable and included in the turn's writable roots", prompt)
        self.assertIn("Never skip these", prompt)
        self.assertIn(job["head"], prompt)
        self.assertIn(job["id"], prompt)
        self.assertEqual(
            self.service.backend.start.call_args.args[4]["properties"]["decision"][
                "enum"
            ],
            ["approve", "request_changes", "unchanged"],
        )

        manifest = json.loads(
            (self.root / "jobs" / job["id"] / "attempt-1/evidence.json").read_text()
        )
        self.assertIn("local_validation", manifest)
        self.assertEqual(manifest["local_validation"][0]["job_id"], key)
        self.assertEqual(manifest["local_validation"][0]["candidate_head"], job["head"])
        self.assertIn("local_validation", prompt)

    def test_review_prompt_records_fetched_target_and_selected_policy(self):
        self.service.backend = Mock(dead=False)
        self.gh.evidence.return_value = {}
        job = self.job()
        self.store.update(job["id"], comment_id=99)
        directory = self.root / "jobs" / job["id"] / "attempt-1"
        entry = directory / "review-policy/.agents/skills/mo-self-review/SKILL.md"
        self.workspace.review_policy.return_value = entry
        self.service.launch(self.store.slots()[0], self.store.job(job["id"]))
        self.workspace.review_policy.assert_called_once_with("c" * 40, directory)
        self.assertIn(str(entry), self.service.backend.start.call_args.args[3])
        self.assertEqual(
            json.loads((directory / "evidence.json").read_text())["review_base"],
            dict(
                branch="main",
                sha="c" * 40,
                merge_base="b" * 40,
                policy_entry=str(entry),
            ),
        )

    def test_new_review_loads_edited_skill_without_restart(self):
        skill = self.root / "SKILL.md"
        skill.write_text("---\nname: test\n---\nPolicy one")
        self.service.backend = Mock(dead=False)
        self.gh.evidence.return_value = {}
        with patch("mo_bot.service.REVIEW_SKILL", skill):
            for number, policy in ((1, "Policy one"), (2, "Policy two")):
                skill.write_text("---\nname: test\n---\n" + policy)
                job = self.job(pr=number)
                self.store.update(job["id"], comment_id=99)
                self.service.launch(self.store.slots()[0], self.store.job(job["id"]))
                prompt = self.service.backend.start.call_args.args[3]
                self.assertIn(policy, prompt)
                if number == 2:
                    self.assertNotIn("Policy one", prompt)

    def test_publication_event_mapping_and_self_author_guard(self):
        finding = dict(
            priority="P2", file="a.py", line=1, trigger="x", impact="y", evidence="z"
        )
        for number, (decision, author, event) in enumerate(
            (
                ("approve", "other", "APPROVE"),
                ("request_changes", "other", "REQUEST_CHANGES"),
                ("needs_validation", "other", "COMMENT"),
                ("approve", "me", "COMMENT"),
                ("request_changes", "me", "COMMENT"),
                ("needs_validation", "me", "COMMENT"),
                ("approve", "bot-account", "COMMENT"),
            ),
            1,
        ):
            with self.subTest(decision=decision, author=author):
                self.gh.author = "bot-account"
                self.gh.pr.return_value["user"]["login"] = author
                self.gh.find_review.return_value = None
                job = self.job(pr=number)
                result = dict(
                    assessment(job),
                    decision=decision,
                    findings=[finding] if decision == "request_changes" else [],
                )
                if decision == "needs_validation":
                    # Already-checkpointed historical assessments still publish;
                    # they must not pass through the new-result admission gate.
                    self.store.update(
                        job["id"],
                        state="publishing",
                        result=json.dumps(
                            {
                                "assessment": result,
                                "session_id": "old-thread",
                                "slot": 0,
                                "generation": 0,
                            }
                        ),
                    )
                else:
                    self.service.save_result(job, self.store.slots()[0], result)
                self.service.eligible.add(job["id"])
                self.service.publish(self.store.job(job["id"]))
                self.assertEqual(self.gh.submit_review.call_args.args[1], event)
                saved = self.store.job(job["id"])
                self.assertEqual(saved["state"], "done")
                self.assertEqual(saved["review_event"], event)

    def test_saved_own_pr_review_publishes_when_mergeability_drops(self):
        job = self.job()
        self.gh.pr.return_value["user"] = {"login": "me"}
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.service.eligible.discard(job["id"])
        self.service.admission["1"] = {
            "head": job["head"],
            "state": "excluded",
            "reason": "self-authored",
        }

        self.service.publish(self.store.job(job["id"]))

        self.gh.submit_review.assert_called_once()
        self.assertEqual(self.gh.submit_review.call_args.args[1], "COMMENT")
        saved = self.store.job(job["id"])
        self.assertEqual(saved["state"], "done")
        self.assertEqual(saved["review_event"], "COMMENT")

    def test_completed_review_publishes_without_discovery_admission(self):
        for number, reason in enumerate(
            ("not-green", "missing", "merge-conflict", "refreshing"), 1
        ):
            with self.subTest(reason=reason):
                job = self.job(pr=number)
                self.store.update(
                    job["id"],
                    metadata=json.dumps({**candidate(pr=number), "forced": False}),
                )
                job = self.store.job(job["id"])
                self.service.save_result(job, self.store.slots()[0], assessment(job))
                saved_result = self.store.job(job["id"])["result"]
                self.service.admission[str(number)] = {
                    "head": job["head"],
                    "state": "excluded",
                    "reason": reason,
                }
                self.service.eligible.clear()
                self.gh.find_review.return_value = None
                self.service.refresh_status()
                status = next(
                    j for j in self.service.status["jobs"] if j["id"] == job["id"]
                )
                self.assertIsNone(status["wait_reason"])
                self.service.publish(self.store.job(job["id"]))
                saved = self.store.job(job["id"])
                self.assertEqual(saved["state"], "done")
                self.assertEqual(saved["result"], saved_result)
                self.assertEqual(saved["attempts"], job["attempts"])
        self.assertEqual(self.gh.submit_review.call_count, 4)
        self.workspace.prepare.assert_not_called()

    def test_ci_failure_does_not_bypass_head_validation(self):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        job = self.store.job(job["id"])
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.service.admission["1"] = {"head": job["head"], "reason": "not-green"}
        self.service.eligible.clear()
        self.gh.pr.return_value["head"]["sha"] = "c" * 40
        self.service.publish(self.store.job(job["id"]))
        self.assertEqual(self.store.job(job["id"])["state"], "superseded")
        self.gh.submit_review.assert_not_called()

    def test_active_task_wait_clears_old_error_once_and_publishes_on_release(self):
        job = self.job()
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.service.eligible.add(job["id"])
        saved_result = self.store.job(job["id"])["result"]
        self.store.update(job["id"], error="old transport error", retry_at=time.time())
        with patch.object(self.store, "pr_busy", return_value={"id": "repair"}):
            self.service.publish(self.store.job(job["id"]))
            waiting = self.store.job(job["id"])
            self.assertIsNone(waiting["error"])
            self.assertEqual(waiting["retry_at"], 0)
            with patch.object(self.store, "update", wraps=self.store.update) as update:
                for _ in range(3):
                    self.service.publish(waiting)
                update.assert_not_called()
        self.gh.pr.assert_not_called()
        self.gh.submit_review.assert_not_called()
        self.service.publish(self.store.job(job["id"]))
        self.gh.submit_review.assert_called_once()
        completed = self.store.job(job["id"])
        self.assertEqual(completed["state"], "done")
        self.assertEqual(completed["result"], saved_result)

    def test_uncertain_review_post_is_not_repeated_when_marker_absent(self):
        job = self.job()
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.service.eligible.add(job["id"])

        def uncertain_post(*args, before_post):
            before_post()
            raise RuntimeError("uncertain POST")

        self.gh.submit_review.side_effect = uncertain_post
        with self.assertRaises(RuntimeError):
            self.service.publish(self.store.job(job["id"]))
        saved = self.store.job(job["id"])
        self.assertEqual(saved["state"], "publishing")
        self.assertTrue(saved["review_attempted"])
        self.service.publish(saved)
        self.gh.submit_review.assert_called_once()
        self.assertEqual(self.store.job(job["id"])["state"], "failed")
        self.assertIn("manual reconciliation", self.store.job(job["id"])["error"])

    def test_reconcile_failed_review_reuses_existing_delivery(self):
        job = self.job()
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.store.update(
            job["id"],
            state="failed",
            comment_id=99,
            review_attempted=1,
            review_event="APPROVE",
            error="ambiguous POST",
        )
        self.gh.find_review.return_value = {"id": 101}

        recovered = self.service.command("reconcile", {"job_id": job["id"]})
        self.assertEqual(recovered["state"], "publishing")
        # A lost command response can be retried without resetting backoff or
        # producing any GitHub writes.
        self.store.update(job["id"], retry_at=12345)
        recovered = self.service.command("reconcile", {"job_id": job["id"]})
        self.assertEqual(recovered["state"], "publishing")
        self.assertEqual(recovered["retry_at"], 12345)
        self.gh.submit_review.assert_not_called()
        self.gh.patch_comment.assert_not_called()
        self.service.publish(self.store.job(job["id"]))
        recovered = self.store.job(job["id"])
        self.assertEqual((recovered["state"], recovered["review_id"]), ("done", 101))
        self.gh.validate_review.assert_called_once()
        self.gh.submit_review.assert_not_called()
        recovered = self.service.command("reconcile", {"job_id": job["id"]})
        self.assertEqual((recovered["state"], recovered["review_id"]), ("done", 101))
        self.gh.patch_comment.assert_called_once()

    def test_reconcile_failed_review_without_marker_never_reposts(self):
        job = self.job()
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.store.update(
            job["id"],
            state="failed",
            comment_id=99,
            review_attempted=1,
            review_event="COMMENT",
            error="ambiguous POST",
            metadata=json.dumps({**candidate(), "forced": False}),
        )
        self.gh.pr.return_value["user"] = {"login": "me"}
        self.gh.pr.return_value["draft"] = True
        self.gh.find_review.return_value = None

        self.service.command("reconcile", {"job_id": job["id"]})
        self.service.publish(self.store.job(job["id"]))

        self.assertEqual(self.store.job(job["id"])["state"], "failed")
        self.gh.submit_review.assert_not_called()
        self.gh.patch_comment.assert_not_called()

    def test_uncertain_post_reconciles_remote_review_after_eligibility_changes(self):
        job = self.job()
        self.gh.evidence.return_value = {}
        self.store.update(job["id"], comment_id=99)
        self.service.prepare_review(self.store.slots()[0], self.store.job(job["id"]))
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.service.eligible.add(job["id"])

        def lost_response(*args, before_post):
            before_post()
            raise RuntimeError("response lost")

        self.gh.submit_review.side_effect = lost_response
        with self.assertRaises(RuntimeError):
            self.service.publish(self.store.job(job["id"]))
        # Recreate the coordinator: reconciliation relies on SQLite, not memory.
        self.service.close()
        self.service = Service(self.config, github=self.gh, workspace=self.workspace)
        self.store = self.service.store
        self.gh.find_review.return_value = {"id": 101}
        self.gh.pr.return_value["base"]["ref"] = "4.2-dev"
        self.service.eligible.clear()
        self.service.publish(self.store.job(job["id"]))
        self.assertEqual(self.store.job(job["id"])["state"], "done")
        self.assertEqual(self.store.job(job["id"])["review_id"], 101)
        self.gh.submit_review.assert_called_once()
        self.gh.validate_review.assert_called_once()
        self.assertEqual(len(self.store.jobs()), 1)

    def test_uncertain_post_reconciles_after_pr_becomes_draft_or_wip(self):
        for number, wait_reason in enumerate(("draft", "owner-wip"), start=1):
            with self.subTest(wait_reason=wait_reason):
                job = self.job(pr=number)
                self.store.update(
                    job["id"],
                    metadata=json.dumps({**candidate(pr=number), "forced": False}),
                    comment_id=99,
                )
                self.service.save_result(job, self.store.slots()[0], assessment(job))
                self.gh.pr.return_value = {
                    "state": "open",
                    "head": {"sha": job["head"]},
                    "base": {"ref": "main", "sha": "b" * 40},
                    "user": {"login": "me"},
                }
                self.gh.find_review.return_value = None

                def lost_response(*args, before_post):
                    before_post()
                    raise RuntimeError("response lost")

                self.gh.submit_review.side_effect = lost_response
                before = self.gh.submit_review.call_count
                with self.assertRaises(RuntimeError):
                    self.service.publish(self.store.job(job["id"]))
                self.assertTrue(self.store.job(job["id"])["review_attempted"])

                self.gh.find_review.return_value = {"id": 100 + number}
                if wait_reason == "draft":
                    self.gh.pr.return_value["draft"] = True
                else:
                    self.gh.pr.return_value["labels"] = [{"name": "do-not-merge/wip"}]
                self.service.publish(self.store.job(job["id"]))
                recovered = self.store.job(job["id"])
                self.assertEqual(
                    (recovered["state"], recovered["review_id"]), ("done", 100 + number)
                )
                self.assertEqual(self.gh.submit_review.call_count, before + 1)

    def test_retarget_replaces_unpublished_context_review_with_full_review(self):
        c = {**candidate(), "context_review": True, "forced": False}
        prior = {
            "id": 98,
            "state": "APPROVED",
            "commit_id": c["headRefOid"],
            "submitted_at": "2026-11-19T00:00:00Z",
            "user": {"login": "me"},
            "body": marker(
                "test-bot", {"id": "prior", "head": c["headRefOid"]}, "review"
            ),
        }
        self.gh.evidence.return_value = {"reviews": [prior]}
        self.store.enqueue(c)
        original_id = self.store.key(c["repo"], c["number"], c["headRefOid"])
        slot = self.store.slots()[0]
        self.store.update(original_id, comment_id=99)
        original = self.service.prepare_review(slot, self.store.job(original_id))["job"]
        self.service.save_result(
            original, slot, {**assessment(original), "decision": "unchanged"}
        )
        saved = self.store.job(original_id)
        self.gh.pr.return_value["base"] = {"ref": "4.2-dev", "sha": "d" * 40}

        self.service.publish(saved)

        self.gh.submit_review.assert_not_called()
        old = self.store.job(original_id)
        self.assertEqual(old["state"], "superseded")
        self.assertEqual(old["result"], saved["result"])
        self.assertIn("from `main` to `4.2-dev`", old["error"])
        (new,) = self.store.jobs(("queued",))
        self.assertEqual(new["head"], saved["head"])

        follow_up = {**c, "trigger_key": "discussion:current"}
        for reason, candidates in (
            ("already-reviewed", []),
            ("discussion-updated", [follow_up]),
        ):
            self.service.scan(
                {
                    "heads": {"1": c["headRefOid"]},
                    "candidates": candidates,
                    "admission": {"1": {"head": c["headRefOid"], "reason": reason}},
                }
            )
            self.assertIn(new["id"], self.service.eligible)
            self.assertEqual(len(self.store.jobs()), 2)

        job = self.store.claim(slot["id"], self.service.eligible)
        self.assertEqual(job["id"], new["id"])
        self.store.update(job["id"], comment_id=100)
        prepared = self.service.prepare_review(slot, self.store.job(job["id"]))
        self.assertIn("target branch=4.2-dev", prepared["prompt"])
        self.assertIn("requires a complete review", prepared["prompt"])
        self.service.save_result(prepared["job"], slot, assessment(prepared["job"]))
        self.service.publish(self.store.job(job["id"]))
        self.gh.submit_review.assert_called_once()
        self.assertEqual(self.gh.submit_review.call_args.args[0]["id"], new["id"])

    def test_publication_checks_legacy_target_branch_but_allows_advancing_tip(self):
        self.gh.evidence.return_value = {}
        slot = self.store.slots()[0]
        for number, target in ((1, "4.2-dev"), (2, "main")):
            with self.subTest(target=target):
                self.gh.pr.return_value["base"] = {"ref": "main", "sha": "b" * 40}
                job = self.job(pr=number)
                self.store.update(job["id"], comment_id=99)
                prepared = self.service.prepare_review(slot, self.store.job(job["id"]))
                metadata = json.loads(prepared["job"]["metadata"])
                metadata.pop("review_base_branch")
                self.store.update(job["id"], metadata=json.dumps(metadata))
                self.service.save_result(
                    self.store.job(job["id"]), slot, assessment(job)
                )
                self.gh.pr.return_value["base"] = {"ref": target, "sha": "d" * 40}
                self.service.publish(self.store.job(job["id"]))
                self.assertEqual(
                    self.store.job(job["id"])["state"],
                    "done" if target == "main" else "superseded",
                )
        self.gh.submit_review.assert_called_once()

    def test_changed_head_before_publication_does_not_submit_review(self):
        job = self.job()
        self.service.save_result(job, self.store.slots()[0], assessment(job))
        self.gh.pr.return_value["head"]["sha"] = "b" * 40
        self.service.publish(self.store.job(job["id"]))
        self.gh.submit_review.assert_not_called()
        self.assertEqual(self.store.job(job["id"])["state"], "superseded")

    def test_findings_and_verdict_must_agree(self):
        job = self.job()
        finding = dict(
            priority="P2", file="a.py", line=1, trigger="x", impact="y", evidence="z"
        )
        for decision, findings in (
            ("approve", [finding]),
            ("needs_validation", [finding]),
            ("request_changes", []),
        ):
            with self.subTest(decision=decision), self.assertRaises(ValueError):
                self.service.save_result(
                    job,
                    self.store.slots()[0],
                    dict(assessment(job), decision=decision, findings=findings),
                )

    def test_new_needs_validation_result_cannot_reach_publication(self):
        job = self.job()
        with self.assertRaisesRegex(ValueError, "invalid result enum"):
            self.service.save_result(
                job,
                self.store.slots()[0],
                dict(assessment(job), decision="needs_validation"),
            )
        saved = self.store.job(job["id"])
        self.assertEqual(saved["state"], "queued")
        self.assertIsNone(saved["result"])
        self.gh.submit_review.assert_not_called()

    def test_existing_database_migrates_without_replaying_completed_jobs(self):
        job = self.job()
        self.store.update(job["id"], state="done")
        self.store.db.execute("DROP INDEX active_pr")
        for column in ("review_id", "review_event", "review_attempted"):
            self.store.db.execute(f"ALTER TABLE jobs DROP COLUMN {column}")
        self.store.db.execute(
            "CREATE UNIQUE INDEX active_pr ON jobs(repo,pr) WHERE state IN ('reviewing','publishing','canceling')"
        )
        self.store.db.commit()
        other = Store(self.root / "state.sqlite3", "test-bot", 2)
        try:
            saved = other.job(job["id"])
            self.assertEqual(saved["state"], "done")
            self.assertFalse(saved["review_attempted"])
            self.assertIsNone(saved["review_id"])
            self.assertIsNone(other.claim(0))
        finally:
            other.close()

    def test_recovered_same_head_review_is_superseded_but_transient_ci_waits(self):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        snapshot = {
            "heads": {"1": job["head"]},
            "candidates": [],
            "indeterminate": [],
            "admission": {
                "1": {"head": job["head"], "state": "excluded", "reason": "not-green"}
            },
        }
        self.service.scan(snapshot)
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.service.refresh_status()
        status = self.service.status["jobs"][0]
        self.assertFalse(status["dispatchable"])
        self.assertEqual(status["wait_reason"], "not-green")
        snapshot["admission"]["1"]["reason"] = "already-reviewed"
        self.service.scan(snapshot)
        self.assertEqual(self.store.job(job["id"])["state"], "superseded")
        self.assertEqual(self.store.job(job["id"])["error"], "already-reviewed")
        self.assertIsNone(self.store.claim(0, self.service.eligible))
        self.service.scan(snapshot)
        self.assertEqual(len(self.store.jobs()), 1)

    def test_new_decisive_review_cancels_running_automatic_job(self):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        self.store.claim(0)
        self.service.scan(
            {
                "heads": {"1": job["head"]},
                "candidates": [],
                "indeterminate": [],
                "admission": {
                    "1": {
                        "head": job["head"],
                        "reason": "already-reviewed",
                        "state": "excluded",
                    }
                },
            }
        )
        self.assertEqual(self.store.job(job["id"])["state"], "canceling")
        self.assertIsNone(self.store.claim(1))

    def test_explicit_force_and_uncertain_post_are_not_canceled_by_review_gate(self):
        for number, forced, posted, state in [
            (1, True, False, "queued"),
            (2, False, True, "publishing"),
        ]:
            job = self.job(pr=number)
            self.store.update(
                job["id"],
                metadata=json.dumps({**candidate(number), "forced": forced}),
                state=state,
                review_attempted=int(posted),
            )
        self.service.scan(
            {
                "heads": {"1": "a" * 40, "2": "a" * 40},
                "candidates": [],
                "indeterminate": [],
                "admission": {
                    str(n): {
                        "head": "a" * 40,
                        "reason": "already-reviewed",
                        "state": "excluded",
                    }
                    for n in [1, 2]
                },
            }
        )
        self.assertEqual(
            [j["state"] for j in self.store.jobs()], ["publishing", "queued"]
        )

    def test_invalid_snapshot_does_not_close_or_admit_any_job(self):
        job = self.job()
        self.service.eligible.add(job["id"])
        with self.assertRaises(ValueError):
            self.service.scan(
                {"heads": {}, "candidates": [candidate()], "admission": {}}
            )
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.assertIn(job["id"], self.service.eligible)

    def test_lock_precedes_migration_and_duplicate_cannot_resize_pool(self):
        before = [dict(s) for s in self.store.slots()]
        with self.assertRaises(BlockingIOError):
            Service(
                replace(self.config, sessions=1, worker_sessions=2),
                github=self.gh,
                workspace=self.workspace,
            )
        self.assertEqual([dict(s) for s in self.store.slots()], before)

    def test_review_budget_survives_new_turn_and_stops_automatic_retry(self):
        job = self.store.claim(0, {self.job()["id"]})
        self.store.update(job["id"], comment_id=99)
        self.gh.evidence.return_value = {}
        self.service.backend = Mock(dead=False)
        self.service.launch(self.store.slots()[0], self.store.job(job["id"]))
        current = self.store.job(job["id"])
        deadline = json.loads(current["data"])["review_deadline_at"]
        self.assertGreater(deadline, time.time())
        directory = Path(current["turn_dir"])
        (directory / "events.jsonl").touch()

        # A fresh native turn has barely started, but its original review has
        # run out of time. A successful interrupt releases the existing lease.
        turn = Mock(
            completed=False,
            started=time.monotonic(),
            error=None,
            directory=directory,
            session_id="thread-0",
        )

        def stop():
            turn.completed = True
            turn.result.side_effect = RuntimeError('"interrupted"')

        turn.stop.side_effect = stop
        self.service.turns[0] = (turn, job["id"])
        self.service.dispatch_control["paused"] = True
        with patch("mo_bot.service.time.time", return_value=deadline + 1):
            self.service.tick()
        stopped = self.store.job(job["id"])
        self.assertEqual(stopped["state"], "failed")
        self.assertEqual(stopped["error"], REVIEW_BUDGET_EXHAUSTED)
        self.assertEqual(stopped["attempts"], 1)
        turn.stop.assert_called_once()
        turn.release.assert_called_once()
        self.assertNotIn(0, self.service.turns)
        self.gh.submit_review.assert_not_called()

    def test_expired_review_is_not_started_after_restart(self):
        job = self.job()
        deadline = time.time() - 10
        self.store.update(
            job["id"], data=json.dumps({"review_deadline_at": deadline}), attempts=1
        )
        self.service.close()
        self.service = Service(self.config, github=self.gh, workspace=self.workspace)
        self.store = self.service.store
        self.store.slot_update(0, ready=1, session_id="new-thread")
        claimed = self.store.claim(0, {job["id"]})
        self.service.backend = Mock(dead=False)
        self.service.launch(self.store.slots()[0], claimed)
        self.service.backend.start.assert_not_called()
        self.gh.pr.assert_not_called()
        stopped = self.store.job(job["id"])
        self.assertEqual(stopped["state"], "failed")
        self.assertEqual(stopped["error"], REVIEW_BUDGET_EXHAUSTED)

    def test_explicit_retry_renews_stopped_review_budget_without_new_session(self):
        job = self.job()
        self.store.update(
            job["id"],
            state="failed",
            attempts=3,
            slot_id=1,
            error=REVIEW_BUDGET_EXHAUSTED,
            claim_attempted=1,
            comment_id=99,
            data=json.dumps({"review_deadline_at": time.time() - 10}),
            turn_dir=str(self.root / "previous-attempt"),
        )
        sessions = [s["session_id"] for s in self.store.slots()]
        result = self.service.command("retry_job", {"job_id": job["id"]})
        self.assertEqual(result["state"], "queued")
        self.assertIsNone(result["slot_id"])
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(result["comment_id"], 99)
        self.assertEqual(result["data"]["review_recovery_base"], 3)
        self.assertNotIn("review_deadline_at", result["data"])
        self.assertEqual([s["session_id"] for s in self.store.slots()], sessions)
        self.assertIn(job["id"], self.service.eligible)

    def test_fresh_review_retry_pins_new_threads_and_retains_identity(self):
        for number, slot in ((1, 0), (2, 1)):
            job = self.job(pr=number)
            self.store.update(
                job["id"],
                state="failed",
                attempts=3,
                comment_id=99 + number,
                claim_attempted=1,
            )
            result = self.service.command(
                "retry_job", {"job_id": job["id"], "fresh_session": True}
            )
            self.assertEqual(result["state"], "queued")
            self.assertEqual(result["slot_id"], slot)
            self.assertEqual(result["attempts"], 3)
            self.assertEqual(result["comment_id"], 99 + number)
            self.assertEqual(result["data"]["review_recovery_base"], 3)
            selected = self.store.slots()[slot]
            self.assertIsNone(selected["session_id"])
            self.assertEqual(selected["ready"], 0)
            self.assertEqual(selected["generation"], 1)
            self.assertIn(job["id"], self.service.eligible)
        # A slot cannot steal a task reserved for the other fresh thread.
        self.store.slot_update(1, ready=1, session_id="new-1")
        claimed = self.store.claim(1, self.service.eligible)
        self.assertEqual(claimed["pr"], 2)
        self.gh.submit_review.assert_not_called()

    def test_fresh_review_retry_refuses_unsafe_replay_without_slot_changes(self):
        job = self.job()
        self.store.update(job["id"], state="failed", comment_id=99)
        before = [dict(s) for s in self.store.slots()]
        for fields in (
            {"review_attempted": 1},
            {"review_id": 77},
            {"review_event": "APPROVE"},
            {"result": "{}"},
            {"state": "done"},
        ):
            with self.subTest(fields=fields):
                self.store.update(job["id"], **fields)
                with self.assertRaises(ValueError):
                    self.service.command(
                        "retry_job", {"job_id": job["id"], "fresh_session": True}
                    )
                self.store.update(
                    job["id"],
                    state="failed",
                    result=None,
                    review_attempted=0,
                    review_id=None,
                    review_event=None,
                )
        self.gh.find_review.return_value = {"id": 88}
        with self.assertRaisesRegex(ValueError, "remote review"):
            self.service.command(
                "retry_job", {"job_id": job["id"], "fresh_session": True}
            )
        self.gh.find_review.return_value = None
        self.gh.pr.return_value["head"]["sha"] = "changed"
        with self.assertRaises(RuntimeError):
            self.service.command(
                "retry_job", {"job_id": job["id"], "fresh_session": True}
            )
        self.assertEqual([dict(s) for s in self.store.slots()], before)
        self.assertEqual(self.store.job(job["id"])["state"], "failed")

    def test_fresh_review_retry_waits_for_idle_slot_and_recovery_budget_renews(self):
        job = self.job()
        self.store.update(job["id"], state="failed", attempts=3, comment_id=99)
        self.service.turns = {
            0: (Mock(completed=False), None),
            1: (Mock(completed=False), None),
        }
        with self.assertRaisesRegex(ValueError, "no idle"):
            self.service.command(
                "retry_job", {"job_id": job["id"], "fresh_session": True}
            )
        self.service.turns.clear()
        self.service.command("retry_job", {"job_id": job["id"], "fresh_session": True})
        slot = self.store.slots()[0]
        self.service.backend = Mock(dead=False)
        self.service.backend.session.return_value = (
            {"thread": {"id": "new-thread"}},
            False,
        )
        self.service.open_session(slot)
        self.assertEqual(self.store.slots()[0]["session_id"], "new-thread")
        self.assertIsNone(self.service.backend.session.call_args.args[0]["session_id"])
        self.service.turns.clear()  # Complete the mocked warmup before dispatch.
        self.gh.evidence.return_value = {}
        self.service.launch(self.store.slots()[0], self.store.job(job["id"]))
        self.assertEqual(self.store.job(job["id"])["attempts"], 4)
        self.assertEqual(self.service.turns[0][1], job["id"])

    def test_online_resize_reuses_sessions_and_persists_over_startup_defaults(self):
        first = self.service.command("resize_pool", {"role": "review", "sessions": 3})
        self.assertEqual(first["sessions"], 3)
        self.assertEqual(first["slots"][2]["model"], self.config.model)
        self.assertEqual(first["slots"][0]["session_id"], "thread-0")
        self.store.slot_update(2, session_id="added", ready=1, model="selected")
        self.service.command("resize_pool", {"role": "review", "sessions": 0})
        self.assertEqual(self.service.status["pools"]["review"]["sessions"], 0)
        self.assertTrue(
            all(s["state"] == "disabled" for s in self.service.status["sessions"])
        )
        self.service.close()
        self.service = Service(self.config, github=self.gh, workspace=self.workspace)
        self.store = self.service.store
        self.assertEqual(self.store.capacity("review"), 0)
        result = self.service.command("resize_pool", {"role": "review", "sessions": 3})
        self.assertEqual([s["id"] for s in result["slots"]], [0, 1, 2])
        self.assertEqual(result["slots"][2]["session_id"], "added")
        self.assertEqual(result["slots"][2]["model"], "selected")
        self.assertEqual(result["slots"][2]["ready"], 0)
        self.service.command("resize_pool", {"role": "review", "sessions": 3})
        self.assertEqual(len(self.store.slots(include_disabled=True)), 3)

    def test_busy_shrink_keeps_turn_steer_and_completes_idle_warmup(self):
        self.service.backend = Mock(dead=False)
        turn = Mock(
            session_id="thread-1",
            turn_id="warmup",
            model="fake",
            effort="low",
            schema=None,
        )
        turn.last_activity_at = time.time()
        turn.result.return_value = {"ready": True}
        turn.steer.return_value = {}
        self.service.turns[1] = (turn, None)
        result = self.service.command("resize_pool", {"role": "review", "sessions": 1})
        self.assertEqual(result["draining"], 1)
        turn.stop.assert_not_called()
        self.service.command(
            "message",
            {"slot": 1, "text": "report progress", "expected_turn_id": "warmup"},
        )
        turn.steer.assert_called_once()
        self.service.finish(1, turn, None)
        self.assertNotIn(1, self.service.turns)
        self.service.refresh_status()
        self.assertEqual(self.service.status["sessions"][1]["state"], "disabled")
        with self.assertRaisesRegex(ValueError, "slot disabled"):
            self.service.command(
                "message", {"slot": 1, "text": "new idle conversation"}
            )
        self.job()
        self.assertIsNone(self.store.claim(1))
        self.assertIsNotNone(self.store.claim(0))

    def test_resize_invalid_request_does_not_change_slots_or_capacity(self):
        before = [dict(s) for s in self.store.slots(include_disabled=True)]
        for args in (
            {"role": "review", "sessions": True},
            {"role": "review", "sessions": "2"},
            {"role": "review", "sessions": -1},
            {"role": "worker", "sessions": 9},
            {"role": "other", "sessions": 1},
        ):
            with self.assertRaises(ValueError):
                self.service.command("resize_pool", args)
        self.assertEqual(
            [dict(s) for s in self.store.slots(include_disabled=True)], before
        )
        self.assertIsNone(
            self.store.db.execute(
                "SELECT 1 FROM meta WHERE key LIKE 'pool_capacity:%'"
            ).fetchone()
        )

    def test_new_session_failure_isolated_and_backoff_does_not_touch_healthy(self):
        self.service.command("resize_pool", {"role": "review", "sessions": 3})
        self.service.backend = Mock(dead=False)
        self.service.backend.session.side_effect = RuntimeError(
            "provider temporarily unavailable"
        )
        new_slot = self.store.slots()[-1]
        self.service.open_session(new_slot)
        self.service.open_session(new_slot)
        self.service.backend.session.assert_called_once()
        self.service.backend.close.assert_not_called()
        self.assertEqual(self.store.slots()[0]["session_id"], "thread-0")
        self.assertEqual(self.store.slots()[0]["ready"], 1)
        self.assertEqual(self.store.slots()[-1]["ready"], 0)

    def test_drain_prevents_admission_survives_restart_and_keeps_jobs(self):
        job = self.job()
        self.store.update(job["id"], state="queued", slot_id=None)
        self.service.backend = Mock(dead=False)
        self.service.next_scan = float("inf")
        self.service.eligible.add(job["id"])
        self.service.command("drain", {"reason": "deploy without interrupting turns"})
        self.service.tick()
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.service.backend.start.assert_not_called()
        self.service.refresh_status()
        self.assertTrue(self.service.status["dispatch_control"]["drained"])
        self.assertEqual(
            self.service.status["jobs"][0]["wait_reason"], "service draining"
        )
        self.service.close()
        self.service = Service(self.config, github=self.gh, workspace=self.workspace)
        self.store = self.service.store
        self.assertTrue(self.service.dispatch_control["paused"])
        self.service.command("resume_dispatch", {"reason": "validated new runtime"})
        self.assertFalse(self.service.dispatch_control["paused"])

    def test_inactivity_and_publication_errors_are_visible_without_model_poll(self):
        job = self.job()
        turn = Mock(
            last_activity_at=time.time() - 400, turn_id="t", model="m", effort="xhigh"
        )
        self.service.turns[0] = (turn, job["id"])
        self.service.refresh_status()
        self.assertTrue(
            any(a["kind"] == "session_inactive" for a in self.service.status["alerts"])
        )
        self.service.turns.clear()
        self.store.update(
            job["id"],
            state="publishing",
            slot_id=None,
            error="provider timeout",
            retry_at=time.time() + 60,
        )
        self.service.refresh_status()
        alert = next(
            a for a in self.service.status["alerts"] if a["kind"] == "job_blocked"
        )
        self.assertEqual(alert["reason"], "provider timeout")

    def test_shutdown_rejects_new_and_resolves_queued_commands(self):
        pending = self.service.request("history", {"slot": 0})
        self.service.close()
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            pending.result(timeout=0.1)
        with self.assertRaisesRegex(RuntimeError, "stopping"):
            self.service.request("history", {"slot": 0})

    def test_snapshot_is_compact_and_detail_retains_full_evidence(self):
        job = self.job()
        evidence = "x" * 500000
        self.store.update(
            job["id"],
            metadata=json.dumps({**candidate(), "evidence": evidence}),
            data=json.dumps({"validation": evidence}),
        )
        self.service.refresh_status()
        self.assertLess(len(json.dumps(self.service.status)), 10000)
        self.assertEqual(
            self.service.command("job", {"job_id": job["id"]})["metadata"]["evidence"],
            evidence,
        )

    def test_status_keeps_active_job_outside_recent_history_limit(self):
        job = self.job()
        self.store.claim(0)
        for number in range(2, 205):
            newer = self.job(pr=number)
            self.store.update(newer["id"], state="done")
        self.service.refresh_status()
        self.assertIn(job["id"], {j["id"] for j in self.service.status["jobs"]})
        self.assertEqual(len(self.service.status["jobs"]), 201)

    def test_publication_failure_does_not_block_other_pr_or_reuse_free_slot(self):
        first = self.job()
        first = self.store.claim(0)
        # A saved result is eligible for publication even after its model budget.
        self.store.update(
            first["id"], data=json.dumps({"review_deadline_at": time.time() - 10})
        )
        self.service.save_result(
            self.store.job(first["id"]), self.store.slots()[0], assessment(first)
        )
        second = self.job(pr=2)
        self.store.update(second["id"], comment_id=99)
        self.service.eligible.update([first["id"], second["id"]])
        self.service.backend = Mock(dead=False)
        self.service.next_scan = float("inf")
        self.gh.evidence.return_value = {}

        def pr(job):
            if job["pr"] == 1:
                raise RuntimeError("GitHub GET timed out")
            return {
                "state": "open",
                "head": {"sha": job["head"]},
                "base": {"ref": "main", "sha": "b" * 40},
            }

        self.gh.pr.side_effect = pr
        self.service.tick()
        self.assertEqual(self.store.job(first["id"])["state"], "publishing")
        self.assertGreater(self.store.job(first["id"])["retry_at"], time.time())
        self.assertEqual(self.store.job(second["id"])["state"], "reviewing")
        self.assertEqual(self.store.job(second["id"])["slot_id"], 0)
        self.assertEqual(self.service.cooldown, 0)

    def test_recovery_rejects_stale_completed_turn_but_accepts_exact_turn(self):
        job = self.job()
        job = self.store.claim(0)
        directory = self.root / "artifacts"
        directory.mkdir()
        self.store.update(job["id"], turn_dir=str(directory))
        (directory / "evidence.json").write_text("{}")
        (directory / "turn.json").write_text(
            json.dumps(
                {
                    "thread": "thread-0",
                    "turn": "new-turn",
                    "model": "gpt-6-astra",
                    "effort": "xhigh",
                }
            )
        )
        (directory / "result.json").write_text(json.dumps(assessment(job)))

        def completion(turn):
            return {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread-0",
                    "turn": {"id": turn, "status": "completed"},
                },
            }

        (directory / "events.jsonl").write_text(
            json.dumps(completion("old-turn")) + "\n"
        )
        self.service.recover()
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.store.claim(0)
        (directory / "events.jsonl").write_text(
            json.dumps(completion("new-turn")) + "\n"
        )
        self.service.recover()
        self.assertEqual(self.store.job(job["id"])["state"], "publishing")
        self.assertEqual(self.store.job(job["id"])["attempts"], 0)

    def test_async_discovery_timeout_keeps_jobs_and_serves_session_commands(self):
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        self.service.eligible.add(job["id"])
        self.service.config_path = self.root / "config.toml"
        self.service.backend = Mock(dead=False)
        self.service.backend.call.side_effect = [
            {"thread": {"id": "thread-0"}},
            {"data": []},
        ]
        process = Mock(pid=999999, returncode=-9)
        process.poll.return_value = None
        with (
            patch("mo_bot.discovery.subprocess.Popen", return_value=process),
            patch("mo_bot.discovery.stop_owned"),
        ):
            self.service.scan()
            self.assertNotIn(job["id"], self.service.eligible)
            pending = self.service.request("history", {"slot": 0})
            self.service.next_scan = float("inf")
            self.service.tick()
            self.assertTrue(pending.done())
            self.service.discovery.started = time.monotonic() - 100
            self.service.tick()
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.assertIn("timed out", self.service.scan_error)
        self.assertEqual(self.service.cooldown, 0)
        self.assertIsNone(self.service.discovery.process)

    def test_async_discovery_invalid_output_and_success_recovery(self):
        self.service.config_path = self.root / "config.toml"
        process = Mock(pid=999999, returncode=0)
        process.poll.return_value = 0

        def launch(args, stdout, stderr, **kwargs):
            stdout.write("[1,2]")
            stdout.flush()
            return process

        with patch("mo_bot.discovery.subprocess.Popen", side_effect=launch):
            self.service.scan()
            self.service.poll_discovery()
        self.assertFalse(self.store.jobs())
        self.assertIn("JSON object", self.service.scan_error)
        self.service.scan(
            {"heads": {"1": "a" * 40}, "candidates": [candidate()], "indeterminate": []}
        )
        self.assertIsNone(self.service.scan_error)
        self.assertIsNotNone(self.service.last_scan_at)
        self.assertEqual(len(self.store.jobs()), 1)

    def test_retry_deadline_is_durable_and_claim_obeys_it(self):
        job = self.job()
        self.store.update(job["id"], retry_at=time.time() + 60)
        self.assertIsNone(self.store.claim(0))
        with patch("mo_bot.store.time.time", return_value=time.time() + 61):
            self.assertIsNotNone(self.store.claim(0))

    def test_complete_marker_required_before_background_snapshot_can_cancel(self):
        job = self.job()
        self.service.config_path = self.root / "config.toml"
        process = Mock(pid=999999, returncode=0)
        process.poll.return_value = 0

        def launch(args, stdout, stderr, **kwargs):
            stdout.write(json.dumps({"heads": {}, "candidates": []}))
            stdout.flush()
            return process

        with patch("mo_bot.discovery.subprocess.Popen", side_effect=launch):
            self.service.scan()
            self.service.poll_discovery()
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.assertIn("not complete", self.service.scan_error)

    def test_real_queue_predicate_closes_recovered_exact_head_request_changes(self):
        from datetime import datetime, timezone
        from mo_bot.github import discover, load_queue

        script = (
            Path.home()
            / ".codex/skills/mo-pr-review-queue/scripts/list_review_queue.py"
        )
        if not script.exists():
            self.skipTest("external queue predicate not installed")
        queue = load_queue(script)
        now = datetime.now(timezone.utc).isoformat()
        pr = {
            **candidate(),
            "isDraft": False,
            "author": {"login": "other"},
            "updatedAt": now,
            "mergeable": "MERGEABLE",
            "reviews": {"nodes": []},
            "statusCheckRollup": {
                "contexts": {
                    "nodes": [
                        {
                            "__typename": "CheckRun",
                            "name": "UT",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                            "completedAt": now,
                        }
                    ]
                }
            },
        }
        job = self.job()
        self.store.update(
            job["id"], metadata=json.dumps({**candidate(), "forced": False})
        )
        with (
            patch("mo_bot.github.load_queue", return_value=queue),
            patch.object(queue, "all_prs", return_value=[pr]),
        ):
            self.service.scan(discover(self.config))
            self.assertIn(job["id"], self.service.eligible)
            # Ordinary decisive reviews must not suppress this bot's review.
            for state in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED"):
                pr["reviews"]["nodes"] = [
                    {
                        "author": {"login": "me"},
                        "state": state,
                        "commit": {"oid": job["head"]},
                        "body": "Manual review",
                        "submittedAt": now,
                    }
                ]
                self.service.scan(discover(self.config))
                self.assertIn(job["id"], self.service.eligible)
            pr["reviews"]["nodes"][0].update(
                state="CHANGES_REQUESTED",
                body="Assessment\n" + marker("test-bot", job, "review"),
            )
            self.service.scan(discover(self.config))
        self.assertEqual(self.store.job(job["id"])["state"], "superseded")
        self.assertIsNone(self.store.claim(0, self.service.eligible))
        self.gh.submit_review.assert_not_called()

    def test_history_paginates_native_items_without_hydrating_all_turns(self):
        self.service.backend = Mock(dead=False)
        self.service.backend.call.side_effect = [
            {"thread": {"id": "thread-0"}},
            {
                "data": [
                    {
                        "turnId": "turn-1",
                        "item": {"type": "agentMessage", "text": "latest"},
                    }
                ],
                "nextCursor": "more",
            },
        ]
        result = self.service.command("history", {"slot": 0, "cursor": "before"})
        self.assertEqual(result["thread"]["turns"][0]["items"][0]["text"], "latest")
        self.assertEqual(result["nextCursor"], "more")
        first, second = self.service.backend.call.call_args_list
        self.assertFalse(first.args[1]["includeTurns"])
        self.assertEqual(second.args[0], "thread/items/list")
        self.assertEqual(second.args[1]["limit"], 20)
        self.assertEqual(second.args[1]["cursor"], "before")

    def test_service_id_cannot_silently_change(self):
        with self.assertRaises(ValueError):
            Store(self.root / "state.sqlite3", "another-bot", 2)


class TestMarker(unittest.TestCase):
    def test_untrusted_author_and_embedded_marker_are_not_claims(self):
        gh = object.__new__(GitHub)
        gh.config = Mock(service_id="stable")
        gh.author = "me"
        job = {"id": "job", "head": "a" * 40}
        body = marker("stable", job, "done")
        self.assertIsNone(
            gh.owned_marker({"user": {"login": "someone"}, "body": body}, job)
        )
        self.assertIsNone(
            gh.owned_marker(
                {"user": {"login": "me"}, "body": body + "\nuntrusted trailing text"},
                job,
            )
        )
        self.assertEqual(
            gh.owned_marker({"user": {"login": "me"}, "body": body}, job)["state"],
            "done",
        )

    def test_sse_buffer_reports_gap_and_is_bounded(self):
        events = Events()
        cursor = events.sequence
        for i in range(1200):
            events.emit({"method": "delta", "params": {"text": str(i)}})
        items, gap = events.since(cursor, 0)
        self.assertTrue(gap)
        self.assertEqual(len(items), 1024)


if __name__ == "__main__":
    unittest.main()
