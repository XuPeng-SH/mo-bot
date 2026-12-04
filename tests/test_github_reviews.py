import unittest
from unittest.mock import Mock, patch

from mo_bot.github import GitHub, discover, marker
from mo_bot.review_queue import owner_wip


class TestFormalReviews(unittest.TestCase):
    def setUp(self):
        self.gh = object.__new__(GitHub)
        self.gh.config = Mock(service_id="stable")
        self.gh.author = "me"
        self.gh.api = Mock()
        self.job = {"id": "job", "head": "a" * 40, "repo": "owner/repo", "pr": 1}

    def review(self, state="APPROVED", author="me", head=None):
        return {
            "id": 12,
            "user": {"login": author},
            "state": state,
            "commit_id": head or self.job["head"],
            "body": "Assessment\n" + marker("stable", self.job, "review"),
        }

    def test_comment_fence_is_written_immediately_before_post(self):
        calls = []
        self.gh.api.side_effect = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"id": 42}
        )

        def fence():
            self.assertEqual(calls, [])
            calls.append("fenced")

        self.gh.create_comment(self.job, before_post=fence)
        self.assertEqual(calls[0], "fenced")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1]["method"], "POST")
        self.assertEqual(calls[1][0][0], "repos/owner/repo/issues/1/comments")

    def test_comment_fence_failure_never_sends_post(self):
        def fence():
            raise RuntimeError("database unavailable")

        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            self.gh.create_comment(self.job, before_post=fence)
        self.gh.api.assert_not_called()

    def test_worker_claim_does_not_assert_a_review_is_running(self):
        job = {**self.job, "kind": "work"}
        self.gh.create_comment(job, before_post=lambda: None)
        body = self.gh.api.call_args.kwargs["body"]["body"]
        self.assertNotIn("Review in progress", body)
        self.assertEqual(
            self.gh.owned_marker({"user": {"login": "me"}, "body": body}, job)["state"],
            "accepted",
        )

    def test_submit_pins_commit_and_uses_formal_review_endpoint(self):
        for event, state in (
            ("APPROVE", "APPROVED"),
            ("REQUEST_CHANGES", "CHANGES_REQUESTED"),
            ("COMMENT", "COMMENTED"),
        ):
            with self.subTest(event=event):
                self.gh.api.side_effect = [
                    {"state": "open", "head": {"sha": self.job["head"]}},
                    self.review(state),
                ]
                fence = Mock(
                    side_effect=lambda: self.assertEqual(
                        self.gh.api.call_args.args[0], "repos/owner/repo/pulls/1"
                    )
                )
                result = self.gh.submit_review(
                    self.job, event, "evidence", before_post=fence
                )
                fence.assert_called_once()
                self.assertEqual(result["id"], 12)
                args, kwargs = self.gh.api.call_args
                self.assertEqual(args[0], "repos/owner/repo/pulls/1/reviews")
                self.assertEqual(kwargs["method"], "POST")
                self.assertEqual(kwargs["body"]["commit_id"], self.job["head"])
                self.assertEqual(kwargs["body"]["event"], event)
                self.assertEqual(
                    self.gh.owned_marker(result, self.job)["state"], "review"
                )

    def test_changed_head_fences_post_at_wire_entrypoint(self):
        self.gh.api.return_value = {"state": "open", "head": {"sha": "b" * 40}}
        fence = Mock()
        with self.assertRaises(RuntimeError):
            self.gh.submit_review(self.job, "APPROVE", "evidence", before_post=fence)
        fence.assert_not_called()
        self.gh.api.assert_called_once()

    def test_review_fence_failure_never_sends_post(self):
        self.gh.api.return_value = {"state": "open", "head": {"sha": self.job["head"]}}

        def fence():
            raise RuntimeError("database unavailable")

        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            self.gh.submit_review(self.job, "APPROVE", "evidence", before_post=fence)
        self.gh.api.assert_called_once_with("repos/owner/repo/pulls/1")

    def test_only_authenticated_markers_count_and_duplicates_fail(self):
        owned = self.review()
        self.gh.api.return_value = [self.review(author="someone"), owned]
        self.assertEqual(self.gh.find_review(self.job), owned)
        self.gh.api.return_value = [owned, owned]
        with self.assertRaises(RuntimeError):
            self.gh.find_review(self.job)

    def test_dismissed_wrong_head_and_wrong_event_need_reconciliation(self):
        for review in (
            self.review(state="DISMISSED"),
            self.review(head="b" * 40),
            self.review(state="COMMENTED"),
        ):
            with self.assertRaises(RuntimeError):
                self.gh.validate_review(review, self.job, "APPROVE")


class TestOwnPRDiscovery(unittest.TestCase):
    def own_snapshot(
        self, reviews, ci="not-green", mergeable="MERGEABLE", labels=(), fields=None
    ):
        queue = Mock()
        queue.all_prs.return_value = [
            {
                "number": 1,
                "author": {"login": "me"},
                "labels": {"nodes": [{"name": label} for label in labels]},
                "headRefOid": "a" * 40,
                "updatedAt": "now",
                "mergeable": mergeable,
                "reviews": {"nodes": reviews},
                **(fields or {}),
            }
        ]
        queue.classify.return_value = ("excluded", "self-authored", None)
        queue.ci_state.return_value = (ci.startswith("fresh"), ci)
        config = Mock(
            author_review_delays={},
            repository="owner/repo",
            reviewer="me",
            exclude=(),
            stale_ci_days=14,
        )
        with patch("mo_bot.github.load_queue", return_value=queue):
            return discover(config)

    def bot_review(
        self, state="COMMENTED", head="a" * 40, author="me", service="previous-bot"
    ):
        return {
            "author": {"login": author},
            "state": state,
            "commit": {"oid": head},
            "body": "Assessment\n"
            + marker(service, {"id": "old-job", "head": head}, "review"),
        }

    def test_manual_reviews_do_not_close_bot_admission(self):
        for state in ("COMMENTED", "APPROVED", "CHANGES_REQUESTED"):
            review = {
                "author": {"login": "me"},
                "state": state,
                "commit": {"oid": "a" * 40},
                "body": "Static only; no tests.",
            }
            self.assertEqual(len(self.own_snapshot([review])["candidates"]), 1)

    def test_only_proven_merges_after_authenticated_bot_review_skip_discovery(self):
        fields = {
            "_defaultBranch": {"name": "main", "oid": "c" * 40},
            "baseRefName": "main",
            "timelineItems": {"nodes": []},
        }
        old = {**self.bot_review(head="b" * 40), "submittedAt": "2026-11-24T10:00:00Z"}
        with patch("mo_bot.github.MergeOnlyReviews") as proof:
            proof.return_value.matches.return_value = True
            snapshot = self.own_snapshot([old], fields=fields)
            self.assertFalse(snapshot["candidates"])
            self.assertEqual(
                snapshot["admission"]["1"]["reason"], "merge-only-reviewed"
            )
            self.assertEqual(snapshot["admission"]["1"]["reviewed_head"], "b" * 40)
            proof.return_value.matches.assert_called_once()
            proof.return_value.matches.return_value = False
            self.assertEqual(
                len(self.own_snapshot([old], fields=fields)["candidates"]), 1
            )
            proof.reset_mock()
            manual = {**old, "body": "human review"}
            self.assertEqual(
                len(self.own_snapshot([manual], fields=fields)["candidates"]), 1
            )
            proof.assert_not_called()

    def test_release_target_evidence_can_skip_clean_merge_without_default_ref(self):
        fields = {
            "baseRefName": "4.2-dev",
            "baseRef": {"name": "4.2-dev", "target": {"oid": "c" * 40}},
            "timelineItems": {"nodes": []},
        }
        review = {
            **self.bot_review(head="b" * 40),
            "submittedAt": "2026-11-24T10:00:00Z",
        }
        with patch("mo_bot.github.MergeOnlyReviews") as proof:
            proof.return_value.matches.return_value = True
            snapshot = self.own_snapshot([review], fields=fields)
            self.assertFalse(snapshot["candidates"])
            self.assertEqual(
                snapshot["admission"]["1"]["reason"], "merge-only-reviewed"
            )
            proof.reset_mock()
            fields["timelineItems"] = {"nodes": [{"createdAt": "2026-11-24T11:00:00Z"}]}
            self.assertEqual(
                len(self.own_snapshot([review], fields=fields)["candidates"]), 1
            )
            proof.assert_not_called()

    def test_missing_target_change_history_cannot_skip_a_review(self):
        fields = {
            "baseRefName": "main",
            "baseRef": {"name": "main", "target": {"oid": "c" * 40}},
        }
        review = {
            **self.bot_review(head="b" * 40),
            "submittedAt": "2026-11-24T10:00:00Z",
        }
        with patch("mo_bot.github.MergeOnlyReviews") as proof:
            proof.return_value.matches.return_value = True
            for history in (None, {}, {"nodes": None}, {"nodes": [{}]}):
                with self.subTest(history=history):
                    fields["timelineItems"] = history
                    self.assertEqual(
                        len(self.own_snapshot([review], fields=fields)["candidates"]), 1
                    )
            proof.assert_not_called()

    def test_only_matching_authenticated_review_markers_close_admission(self):
        cases = [
            self.bot_review(author="someone"),
            self.bot_review(state="PENDING"),
            self.bot_review(state="DISMISSED"),
            self.bot_review(head="b" * 40),
        ]
        for body in (
            "<!-- mo-bot-review:v1 {bad} -->",
            "<!-- mo-bot-review:v1 [] -->",
            marker("stable", {"id": "old-job", "head": "b" * 40}, "review"),
            marker("stable", {"id": "old-job", "head": "a" * 40}, "done"),
        ):
            cases.append({**self.bot_review(), "body": body})
        for review in cases:
            with self.subTest(review=review):
                self.assertEqual(len(self.own_snapshot([review])["candidates"]), 1)

    def test_own_unreviewed_head_admitted_independently_of_ci(self):
        for ci in ("missing", "not-green", "stale (20d)", "fresh (0d)"):
            with self.subTest(ci=ci):
                snapshot = self.own_snapshot([], ci=ci)
                self.assertEqual(len(snapshot["candidates"]), 1)
                self.assertEqual(snapshot["admission"]["1"]["state"], "candidate")
                self.assertEqual(len(snapshot["own_prs"]), 1)
        for mergeable, unknown in (("CONFLICTING", []), ("UNKNOWN", [1])):
            snapshot = self.own_snapshot([], mergeable=mergeable)
            self.assertFalse(snapshot["candidates"])
            self.assertEqual(snapshot["indeterminate"], unknown)

    def test_owner_wip_excludes_both_pools_and_rest_schema_matches_graphql(self):
        snapshot = self.own_snapshot([], labels=["do-not-merge/wip"])
        self.assertFalse(snapshot["candidates"])
        self.assertFalse(snapshot["own_prs"])
        self.assertEqual(snapshot["admission"]["1"]["reason"], "owner-wip")
        self.assertTrue(
            owner_wip(
                {"user": {"login": "ME"}, "labels": [{"name": "do-not-merge/wip"}]},
                "me",
            )
        )
        self.assertFalse(
            owner_wip(
                {"user": {"login": "other"}, "labels": [{"name": "do-not-merge/wip"}]},
                "me",
            )
        )

    def test_formal_review_is_scoped_to_exact_head_and_ignores_drafts(self):
        for state in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED"):
            with self.subTest(state=state):
                current = self.bot_review(state=state)
                snapshot = self.own_snapshot([current])
                self.assertFalse(snapshot["candidates"])
                self.assertEqual(
                    snapshot["admission"]["1"]["reason"], "already-reviewed"
                )
                # Old-head formal reviews must not suppress a newly pushed head.
                current["commit"]["oid"] = "b" * 40
                self.assertEqual(len(self.own_snapshot([current])["candidates"]), 1)
        for state in ("PENDING", "DISMISSED"):
            self.assertEqual(
                len(
                    self.own_snapshot([{"state": state, "commit": {"oid": "a" * 40}}])[
                        "candidates"
                    ]
                ),
                1,
            )
        # Ordinary comments have no formal review state/commit.
        self.assertEqual(
            len(self.own_snapshot([{"body": "looks fine"}])["candidates"]), 1
        )

    def test_truncated_review_window_cannot_prove_absence(self):
        old = {"state": "COMMENTED", "commit": {"oid": "b" * 40}}
        snapshot = self.own_snapshot([old] * 100)
        self.assertFalse(snapshot["candidates"])
        self.assertEqual(snapshot["indeterminate"], [1])
        snapshot = self.own_snapshot([old] * 99 + [self.bot_review(state="APPROVED")])
        self.assertEqual(snapshot["admission"]["1"]["reason"], "already-reviewed")

    def test_draft_and_explicit_exclusion_are_not_overridden(self):
        for reason in ("draft", "explicitly-excluded", "already-reviewed"):
            queue = Mock()
            queue.all_prs.return_value = [{"number": 1, "headRefOid": "a" * 40}]
            queue.classify.return_value = ("excluded", reason, None)
            config = Mock(
                author_review_delays={},
                repository="owner/repo",
                reviewer="me",
                exclude=(),
                stale_ci_days=14,
            )
            with patch("mo_bot.github.load_queue", return_value=queue):
                self.assertFalse(discover(config)["candidates"])
            queue.ci_state.assert_not_called()


if __name__ == "__main__":
    unittest.main()
