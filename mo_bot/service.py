from concurrent.futures import Future
import datetime as dt
import queue
import threading
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
import time

from .codex import (
    SCHEMA,
    SourceChanged,
    Workspace,
    broken_session,
    poisoned_session,
    model_policy_rejection,
    stop_owned,
    completed_result,
)
from .rpc import Backend, Events
from .nodes import Nodes
from .remote import CleanupPending, recover_host_tools
from .harness import Harness
from .github import GitHub
from .review_context import (
    inventory,
    digest,
    new_since,
    validate_ledger,
    linked_issue_digest,
    prior_bot_review,
)
from .store import Store
from .worker import Worker
from .discovery import Discovery
from .config import (
    CLASSIFIER_EFFORT,
    CLASSIFIER_MODEL,
    Config,
    PYTHON_SDK_REVIEW_EFFORT,
    PYTHON_SDK_REVIEW_MODEL,
    accepted_delivery_gate,
)
from .artifacts import Artifacts
from .evidence import local_validation
from .review_queue import (
    OwnerWip,
    author_review_delay_minutes,
    automatic_review_not_before,
    owner_wip,
)
from .review_batch import REVIEW_BUDGET_EXHAUSTED, ReviewBatch, turn_jobs


LOG = logging.getLogger("mo-bot")
REVIEW_SKILL = Path(__file__).parent / "skills/mo-bot-review/SKILL.md"


def review_instructions(*, batch=False):
    # Read per launch: policy edits apply to the next assigned review without a
    # service restart. Each native turn persists its actual prompt for recovery.
    text = REVIEW_SKILL.read_text()
    if not text.startswith("---\n"):
        raise ValueError("review skill frontmatter missing")
    instructions = text.split("---", 2)[2].strip()
    if batch:
        instructions += (
            "\n\n" + (REVIEW_SKILL.parent / "references/batch.md").read_text()
        )
    return instructions


WARMUP_SCHEMA = {
    "type": "object",
    "properties": {"ready": {"type": "boolean"}},
    "required": ["ready"],
    "additionalProperties": False,
}


def report_text(envelope):
    result = envelope["assessment"]
    lines = [
        f"Assessment: **{result['decision']}**",
        result["summary"],
        f"Model: `{envelope.get('model')}` / `{envelope.get('effort')}`",
        f"Session: `{envelope['session_id']}` · slot {envelope['slot']} · generation {envelope['generation']}",
    ]
    for finding in result["findings"]:
        lines.append(
            f"- **{finding['priority']}** `{finding['file']}:{finding['line']}`: "
            f"{finding['trigger']}\n  Impact: {finding['impact']}\n  Evidence: {finding['evidence']}"
        )
    if result["validation"]:
        lines += ["Validation:"] + [f"- {item}" for item in result["validation"]]
    if result["limitations"]:
        lines += ["Limitations:"] + [f"- {item}" for item in result["limitations"]]
    text = "\n\n".join(lines)
    if len(text) > 60000:
        raise ValueError(
            "review exceeds GitHub comment budget; refusing silent truncation"
        )
    return text


def validate_result(value, schema):
    kind = schema["type"]
    expected = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "boolean": bool,
    }[kind]
    if type(value) is not expected:
        raise ValueError(f"result must be {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("invalid result enum")
    if kind == "object":
        if set(value) != set(schema["required"]):
            raise ValueError("missing or unexpected result fields")
        for key, child in value.items():
            validate_result(child, schema["properties"][key])
    elif kind == "array":
        for item in value:
            validate_result(item, schema["items"])


class Service:
    def __init__(
        self,
        config,
        config_path=None,
        *,
        github=None,
        workspace=None,
        backend_factory=Backend,
    ):
        self.config = config
        self.config_path = config_path
        self.model_recoveries = {}
        config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = (config.state_dir / "service.lock").open("a+")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._initialize(config, config_path, github, workspace, backend_factory)
        except Exception:
            if hasattr(self, "store"):
                self.store.close()
            self.lock.close()
            raise

    def _initialize(self, config, config_path, github, workspace, backend_factory):
        self.store = Store(
            config.state_dir / "state.sqlite3",
            config.service_id,
            config.sessions,
            config.worker_sessions,
            config.classifier_sessions,
        )
        for slot in self.store.slots():
            override = next(
                (
                    s
                    for s in config.session_overrides
                    if s.get("role", "review") == slot["role"]
                    and s["slot"] == slot["pool_index"]
                ),
                {},
            )
            node = override.get("node", "local")
            definition = next((n for n in config.nodes if n["name"] == node), None)
            if node != "local" and definition is None:
                raise ValueError(f"node unavailable in configuration: {node}")
            self.store.bind_node(
                slot,
                node,
                json.dumps(
                    {key: definition[key] for key in ("name", "ssh", "codex")},
                    sort_keys=True,
                )
                if definition
                else "local",
            )
            python_sdk_slot = (
                slot["role"] == "review"
                and config.python_sdk_review_slot == slot["pool_index"]
            )
            if not slot["model"] or slot["role"] == "classifier" or python_sdk_slot:
                self.store.slot_update(
                    slot["id"],
                    model=(
                        CLASSIFIER_MODEL
                        if slot["role"] == "classifier"
                        else PYTHON_SDK_REVIEW_MODEL
                        if python_sdk_slot
                        else override.get(
                            "model",
                            config.worker_model
                            if slot["role"] == "worker"
                            else config.model,
                        )
                    ),
                    effort=(
                        CLASSIFIER_EFFORT
                        if slot["role"] == "classifier"
                        else PYTHON_SDK_REVIEW_EFFORT
                        if python_sdk_slot
                        else override.get(
                            "reasoning_effort",
                            config.worker_effort
                            if slot["role"] == "worker"
                            else config.reasoning_effort,
                        )
                    ),
                )
        self.github = github or GitHub(config)
        self.workspace = workspace or Workspace(config)
        self.backend_factory = (
            Nodes if config.nodes and backend_factory is Backend else backend_factory
        )
        self.backend = None
        self.events = Events()
        self.commands = queue.Queue(maxsize=64)
        self.status_lock = threading.Lock()
        self.status = {}
        self.models = []
        self.turns = {}  # Only live RPC turn handles; persistent workflow is in SQLite.
        self.batches = ReviewBatch(self)
        self.artifacts = Artifacts(config.state_dir)
        self.eligible = set()
        self.last_error = None
        self.disk_free_bytes = shutil.disk_usage(config.state_dir).free
        self.disk_space_blocked = (
            self.disk_free_bytes < config.minimum_free_gib * 1024**3
        )
        if self.disk_space_blocked:
            LOG.warning("dispatch paused: insufficient disk space")
        self.next_scan = 0.0
        self.cooldown = 0.0
        self.stopping = False
        self.worker = Worker(self)
        self.harness = Harness(self)
        self.discovery = Discovery(config, "review-discovery")
        self.admission = {}
        self.scan_error = None
        self.last_scan_at = None
        self.node_session_retry = {}
        control = self.store.db.execute(
            "SELECT value FROM meta WHERE key='dispatch_control'"
        ).fetchone()
        self.dispatch_control = (
            json.loads(control[0])
            if control
            else {"paused": False, "reason": None, "at": None}
        )

    def recover(self):
        recover_host_tools(self.config)
        self.discovery.recover()
        self.worker.discovery_child.recover()
        self.worker.issue_discovery_child.recover()
        owner = self.config.state_dir / "backend-owner.json"
        if owner.exists():
            stop_owned(json.loads(owner.read_text()))
        for job in self.store.jobs(("reviewing", "canceling")):
            if job["kind"] == "work" and job["state"] != "canceling":
                self.worker.recover(job)
                continue
            if job["state"] == "canceling":
                if json.loads(job["data"]).get("paused"):
                    data = json.loads(job["data"])
                    if job["kind"] == "work" and job["slot_id"] is not None:
                        data["workspace_archive"] = self.workspace.archive_worker(
                            job["slot_id"], job
                        )
                    self.store.update(
                        job["id"],
                        state="queued",
                        slot_id=None,
                        data=json.dumps(data),
                        error="paused by operator",
                    )
                    continue
                self.store.update(
                    job["id"],
                    state="superseded",
                    error="old revision canceled during restart",
                )
            else:
                # Recover a fully materialized result before considering another turn.
                directory = (
                    Path(job["turn_dir"])
                    if job["turn_dir"]
                    else self.job_dir(job) / f"attempt-{job['attempts']}"
                )
                slot = self.store.db.execute(
                    "SELECT * FROM slots WHERE id=?", (job["slot_id"],)
                ).fetchone()
                try:
                    if slot is None:
                        raise ValueError("recovery slot missing")
                    if json.loads(job["data"]).get("review_batch"):
                        self.batches.recover(job, slot)
                        continue
                    result, provenance = completed_result(directory, slot["session_id"])
                    if not self.workspace.clean(slot["id"]):
                        raise ValueError("source changed during recovery")
                    self.save_result(
                        job, slot, result, provenance["model"], provenance["effort"]
                    )
                except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                    self.store.update(
                        job["id"],
                        state="queued",
                        error="recovering interrupted task",
                        slot_id=None,
                    )

    def job_dir(self, job):
        directory = self.config.state_dir / "jobs" / job["id"]
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def scan(self, snapshot=None):
        if snapshot is None:
            if self.discovery.process is None:
                self.eligible.difference_update(
                    j["id"]
                    for j in self.store.jobs(("queued", "reviewing", "publishing"))
                    if j["kind"] == "review"
                    and not json.loads(j["metadata"]).get("forced")
                )
                self.discovery.start(
                    [sys.executable, "-m", "mo_bot.github", str(self.config_path)]
                )
            return
        if not isinstance(snapshot.get("heads"), dict) or not isinstance(
            snapshot.get("candidates"), list
        ):
            raise ValueError("incomplete discovery snapshot")
        admission = snapshot.get("admission", {})
        if not isinstance(admission, dict):
            raise ValueError("invalid discovery admission map")
        heads = snapshot["heads"]
        if any(not isinstance(head, str) for head in heads.values()):
            raise ValueError("invalid discovery head")
        for candidate in snapshot["candidates"]:
            if (
                not isinstance(candidate, dict)
                or candidate.get("repo") != self.config.repository
                or type(candidate.get("number")) is not int
                or heads.get(str(candidate["number"])) != candidate.get("headRefOid")
            ):
                raise ValueError("candidate does not match discovery snapshot")
        for number, status in admission.items():
            if (
                not isinstance(status, dict)
                or status.get("head") != heads.get(number)
                or not isinstance(status.get("reason"), str)
            ):
                raise ValueError("invalid discovery admission entry")
        self.eligible.difference_update(
            j["id"] for j in self.store.jobs() if j["kind"] == "review"
        )
        self.admission = admission
        (self.config.state_dir / "snapshot.json").write_text(
            json.dumps(snapshot, indent=2)
        )
        heads = snapshot["heads"]
        for job in self.store.jobs(("queued", "reviewing", "publishing")):
            status = admission.get(str(job["pr"]), {})
            metadata = json.loads(job["metadata"]) if job["kind"] == "review" else {}
            forced_review = metadata.get("forced")
            if (
                job["kind"] == "review"
                and job["error"] == "draft"
                and (forced_review or status.get("reason") != "draft")
            ):
                self.store.update(job["id"], error=None, retry_at=0)
            draft_review = (
                job["kind"] == "review"
                and not forced_review
                and status.get("reason") == "draft"
            )
            if draft_review or (
                status.get("reason") == "owner-wip" and not forced_review
            ):
                wait_reason = "draft" if draft_review else "owner-wip"
                self.eligible.discard(job["id"])
                if draft_review and job["state"] != "reviewing":
                    self.store.update(job["id"], error="draft")
                for turn, key in self.turns.values():
                    if job["id"] in turn_jobs(turn, key):
                        turn.error = wait_reason
                        turn.stop()
                continue
            if job["kind"] == "work":
                continue  # Worker validates immutable identities per phase/effect.
            reason = None
            if heads.get(str(job["pr"])) != job["head"]:
                if forced_review:
                    try:
                        live = self.github.pr(job)
                        unchanged = (
                            live["state"] == "open"
                            and live["head"]["sha"] == job["head"]
                        )
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                        # A stale snapshot or a failed lookup is not proof of closure.
                        self.eligible.add(job["id"])
                        continue
                    if unchanged:
                        self.eligible.add(job["id"])
                        continue
                reason = "PR closed or head changed"
            elif (
                not forced_review
                and status.get("head") == job["head"]
                and status.get("reason")
                in ("already-reviewed", "merge-only-reviewed", "explicitly-excluded")
                and not (
                    status["reason"] == "already-reviewed"
                    and metadata.get("target_recheck")
                )
                and not job["review_attempted"]
            ):
                reason = status["reason"]
            if reason:
                self.store.update(
                    job["id"],
                    state="canceling" if job["state"] == "reviewing" else "superseded",
                    error=reason,
                    slot_id=job["slot_id"] if job["state"] == "reviewing" else None,
                )
        pending_contexts = {}
        active_reviews = {}
        target_rechecks = {}
        for pending in self.store.jobs(("queued", "reviewing", "publishing")):
            if pending["kind"] == "review":
                identity = (pending["repo"], pending["pr"], pending["head"])
                active_reviews.setdefault(identity, []).append(pending["id"])
                metadata = json.loads(pending["metadata"])
                if metadata.get("context_review"):
                    pending_contexts.setdefault(identity, []).append(pending["id"])
                if metadata.get("target_recheck"):
                    target_rechecks.setdefault(identity, []).append(pending["id"])
                    status = admission.get(str(pending["pr"]), {})
                    if (
                        status.get("head") == pending["head"]
                        and status.get("reason") == "already-reviewed"
                    ):
                        self.eligible.add(pending["id"])
        latest_reviews = {}
        for previous in self.store.jobs():
            if previous["kind"] == "review":
                identity = (previous["repo"], previous["pr"], previous["head"])
                latest_reviews.setdefault(identity, previous)
        for candidate in snapshot["candidates"]:
            identity = (candidate["repo"], candidate["number"], candidate["headRefOid"])
            if identity in target_rechecks:
                # A same-head discussion follow-up must not replace the full
                # review needed for the new target.
                self.eligible.update(target_rechecks[identity])
                continue
            pending_context = pending_contexts.get(identity, [])
            if pending_context and not candidate.get("trigger_key"):
                # A generic discovery candidate must not supersede a queued
                # contextual round merely because its durable key differs.
                self.eligible.update(pending_context)
                continue
            if not candidate.get("trigger_key") and identity in active_reviews:
                self.eligible.update(active_reviews[identity])
                continue
            key = self.store.key(
                candidate["repo"],
                candidate["number"],
                candidate["headRefOid"],
                candidate.get("trigger_key", ""),
            )
            previous = latest_reviews.get(identity)
            existing = self.store.job(key)
            if (
                existing
                and existing["state"] == "superseded"
                and identity not in active_reviews
                and previous
                and previous["state"] == "superseded"
                and not previous["review_attempted"]
                and previous["error"]
                in (
                    "linked issue or PR description changed before publication",
                    "discussion changed before publication",
                )
            ):
                # An invalidated unpublished round can occupy this candidate's
                # stable key forever, including after a crash between retiring
                # it and enqueueing its successor. Keep its history and start
                # one new round tied to the latest invalidated predecessor.
                candidate = {
                    **candidate,
                    "trigger_key": f"recovery:{previous['id']}",
                }
                key = self.store.key(
                    candidate["repo"],
                    candidate["number"],
                    candidate["headRefOid"],
                    candidate["trigger_key"],
                )
            if not self.store.job(key):
                if self.store.enqueue(candidate):
                    LOG.info(
                        "discovered PR=%s head=%s job=%s",
                        candidate["number"],
                        candidate["headRefOid"],
                        key,
                    )
            queued = self.store.job(key)
            if queued:
                if queued["state"] == "queued" and queued["error"] in (
                    "author-review-cooldown",
                    "draft",
                ):
                    self.store.update(key, error=None, retry_at=0)
                self.eligible.add(key)
            # Discovery normally identifies a PR/head, whereas an in-flight
            # contextual round has its own input digest in its durable key.
            # Admit that round too; publication still revalidates all inputs.
            self.eligible.update(pending_context)
        self.eligible.update(
            j["id"]
            for j in self.store.jobs(("queued", "reviewing", "publishing"))
            if json.loads(j["metadata"]).get("forced")
            and heads.get(str(j["pr"])) == j["head"]
            and (
                j["kind"] == "review"
                or admission.get(str(j["pr"]), {}).get("reason") != "owner-wip"
            )
        )
        self.last_scan_at = time.time()
        self.scan_error = None
        if self.last_error and "discovery" in self.last_error:
            self.last_error = None
        assigned_issues = snapshot.get("assigned_issues", [])
        issue_error = snapshot.get("assigned_issue_error")
        if (
            not isinstance(assigned_issues, list)
            or any(type(number) is not int or number <= 0 for number in assigned_issues)
            or len(set(assigned_issues)) != len(assigned_issues)
            or (issue_error is not None and not isinstance(issue_error, str))
        ):
            raise ValueError("invalid assigned issue discovery evidence")
        self.worker.scan(snapshot.get("own_prs", []), assigned_issues, issue_error)
        LOG.info(
            "scan candidates=%d indeterminate=%s",
            len(snapshot["candidates"]),
            snapshot.get("indeterminate", []),
        )

    def poll_discovery(self):
        if self.discovery.process is None:
            return
        try:
            snapshot = self.discovery.poll()
            if snapshot is not None:
                if snapshot.get("complete") is not True:
                    raise ValueError("discovery snapshot is not complete")
                self.scan(snapshot)
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            self.scan_error = str(error)
            self.next_scan = time.monotonic() + min(60, self.config.poll_seconds)
            LOG.warning("review discovery blocked: %s", error)

    @staticmethod
    def review_budget_expired(job):
        if job["kind"] != "review":
            return False
        deadline = json.loads(job["data"]).get("review_deadline_at")
        return deadline is not None and time.time() >= deadline

    def prepare_review(self, slot, job, source_slot=None):
        if self.review_budget_expired(job):
            self.store.update(
                job["id"], state="failed", slot_id=None, error=REVIEW_BUDGET_EXHAUSTED
            )
            return
        slot_id = slot["id"]
        source_slot = slot_id if source_slot is None else source_slot
        pr = self.github.pr(job)
        metadata = json.loads(job["metadata"])
        if pr.get("draft") and not metadata.get("forced"):
            self.eligible.discard(job["id"])
            self.store.update(job["id"], state="queued", slot_id=None, error="draft")
            return
        if owner_wip(pr, self.config.reviewer) and not metadata.get("forced"):
            self.eligible.discard(job["id"])
            self.store.update(
                job["id"], state="queued", slot_id=None, error="owner-wip"
            )
            return
        if self.store.uncertain_pr(
            job["repo"],
            pr["head"]["sha"],
            (pr["head"].get("repo") or {}).get("id"),
            pr["head"].get("ref"),
        ):
            self.store.update(
                job["id"],
                state="queued",
                slot_id=None,
                error="possibly created worker PR awaits issue outbox reconciliation",
            )
            return
        if pr["state"] != "open" or pr["head"]["sha"] != job["head"]:
            self.store.update(
                job["id"], state="superseded", error="PR changed before dispatch"
            )
            return
        if not metadata.get("forced"):
            policy_config = (
                Config.load(self.config_path) if self.config_path else self.config
            )
            delays = policy_config.author_review_delays
            if author_review_delay_minutes(pr, delays):
                committed_at = metadata.get("head_commit_date")
                if committed_at:
                    commit = {"oid": job["head"], "committed_at": committed_at}
                else:
                    remote_commit = self.github.api(
                        f"repos/{job['repo']}/commits/{job['head']}"
                    )
                    commit_details = remote_commit.get("commit") or {}
                    committer = commit_details.get("committer") or {}
                    commit = {
                        "oid": remote_commit.get("sha"),
                        "committed_at": committer.get("date"),
                    }
                not_before = automatic_review_not_before(pr, delays, commit)
                if not_before and time.time() < not_before.timestamp():
                    self.eligible.discard(job["id"])
                    self.store.update(
                        job["id"],
                        state="queued",
                        slot_id=None,
                        error="author-review-cooldown",
                    )
                    self.admission[str(job["pr"])] = {
                        "head": job["head"],
                        "state": "excluded",
                        "reason": "author-review-cooldown",
                        "eligible_at": not_before.astimezone(
                            dt.timezone.utc
                        ).isoformat(),
                    }
                    LOG.info(
                        "delayed PR review PR=%s head=%s until=%s",
                        job["pr"],
                        job["head"],
                        not_before.astimezone(dt.timezone.utc).isoformat(),
                    )
                    return
        route_previous = None
        if self.config.python_sdk_review_slot is not None:
            data = json.loads(job["data"])
            route_previous = data.get("review_route")
            target = self.python_sdk_target(pr, job, data)
            if target is not None:
                if slot_id != target["id"] or (slot["model"], slot["effort"]) != (
                    PYTHON_SDK_REVIEW_MODEL,
                    PYTHON_SDK_REVIEW_EFFORT,
                ):
                    self.store.update(
                        job["id"],
                        state="queued",
                        slot_id=target["id"],
                        error=(
                            f"routed to {PYTHON_SDK_REVIEW_MODEL}/"
                            f"{PYTHON_SDK_REVIEW_EFFORT} for Python SDK review"
                        ),
                        retry_at=0,
                    )
                    LOG.info(
                        "routed Python SDK review PR=%s head=%s to slot=%s",
                        job["pr"],
                        job["head"],
                        target["id"],
                    )
                    return
            elif route_previous and route_previous.get("python_sdk"):
                self.store.update(
                    job["id"],
                    state="queued",
                    slot_id=None,
                    error=None,
                    retry_at=0,
                )
                return
        if (
            job["attempts"] - json.loads(job["data"]).get("review_recovery_base", 0)
            > self.config.max_recoveries
        ):
            self.store.update(
                job["id"], state="failed", error="recovery budget exhausted"
            )
            return
        if not job["comment_id"]:
            comment = self.github.find_comment(job)
            if not comment:
                if job["claim_attempted"]:
                    self.store.update(
                        job["id"],
                        state="failed",
                        slot_id=None,
                        error="ambiguous comment creation; remote marker absent; manual reconciliation required",
                    )
                    return
                comment = self.github.create_comment(
                    job,
                    before_post=lambda: self.store.update(job["id"], claim_attempted=1),
                )
                job = self.store.job(job["id"])
            marker = self.github.owned_marker(comment, job)
            if not marker:
                raise RuntimeError("created claim has no valid ownership marker")
            if not job["claim_attempted"] and marker["state"] != "done":
                self.store.update(
                    job["id"],
                    state="failed",
                    slot_id=None,
                    comment_id=comment["id"],
                    comment_state=marker["state"],
                    error="remote claim restored; no duplicate review",
                )
                return
            if marker["state"] == "done":
                self.store.update(
                    job["id"],
                    state="done",
                    comment_id=comment["id"],
                    comment_state="done",
                    slot_id=None,
                )
                return
            self.store.update(
                job["id"], comment_id=comment["id"], comment_state=marker["state"]
            )
        job = self.store.job(job["id"])
        attempt = job["attempts"] + 1
        self.store.update(job["id"], attempts=attempt)
        directory = self.job_dir(job) / f"attempt-{attempt}"
        directory.mkdir(parents=True, exist_ok=True)
        evidence = self.github.evidence(job, pr)
        metadata = json.loads(job["metadata"])
        prior = None
        if metadata.get("context_review") and not metadata.get("forced"):
            prior = prior_bot_review(evidence, self.github.author, job["head"])
        metadata["context_prior_review_id"] = prior["id"] if prior else None
        if isinstance(evidence.get("discussion_digest"), str):
            metadata["discussion_digest"] = evidence["discussion_digest"]
        if isinstance(evidence.get("linked_issue_digest"), str):
            metadata["linked_issue_digest"] = evidence["linked_issue_digest"]
            metadata["linked_issue_complete"] = evidence["linked_issues"]["complete"]
        evidence["local_validation"] = local_validation(
            self.store, self.config.state_dir, job
        )
        workspace, merge_base, base = self.workspace.prepare(
            source_slot, job, pr, directory
        )
        repository_skill = self.workspace.review_policy(base, directory)
        base_branch = pr["base"]["ref"]
        evidence["review_base"] = {
            "branch": base_branch,
            "sha": base,
            "merge_base": merge_base,
            "policy_entry": str(repository_skill) if repository_skill else None,
        }
        (directory / "evidence.json").write_text(json.dumps(evidence, indent=2))
        metadata["review_base_branch"] = base_branch
        self.store.update(job["id"], metadata=json.dumps(metadata))
        context_instruction = (
            f"This is an automatic same-head discussion follow-up. Previous authenticated review ID {prior['id']} is in evidence.json. Assess new context and the prior assessment under the current repository review policy before returning decision=unchanged. If the earlier assessment remains valid, give the reason and validation. Otherwise, conduct the necessary review and return approve or request_changes.\n"
            if prior
            else "This assignment requires a complete review; do not return unchanged.\n"
        )
        change_instruction = (
            "Inspect the prior review and changed discussion first; trace relevant code only as needed."
            if prior
            else "Read the complete delta and relevant owners/consumers."
        )
        prompt = (
            context_instruction
            + f"""\nYou are mo-bot reusable review slot {slot_id}, generation {slot["generation"]}.
CURRENT TASK (or independently scoped member of the current batch): job={job["id"]}, repository={job["repo"]},
PR={job["pr"]}, HEAD={job["head"]}, target branch={base_branch}, target base={base},
merge-base={merge_base}. Only these frozen sources
and {directory}/evidence.json establish facts for this PR. Earlier PR facts are not evidence.
Repository review entry from the pinned target base: {repository_skill or "none at this base"}.
Read policy references relative to the entry. Resolve code, fixtures and test commands
against the assigned PR source checkout. Review edits to policy files as part of the PR diff.
Change: {directory}/change.patch. {change_instruction}
Evidence: {directory}/evidence.json, including discussion_index, linked_issues and local_validation.
Diagnostic directory: {directory}; keep review-plan.md, discussion-assessment.json, probes
and validation evidence here. Use its disk-backed tmp directory and assigned task caches.
Source must remain unchanged. Return the required JSON with job_id={job["id"]}
and head_sha={job["head"]}; the coordinator owns publication.
This is attempt {attempt} of the SAME logical job; consult earlier attempt artifacts in
{directory.parent} to recover completed evidence instead of repeating it blindly.
"""
        )
        return {
            "job": self.store.job(job["id"]),
            "directory": directory,
            "workspace": workspace,
            "prompt": prompt,
        }

    def python_sdk_target(self, pr, job, data):
        """Resolve the required slot before reserving or resetting a session."""
        if self.config.python_sdk_review_slot is None or not self.python_sdk_review(
            pr, job, data
        ):
            return None
        target = next(
            (
                slot
                for slot in self.store.slots(include_disabled=True)
                if slot["role"] == "review"
                and slot["pool_index"] == self.config.python_sdk_review_slot
            ),
            None,
        )
        if target is None:
            raise RuntimeError("configured Python SDK review slot is unavailable")
        return target

    def python_sdk_review(self, pr, job, data):
        """Classify a frozen PR head/base before creating its review claim."""
        base_sha = (pr.get("base") or {}).get("sha")
        if not isinstance(base_sha, str) or not base_sha:
            raise ValueError("PR base SHA unavailable for model routing")
        cached = data.get("review_route")
        if (
            isinstance(cached, dict)
            and cached.get("head") == job["head"]
            and cached.get("base") == base_sha
            and cached.get("prefixes") == list(self.config.python_sdk_path_prefixes)
            and type(cached.get("python_sdk")) is bool
        ):
            return cached["python_sdk"]

        files = self.github.pull_files(job)
        changed_files = pr.get("changed_files")
        if type(changed_files) is not int or not isinstance(files, list):
            raise ValueError(
                "incomplete PR file list; refusing to select a review model"
            )
        truncated = 0 < len(files) < changed_files
        if len(files) != changed_files and not truncated:
            raise ValueError(
                "incomplete PR file list; refusing to select a review model"
            )
        paths = []
        for entry in files:
            if not isinstance(entry, dict) or not isinstance(
                entry.get("filename"), str
            ):
                raise ValueError(
                    "malformed PR file list; refusing to select a review model"
                )
            paths.append(entry["filename"])
            previous = entry.get("previous_filename")
            if previous is not None:
                if not isinstance(previous, str):
                    raise ValueError("malformed renamed PR path")
                paths.append(previous)

        current = self.github.pr(job)
        current_base = (current.get("base") or {}).get("sha")
        if (
            current.get("state") != "open"
            or (current.get("head") or {}).get("sha") != job["head"]
        ):
            raise SourceChanged("PR head changed during model routing")
        if current_base != base_sha:
            raise RuntimeError(
                "PR base advanced during model routing; retry classification"
            )

        prefixes = tuple(
            prefix.casefold() for prefix in self.config.python_sdk_path_prefixes
        )
        python_sdk = truncated or any(
            path.casefold().startswith(prefix) for path in paths for prefix in prefixes
        )
        data["review_route"] = {
            "head": job["head"],
            "base": base_sha,
            "python_sdk": python_sdk,
            "prefixes": list(self.config.python_sdk_path_prefixes),
        }
        self.store.update(job["id"], data=json.dumps(data))
        return python_sdk

    def start_review(self, slot, prepared):
        job = prepared["job"]
        directory = prepared["directory"]
        data = json.loads(job["data"])
        data.pop("review_batch", None)
        data.setdefault(
            "review_deadline_at", time.time() + self.config.job_timeout_seconds
        )
        if time.time() >= data["review_deadline_at"]:
            self.store.update(
                job["id"], state="failed", slot_id=None, error=REVIEW_BUDGET_EXHAUSTED
            )
            return
        prompt = review_instructions() + "\n" + prepared["prompt"]
        (directory / "review-prompt.txt").write_text(prompt)
        self.store.update(job["id"], turn_dir=str(directory), data=json.dumps(data))
        turn = self.backend.start(
            slot, directory, prepared["workspace"], prompt, SCHEMA
        )
        self.turns[slot["id"]] = (turn, job["id"])
        self.refresh_status()
        LOG.info(
            "started slot=%s session=%s job=%s",
            slot["id"],
            slot["session_id"],
            job["id"],
        )

    @staticmethod
    def continuation_prompt(previous, directory):
        """Rebind a native turn to the same frozen review inputs in its own directory."""
        directory.mkdir(parents=True)
        for name in (
            "change.patch",
            "change-stat.txt",
            "review-plan.md",
            "discussion-assessment.json",
        ):
            source = previous / name
            if source.is_file() and not source.is_symlink():
                shutil.copyfile(source, directory / name)
        policy = previous / "review-policy"
        if policy.is_dir() and not policy.is_symlink():
            shutil.copytree(policy, directory / policy.name, symlinks=True)
        evidence = json.loads((previous / "evidence.json").read_text())
        base = evidence.get("review_base", {})
        if base.get("policy_entry"):
            base["policy_entry"] = str(
                directory / Path(base["policy_entry"]).relative_to(previous)
            )
        (directory / "evidence.json").write_text(json.dumps(evidence, indent=2))
        prompt = (previous / "review-prompt.txt").read_text()
        prompt = prompt.replace(str(previous), str(directory))
        (directory / "review-prompt.txt").write_text(prompt)
        return prompt + (
            "\nContinue the same review. Prior validation receipts are in "
            f"{previous}. Use {directory} for current evidence and output files."
        )

    def model_fallback_for(self, slot, job, turn, message):
        data = json.loads(job["data"])
        if (
            self.dispatch_control["paused"]
            or not turn.completed
            or turn.error != message
            or model_policy_rejection(message)
            or self.review_budget_expired(job)
            or job["kind"] != "review"
            or slot["role"] != "review"
            or turn.__dict__.get("review_jobs")
            or slot["pool_index"] == self.config.python_sdk_review_slot
        ):
            return None
        if data.get("model_fallback_attempt") == job["attempts"]:
            return None
        return next(
            (rule for rule in self.config.model_fallbacks if rule.matches(message)),
            None,
        )

    def start_model_fallback(self, slot, job, turn, fallback):
        slot_id = slot["id"]
        model = fallback.model
        effort = fallback.reasoning_effort or slot["effort"]
        entry = next(
            (
                item
                for item in self.models_for(slot)
                if item.get("model", item.get("id")) == model
            ),
            None,
        )
        supported = (
            [
                item["reasoningEffort"]
                for item in entry.get("supportedReasoningEfforts", [])
            ]
            if entry
            else []
        )
        if (
            not self.native_available(slot)
            or not slot["session_id"]
            or job["state"] != "reviewing"
            or effort not in supported
        ):
            LOG.warning(
                "model fallback unavailable slot=%s job=%s model=%s effort=%s",
                slot_id,
                job["id"],
                model,
                effort,
            )
            return False
        try:
            pr = self.github.pr(job)
            is_current = pr["state"] == "open" and pr["head"]["sha"] == job["head"]
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            # A failed read must not trap a completed turn in the scheduler.
            # Continue through the normal bounded review retry path.
            LOG.warning("model fallback PR lookup failed job=%s: %s", job["id"], error)
            return False
        if not is_current:
            return False
        # Do not create a new attempt or consume its fallback budget until
        # the previous turn's remote tools have actually stopped.
        turn.release()
        data = json.loads(job["data"])
        data["model_fallback_attempt"] = job["attempts"]
        directory = self.job_dir(job) / f"model-fallback-{time.time_ns()}"
        prompt = self.continuation_prompt(turn.directory, directory)
        self.store.update(
            job["id"],
            turn_dir=str(directory),
            data=json.dumps(data),
            error=None,
        )
        try:
            self.turns.pop(slot_id, None)
            selected = dict(slot, model=model, effort=effort)
            replacement = self.backend.start(
                selected,
                directory,
                self.workspace.ensure(slot_id),
                prompt,
                SCHEMA,
            )
        except Exception:
            self.turns[slot_id] = (turn, job["id"])
            self.store.update(job["id"], turn_dir=str(turn.directory), error=turn.error)
            raise
        self.turns[slot_id] = (replacement, job["id"])
        self.model_recoveries[slot_id] = {
            "job_id": job["id"],
            "turn_id": replacement.turn_id,
            "model": model,
            "effort": effort,
            "original_model": slot["model"],
            "original_effort": slot["effort"],
            "due": time.monotonic() + fallback.restore_seconds,
        }
        LOG.warning(
            "model fallback started slot=%s job=%s model=%s effort=%s restore_seconds=%s",
            slot_id,
            job["id"],
            model,
            effort,
            fallback.restore_seconds,
        )
        return True

    def process_model_recoveries(self):
        if self.dispatch_control["paused"]:
            return
        now = time.monotonic()
        for slot_id, recovery in list(self.model_recoveries.items()):
            if self.model_recoveries.get(slot_id) is not recovery:
                continue
            if now < recovery["due"]:
                continue
            current = self.turns.get(slot_id)
            slot = next(
                (
                    item
                    for item in self.store.slots(include_disabled=True)
                    if item["id"] == slot_id
                ),
                None,
            )
            if (
                slot is None
                or (slot["model"], slot["effort"])
                != (recovery["original_model"], recovery["original_effort"])
                or current
                and (
                    current[1] != recovery["job_id"]
                    or current[0].turn_id != recovery["turn_id"]
                )
            ):
                self.model_recoveries.pop(slot_id, None)
                continue
            if current is not None and current[0].stopping_at:
                continue
            if current is None:
                self.model_recoveries.pop(slot_id, None)
                LOG.info(
                    "model fallback finished; original model retained slot=%s model=%s",
                    slot_id,
                    recovery["original_model"],
                )
                continue
            try:
                if current[0].completed:
                    self.finish(slot_id, *current)
                    if self.model_recoveries.get(slot_id) is not recovery:
                        continue
                    current = self.turns.get(slot_id)
                    if current is None:
                        self.model_recoveries.pop(slot_id, None)
                        continue
                self.command(
                    "model",
                    {
                        "slot": slot_id,
                        "model": recovery["original_model"],
                        "reasoning_effort": recovery["original_effort"],
                    },
                    _model_recovery=True,
                )
            except (OSError, ValueError, RuntimeError, KeyError) as error:
                recovery["due"] = now + 1
                LOG.error(
                    "model fallback restore failed slot=%s job=%s error=%s",
                    slot_id,
                    recovery["job_id"],
                    error,
                )
                continue
            if self.model_recoveries.get(slot_id) is recovery:
                self.model_recoveries.pop(slot_id, None)
            LOG.warning(
                "model fallback restored slot=%s job=%s model=%s effort=%s",
                slot_id,
                recovery["job_id"],
                recovery["original_model"],
                recovery["original_effort"],
            )

    def launch(self, slot, job=None):
        if job:
            if job["kind"] == "work":
                return self.worker.launch(slot, job)
            prepared = self.prepare_review(slot, job)
            if prepared:
                self.start_review(slot, prepared)
            return
        slot_id = slot["id"]
        directory = (
            self.config.state_dir
            / "slots"
            / str(slot_id)
            / f"warmup-{slot['generation']}"
        )
        workspace = self.slot_workspace(slot)
        prompt = f"You are persistent mo-bot review slot {slot_id}. Future turns provide a new exact PR scope. Do not inspect files, run tools, or contact GitHub. Reply only with JSON ready=true."
        schema = WARMUP_SCHEMA
        if slot["role"] == "classifier":
            prompt = f"You are persistent mo-bot issue similarity session {slot_id}. Future turns ask whether issue reports describe the same underlying cause and can be fixed together. Do not inspect repositories, use tools, or contact GitHub. Reply only with JSON ready=true."
        turn = self.backend.start(slot, directory, workspace, prompt, schema)
        self.turns[slot_id] = (turn, None)
        self.refresh_status()

    def save_result(self, job, slot, result, actual_model=None, actual_effort=None):
        validate_result(result, SCHEMA)
        if result.get("job_id") != job["id"] or result.get("head_sha") != job["head"]:
            raise ValueError("review result identity mismatch")
        if bool(result["findings"]) != (result["decision"] == "request_changes"):
            raise ValueError(
                "confirmed findings require request_changes; other decisions need no findings"
            )
        if result["decision"] == "unchanged":
            metadata = json.loads(job["metadata"])
            if (
                not metadata.get("context_review")
                or metadata.get("forced")
                or type(metadata.get("context_prior_review_id")) is not int
                or job["review_attempted"]
                or job["review_id"]
            ):
                raise ValueError(
                    "unchanged requires an automatic contextual follow-up with a prior review"
                )
            if not result["summary"].strip() or not result["validation"]:
                raise ValueError("unchanged requires a reason and validation")
        if job["turn_dir"]:
            directory = Path(job["turn_dir"])
            rows = json.loads((directory / "evidence.json").read_text()).get(
                "discussion_index"
            )
            if rows and any(row["body"].strip() for row in rows):
                ledger_path = directory / "discussion-assessment.json"
                if not ledger_path.exists():
                    raise ValueError(
                        "discussion-assessment.json is required before a review decision"
                    )
                validate_ledger(rows, json.loads(ledger_path.read_text()))
        envelope = {
            "assessment": result,
            "model": actual_model or slot["model"],
            "effort": actual_effort or slot["effort"],
            "session_id": slot["session_id"],
            "slot": slot["id"],
            "generation": slot["generation"],
        }
        report_text(
            envelope
        )  # Check the publishable shape/budget before checkpointing.
        self.store.update(
            job["id"],
            state="publishing",
            slot_id=None,
            result=json.dumps(envelope),
            error=None,
        )

    def finish(self, slot_id, turn, key):
        if turn.__dict__.get("review_jobs"):
            return self.batches.finish(slot_id, turn, key)
        slot = next(
            s for s in self.store.slots(include_disabled=True) if s["id"] == slot_id
        )
        job = self.store.job(key) if key else None
        cleanup_pending = False
        fallback_started = False
        try:
            if (
                job
                and job["state"] == "canceling"
                and json.loads(job["data"]).get("paused")
                and turn.completed
            ):
                turn.backend.before_release(turn)
                data = json.loads(job["data"])
                if job["kind"] == "work":
                    data["workspace_archive"] = self.workspace.archive_worker(
                        slot_id, job
                    )
                self.store.update(
                    key,
                    state="queued",
                    slot_id=None,
                    data=json.dumps(data),
                    error="paused by operator",
                )
                return
            result = turn.result()
            if result is None:
                return
            if slot["role"] == "classifier":
                self.worker.classifier_complete(slot_id, result)
                self.store.slot_update(slot_id, ready=1)
                return
            if job and job["kind"] == "work":
                if job["state"] == "canceling":
                    self.store.update(
                        key,
                        state="superseded",
                        slot_id=None,
                        error="worker interrupted",
                    )
                else:
                    self.worker.consume(job, slot, result, turn.model, turn.effort)
                self.store.slot_update(slot_id, ready=1)
                return
            if slot["role"] == "review" and not self.workspace.clean(slot_id):
                raise SourceChanged("review worker modified source")
            if job and job["state"] == "canceling":
                self.store.update(
                    key,
                    state="superseded",
                    slot_id=None,
                    error=job["error"] or "old revision stopped",
                )
            elif job:
                self.save_result(job, slot, result, turn.model, turn.effort)
            elif turn.schema is not None and result != {"ready": True}:
                raise ValueError("warmup failed")
            self.store.slot_update(slot_id, ready=1)
        except CleanupPending:
            cleanup_pending = True
            # Transport cleanup is not a new workflow attempt. Retain the active
            # PR/slot lease and retry cleanup, without consuming recovery budget.
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            message = str(error)
            fallback = (
                self.model_fallback_for(slot, job, turn, message) if job else None
            )
            if fallback:
                try:
                    fallback_started = self.start_model_fallback(
                        slot, job, turn, fallback
                    )
                except CleanupPending:
                    cleanup_pending = True
                    return
                except (OSError, ValueError, RuntimeError, KeyError) as fallback_error:
                    LOG.warning(
                        "model fallback could not continue job=%s: %s",
                        key,
                        fallback_error,
                    )
                if fallback_started:
                    return
            if not turn.completed:
                turn.stop()
            if (
                slot["role"] == "review"
                and isinstance(error, SourceChanged)
                and "modified" in message
            ):
                self.workspace.quarantine(slot_id)
            if (
                isinstance(error, SourceChanged)
                or broken_session(message)
                or poisoned_session(message)
            ):
                self.store.slot_update(
                    slot_id, session_id=None, ready=0, generation=slot["generation"] + 1
                )
                if poisoned_session(message):
                    LOG.warning(
                        "session retired after non-resumable failure slot=%s job=%s: %s",
                        slot_id,
                        key,
                        message[:200],
                    )
            if job and job["kind"] == "work":
                if isinstance(error, SourceChanged) or job["state"] == "canceling":
                    self.worker.fail(job, error)
                else:
                    self.worker.retry(job, error)
            elif slot["role"] == "classifier":
                self.worker.classifier_failed(slot_id, error)
            elif job:
                expired = self.review_budget_expired(job)
                state = (
                    "superseded"
                    if job["state"] == "canceling"
                    else (
                        "queued"
                        if message in ("owner-wip", "draft")
                        or (
                            not expired
                            and not model_policy_rejection(message)
                            and job["attempts"]
                            - json.loads(job["data"]).get("review_recovery_base", 0)
                            <= self.config.max_recoveries
                            and not isinstance(error, SourceChanged)
                        )
                        else "failed"
                    )
                )
                self.store.update(
                    key,
                    state=state,
                    error=(
                        REVIEW_BUDGET_EXHAUSTED
                        if expired
                        and state == "failed"
                        and not model_policy_rejection(message)
                        else message
                    ),
                    slot_id=None,
                )
            if not job and slot["role"] != "classifier":
                self.cooldown = time.monotonic() + 60
            if job and self.store.job(key)["state"] == "queued":
                self.model_recoveries.pop(slot_id, None)
                self.store.update(
                    key, retry_at=max(self.store.job(key)["retry_at"], time.time() + 60)
                )
            elif job:
                self.model_recoveries.pop(slot_id, None)
            LOG.error("turn failed slot=%s job=%s error=%s", slot_id, key, message)
        finally:
            # Keep the completed turn and its slot fence if processing raised an
            # unexpected exception; the next tick can retry the same result.
            if (
                turn.completed
                and not cleanup_pending
                and not fallback_started
                and sys.exc_info()[0] is None
            ):
                turn.release()
                self.turns.pop(slot_id, None)

    def replace_unpublished_review(self, job, metadata, trigger, reason):
        candidate = {
            **metadata,
            "repo": job["repo"],
            "number": job["pr"],
            "headRefOid": job["head"],
            "trigger_key": f"{trigger}:after:{job['id']}",
        }
        if self.store.enqueue(candidate, replaces_review=(job["id"], reason)):
            self.eligible.add(
                self.store.key(
                    job["repo"], job["pr"], job["head"], candidate["trigger_key"]
                )
            )
        elif self.store.job(job["id"])["state"] == "publishing":
            self.store.update(
                job["id"],
                error="new review waits for prior publication reconciliation",
                retry_at=time.time() + 60,
            )

    def publish(self, job):
        if json.loads(job["data"]).get("paused"):
            return
        if job["kind"] == "work":
            return self.worker.publish(job)
        if not job["review_attempted"] and self.store.pr_busy(job):
            # The existing PR fence is the wakeup condition. Keep this wait
            # idempotent and publish promptly when the fence is released.
            if job["error"] or job["retry_at"]:
                self.store.update(job["id"], error=None, retry_at=0)
            return
        pr = self.github.pr(job)
        metadata = json.loads(job["metadata"])
        forced = metadata.get("forced")
        if not job["review_attempted"] and not forced:
            if pr.get("draft"):
                self.store.update(job["id"], error="draft", retry_at=time.time() + 60)
                return
            if owner_wip(pr, self.config.reviewer):
                self.store.update(
                    job["id"], error="owner-wip", retry_at=time.time() + 60
                )
                return
        if pr["state"] != "open" or pr["head"]["sha"] != job["head"]:
            self.github.patch_comment(
                job,
                "superseded",
                "Review belongs to an older commit; it is not a review of the current head.",
            )
            self.store.update(
                job["id"],
                state="superseded",
                comment_state="superseded",
                error="head changed before publication",
            )
            return
        # Discovery eligibility selects new model work, not completed reports.
        # CI failure, merge conflicts or a discovery refresh must not withhold
        # an assessment. Live head/context checks and write fences still apply.
        if not job["review_attempted"]:
            base_branch = metadata.get("review_base_branch")
            if not base_branch and job["attempts"]:
                # Jobs prepared by the previous release recorded the target in
                # their original attempt manifest, including on model fallback.
                manifest = (
                    self.job_dir(job) / f"attempt-{job['attempts']}" / "evidence.json"
                )
                if manifest.is_file():
                    previous_base = json.loads(manifest.read_text()).get(
                        "review_base", {}
                    )
                    base_branch = previous_base.get("branch")
            if base_branch and base_branch != pr["base"]["ref"]:
                self.replace_unpublished_review(
                    job,
                    {**metadata, "context_review": False, "target_recheck": True},
                    "target-changed",
                    f"Target branch changed from `{base_branch}` to `{pr['base']['ref']}` "
                    "before publication. A full review of the new target is queued.",
                )
                return
        previous_digest = metadata.get("discussion_digest")
        previous_issue_digest = metadata.get("linked_issue_digest")
        if (previous_digest or previous_issue_digest) and not job["review_attempted"]:
            current_digest, current_issue_digest = (
                previous_digest,
                previous_issue_digest,
            )
            discussion = None
            if previous_digest:
                discussion = self.github.discussion(job)
                rows = inventory(discussion, self.github.author)
                current_digest = digest(rows)
            # A discussion change already requires a new review. Avoid an
            # unrelated issue lookup before enqueuing that fresh snapshot.
            if previous_issue_digest and current_digest == previous_digest:
                issues = self.github.linked_issues(job, pr, discussion)
                unavailable = "linked issue evidence unavailable before publication"
                if (
                    metadata.get("linked_issue_complete")
                    and not issues["complete"]
                    and job["error"] != unavailable
                ):
                    # Retry once for transient errors. If the evidence remains
                    # unavailable, review a new snapshot that discloses that.
                    self.store.update(
                        job["id"],
                        error=unavailable,
                        retry_at=time.time() + 60,
                    )
                    return
                current_issue_digest = linked_issue_digest(
                    pr, issues, self.github.author
                )
            discussion_changed = current_digest != previous_digest
            issue_changed = current_issue_digest != previous_issue_digest
            if discussion_changed or issue_changed:
                # Preserve the assessment and markers. Changed input is a new
                # review round, not a replay of a non-idempotent POST.
                reason = (
                    "linked issue or PR description" if issue_changed else "discussion"
                )
                trigger = (
                    f"review-context:{current_digest or ''}:{current_issue_digest}"
                    if issue_changed
                    else "discussion:" + current_digest
                )
                # A later input can return to an earlier digest. The predecessor
                # distinguishes that new round without replaying an old job.
                self.replace_unpublished_review(
                    job,
                    {
                        **metadata,
                        "discussion_digest": current_digest,
                        "linked_issue_digest": current_issue_digest,
                        "context_review": not metadata.get("target_recheck"),
                    },
                    trigger,
                    f"{reason} changed before publication",
                )
                return
        envelope = json.loads(job["result"])
        if envelope["assessment"]["decision"] == "unchanged":
            if forced:
                # A force request after the lightweight assessment still
                # requires the full review; preserve the existing claim.
                self.store.update(
                    job["id"], state="queued", result=None, retry_at=0, error=None
                )
                self.eligible.add(job["id"])
                return
            # Revalidate the prior review after all head/discussion fences. A
            # dismissed or superseded prior review cannot justify silence.
            discussion = discussion if previous_digest else self.github.discussion(job)
            prior = prior_bot_review(discussion, self.github.author, job["head"])
            if not prior or prior["id"] != metadata.get("context_prior_review_id"):
                self.store.update(
                    job["id"],
                    state="queued",
                    result=None,
                    retry_at=0,
                    error="prior review changed; contextual assessment must be reconsidered",
                )
                self.eligible.add(job["id"])
                return
            review_url = (
                prior.get("html_url")
                or f"https://github.com/{job['repo']}/pull/{job['pr']}#pullrequestreview-{prior['id']}"
            )
            self.github.patch_comment(
                job,
                "done",
                f"New discussion was assessed; the [previous review]({review_url}) remains unchanged.",
            )
            self.store.update(job["id"], state="done", comment_state="done", error=None)
            LOG.info(
                "context unchanged PR=%s head=%s job=%s",
                job["pr"],
                job["head"],
                job["id"],
            )
            return
        text = report_text(envelope)
        event = (
            "COMMENT"
            if pr.get("user", {}).get("login")
            in {self.config.reviewer, self.github.author}
            else {
                "approve": "APPROVE",
                "request_changes": "REQUEST_CHANGES",
                "needs_validation": "COMMENT",
            }[envelope["assessment"]["decision"]]
        )
        if job["review_event"] and job["review_event"] != event:
            raise RuntimeError(
                "publication event changed; manual reconciliation required"
            )
        self.store.update(job["id"], review_event=event)
        review = self.github.find_review(job)
        if review:
            self.github.validate_review(review, job, event)
            if job["review_id"] and job["review_id"] != review["id"]:
                raise RuntimeError(
                    "publication review ID changed; manual reconciliation required"
                )
        elif job["review_attempted"] or job["review_id"]:
            self.store.update(
                job["id"],
                state="failed",
                error="ambiguous review submission; remote marker absent; manual reconciliation required",
            )
            return
        else:
            # Persist the fence BEFORE the non-idempotent POST. On an uncertain
            # response, reconcile authenticated markers; never blindly POST again.
            review = self.github.submit_review(
                job,
                event,
                text,
                before_post=lambda: self.store.update(job["id"], review_attempted=1),
            )
        self.store.update(job["id"], review_id=review["id"], review_attempted=1)
        review_url = review.get("html_url") or (
            f"https://github.com/{job['repo']}/pull/{job['pr']}"
            f"#pullrequestreview-{review['id']}"
        )
        self.github.patch_comment(
            job, "done", f"Review completed. [Read the assessment]({review_url})."
        )
        self.store.update(job["id"], state="done", comment_state="done", error=None)
        LOG.info("published PR=%s head=%s job=%s", job["pr"], job["head"], job["id"])

    def slot_workspace(self, slot):
        if slot["role"] == "worker":
            return self.workspace.worker_ensure(slot["id"])
        if slot["role"] == "classifier":
            path = self.config.state_dir / "classifier" / str(slot["id"])
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            return path
        return self.workspace.ensure(slot["id"])

    def open_session(self, slot):
        if time.monotonic() < self.node_session_retry.get(slot["id"], 0):
            return
        try:
            self._open_session(slot)
            self.node_session_retry.pop(slot["id"], None)
        except Exception as error:
            self.store.slot_update(slot["id"], ready=0)
            if slot["role"] == "classifier":
                self.worker.classifier_unavailable(error)
            self.node_session_retry[slot["id"]] = time.monotonic() + 60
            LOG.warning(
                "session blocked slot=%s node=%s: %s", slot["id"], slot["node"], error
            )

    def _open_session(self, slot):
        workspace = self.slot_workspace(slot)
        response, replaced = self.backend.session(slot, workspace)
        self.store.slot_update(
            slot["id"],
            session_id=response["thread"]["id"],
            generation=slot["generation"] + int(replaced),
            ready=1,
            model=slot["model"],
            effort=slot["effort"],
        )
        if response["thread"]["id"] != slot["session_id"]:
            updated = next(s for s in self.store.slots() if s["id"] == slot["id"])
            self.launch(updated)

    def refresh_status(self):
        sessions = []
        for slot in self.store.slots(include_disabled=True):
            current = self.turns.get(slot["id"])
            semantic = self.worker.classifications.get(slot["id"])
            owned = self.store.db.execute(
                "SELECT * FROM jobs WHERE slot_id=? AND kind='work' AND state IN ('queued','reviewing','publishing','canceling') ORDER BY created LIMIT 1",
                (slot["id"],),
            ).fetchone()
            sessions.append(
                {
                    **dict(slot),
                    "draining": bool(not slot["enabled"] and (current or owned)),
                    "state": "disabled"
                    if not slot["enabled"] and not current and not owned
                    else "running"
                    if current
                    else (
                        owned["state"]
                        if owned
                        else "idle"
                        if slot["ready"]
                        and self.backend
                        and not self.backend.dead
                        and (
                            not isinstance(self.backend, Nodes)
                            or self.backend.available(slot)
                        )
                        else "recovering"
                    ),
                    "turn_id": current[0].turn_id if current else None,
                    "active_model": current[0].model if current else None,
                    "active_effort": current[0].effort if current else None,
                    "job_id": current[1]
                    if current
                    else (owned["id"] if owned else None),
                    "job_ids": turn_jobs(*current)
                    if current
                    else ([owned["id"]] if owned else []),
                    "token_usage": current[0].__dict__.get("token_usage")
                    if current
                    else None,
                    "semantic_issue": semantic[0]["number"] if semantic else None,
                    "phase": owned["phase"] if owned else None,
                    "last_activity_at": getattr(current[0], "last_activity_at", None)
                    if current
                    else None,
                    "activity_age_seconds": max(
                        0, time.time() - current[0].last_activity_at
                    )
                    if current
                    and isinstance(
                        getattr(current[0], "last_activity_at", None), (int, float)
                    )
                    else None,
                }
            )
        jobs = [dict(j) for j in self.store.summaries()]
        for job in jobs:
            job["metadata"] = json.loads(job["metadata"])
            job["data"] = json.loads(job["data"])
            job["result"] = json.loads(job["result"]) if job["result"] else None
            harness_request = job["data"].get("harness_request") or {}
            harness_result = job["data"].get("harness_result") or {}
            harness_waiting = (
                harness_request.get("status") in ("pending", "running")
                and harness_request.get("expires_at", 0) > time.time()
            )
            busy = (
                self.store.pr_busy(job)
                if job["state"] in ("queued", "publishing")
                else None
            )
            job["dispatchable"] = (
                job["state"] == "queued"
                and not self.dispatch_control["paused"]
                and not self.disk_space_blocked
                and not job["data"].get("paused")
                and not harness_waiting
                and job["id"] in self.eligible
                and job["retry_at"] <= time.time()
                and not busy
            )
            status = self.admission.get(str(job["pr"]), {})
            job["wait_reason"] = None
            if job["state"] == "queued" and not job["dispatchable"]:
                job["wait_reason"] = (
                    "operator paused"
                    if job["data"].get("paused")
                    else "service draining"
                    if self.dispatch_control["paused"]
                    else "insufficient disk space"
                    if self.disk_space_blocked
                    else "semantic harness coordination"
                    if harness_waiting
                    else "active task for same PR"
                    if busy
                    else "external prerequisite: "
                    + job["data"]["recovery_wait"]["guidance"]
                    if job["retry_at"] > time.time()
                    and job["data"].get("recovery_wait")
                    else "automatic author commit cooldown"
                    if job["retry_at"] > time.time()
                    and job["error"] == "author-review-cooldown"
                    else "retry backoff"
                    if job["retry_at"] > time.time()
                    else status.get("reason", "awaiting successful discovery")
                    if status.get("head") == job["head"]
                    else "awaiting successful discovery"
                )
            elif (
                job["state"] == "publishing"
                and job["kind"] == "review"
                and not job["review_attempted"]
                and busy
            ):
                job["wait_reason"] = "review publication waiting for active task"
            if (
                job["state"] == "queued"
                and job["dispatchable"]
                and job["data"].get("recovery_wait")
            ):
                job["wait_reason"] = (
                    "external prerequisite readiness recheck queued: "
                    + job["data"]["recovery_wait"]["guidance"]
                )
            job["attention_required"] = bool(
                job["data"].get("paused")
                or (
                    harness_result.get("status") in ("needs_input", "error")
                    and harness_result.get("request_id") == harness_request.get("id")
                )
                or (
                    job["error"]
                    and job["error"] != "author-review-cooldown"
                    and job["state"] in ("queued", "publishing", "failed", "canceling")
                )
            )
            job["manual_required"] = bool(
                job["data"].get("manual_reconciliation")
                or (
                    job["state"] == "failed"
                    and job["claim_attempted"]
                    and job["comment_id"] is None
                )
            )
            if job["manual_required"]:
                job["next_retry_at"] = None
            elif job["state"] == "publishing" and job["kind"] == "work":
                job["next_retry_at"] = job["data"].get("publication_next_at")
            else:
                job["next_retry_at"] = job["retry_at"]
        alerts = [
            {
                "kind": "job_waiting"
                if j["state"] == "queued"
                and j["data"].get("recovery_wait")
                and not j["data"].get("paused")
                else "job_blocked",
                "job_id": j["id"],
                "pr": j["pr"],
                "state": j["state"],
                "reason": j["error"]
                or (j["data"].get("harness_result") or {}).get("guidance")
                or (j["data"].get("harness_result") or {}).get("rationale"),
                "manual_required": j["manual_required"],
                "next_retry_at": j["next_retry_at"],
            }
            for j in jobs
            if j["attention_required"]
        ]
        if self.disk_space_blocked:
            alerts.append(
                {
                    "kind": "disk_space_low",
                    "job_id": None,
                    "reason": "Insufficient disk space for new tasks",
                    "free_bytes": self.disk_free_bytes,
                    "required_bytes": self.config.minimum_free_gib * 1024**3,
                }
            )
        alerts += [
            {
                "kind": "worker_discovery_blocked",
                "job_id": None,
                "target": target,
                "pr": int(target) if target.isdigit() else None,
                "reason": reason,
            }
            for target, reason in self.worker.discovery_errors.items()
        ]
        alerts += [
            {
                "kind": "session_inactive",
                "slot": s["id"],
                "job_id": s["job_id"],
                "last_activity_at": s["last_activity_at"],
                "activity_age_seconds": s["activity_age_seconds"],
                "reason": "No native activity for 5 minutes; inspect progress/history before interrupting.",
            }
            for s in sessions
            if s["activity_age_seconds"] is not None
            and s["activity_age_seconds"] >= 300
        ]
        with self.status_lock:
            self.status = {
                "service_id": self.config.service_id,
                "last_error": self.last_error,
                "scratch_cleanup": dict(self.artifacts.status),
                "disk_space": {
                    "free_bytes": self.disk_free_bytes,
                    "required_bytes": self.config.minimum_free_gib * 1024**3,
                    "dispatch_blocked": self.disk_space_blocked,
                },
                "updated_at": time.time(),
                "backend_alive": bool(self.backend and not self.backend.dead),
                "unresolved_claim_count": self.store.unresolved_claim_count(),
                "review_batch_size": self.config.batch_size,
                "sessions": sessions,
                "pools": {
                    role: {
                        "sessions": self.store.capacity(role),
                        "draining": sum(
                            s["draining"] for s in sessions if s["role"] == role
                        ),
                    }
                    for role in ("review", "worker", "classifier")
                },
                "alerts": alerts,
                "dispatch_control": {
                    **self.dispatch_control,
                    "drained": bool(self.dispatch_control["paused"] and not self.turns),
                },
                "jobs": jobs,
                "models": self.models_for({"node": "local"}),
                "nodes": self.backend.status(self.models)
                if isinstance(self.backend, Nodes)
                else [
                    {
                        "name": "local",
                        "transport": "local",
                        "state": "connected"
                        if self.backend and not self.backend.dead
                        else "recovering",
                    }
                ],
                "worker_discovery_errors": self.worker.discovery_errors.copy(),
                "worker_discovery_exclusions": self.worker.discovery_exclusions.copy(),
                "discovery": {
                    "running": self.discovery.process is not None,
                    "last_success_at": self.last_scan_at,
                    "error": self.scan_error,
                },
                "queue_counts": dict(
                    self.store.db.execute(
                        "SELECT state, COUNT(*) FROM jobs GROUP BY state"
                    ).fetchall()
                ),
                "next_scan_seconds": max(0, self.next_scan - time.monotonic()),
                "cooldown_seconds": max(0, self.cooldown - time.monotonic()),
            }

    def request(self, action, arguments):
        if self.stopping:
            raise RuntimeError("service is stopping")
        future = Future()
        self.commands.put_nowait((action, arguments, future))
        return future

    def handle_commands(self):
        for _ in range(16):
            try:
                action, args, future = self.commands.get_nowait()
            except queue.Empty:
                return
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = self.command(action, args)
                future.set_result(result)
            except Exception as error:
                future.set_exception(error)

    def command(self, action, args, *, _model_recovery=False):
        if action == "resize_pool":
            role, count = args.get("role"), args.get("sessions")
            if (
                role not in ("review", "worker", "classifier")
                or type(count) is not int
                or not 0 <= count <= 8
                or (role == "classifier" and count > 1)
            ):
                raise ValueError(
                    "pool must be review|worker and sessions an integer 0..8"
                )
            if (
                role == "worker"
                and count
                and self.config.issue_skill
                and not self.config.issue_skill.is_file()
            ):
                raise ValueError(
                    f"issue-to-pr skill missing: {self.config.issue_skill}"
                )
            if (
                role == "review"
                and count
                and self.config.python_sdk_review_slot is not None
                and count <= self.config.python_sdk_review_slot
            ):
                raise ValueError(
                    "review pool must retain the configured Python SDK slot"
                )
            defaults = {}
            for index in range(count):
                override = next(
                    (
                        o
                        for o in self.config.session_overrides
                        if o.get("role", "review") == role and o["slot"] == index
                    ),
                    {},
                )
                node = override.get("node", "local")
                definition = next(
                    (n for n in self.config.nodes if n["name"] == node), None
                )
                if node != "local" and definition is None:
                    raise ValueError(f"node unavailable in configuration: {node}")
                defaults[index] = {
                    "model": (
                        CLASSIFIER_MODEL
                        if role == "classifier"
                        else override.get(
                            "model",
                            self.config.worker_model
                            if role == "worker"
                            else self.config.model,
                        )
                    ),
                    "effort": (
                        CLASSIFIER_EFFORT
                        if role == "classifier"
                        else override.get(
                            "reasoning_effort",
                            self.config.worker_effort
                            if role == "worker"
                            else self.config.reasoning_effort,
                        )
                    ),
                    "node": node,
                    "endpoint": json.dumps(
                        {k: definition[k] for k in ("name", "ssh", "codex")},
                        sort_keys=True,
                    )
                    if definition
                    else "local",
                }
            reactivated = [
                s
                for s in self.store.slots(include_disabled=True)
                if s["role"] == role and not s["enabled"] and s["pool_index"] < count
            ]
            for slot in reactivated:
                settings = defaults[slot["pool_index"]]
                if slot["id"] in self.turns and self.store.node_binding_changed(
                    slot, settings["node"], settings["endpoint"]
                ):
                    raise ValueError(
                        f"cannot move active session {slot['id']} to a different node"
                    )
            self.store.resize_pool(role, count, defaults)
            for slot in reactivated:
                slot_id = slot["id"]
                if slot_id not in self.turns:
                    # It may have been disabled during backend/service restart;
                    # resume its native thread before dispatch, retaining identity.
                    self.store.slot_update(slot_id, ready=0)
            self.next_scan = 0.0
            self.refresh_status()
            LOG.warning("pool resized role=%s sessions=%s", role, count)
            return {
                "role": role,
                **self.status["pools"][role],
                "slots": [s for s in self.status["sessions"] if s["role"] == role],
            }
        if action in ("drain", "resume_dispatch"):
            reason = args.get("reason", "operator request")
            if not isinstance(reason, str) or not 1 <= len(reason) <= 500:
                raise ValueError("reason must be 1..500 characters")
            self.dispatch_control = {
                "paused": action == "drain",
                "reason": reason,
                "at": time.time(),
            }
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO meta(key,value) VALUES('dispatch_control',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(self.dispatch_control),),
                )
            LOG.warning("dispatch control action=%s reason=%s", action, reason)
            return {
                **self.dispatch_control,
                "drained": bool(self.dispatch_control["paused"] and not self.turns),
            }
        if action in (
            "pause_job",
            "resume_job",
            "retry_job",
            "cleanup_job",
            "rerun_job",
        ):
            return self.control_job(action, args)
        if action == "guide_job":
            request = self.harness.request(
                args.get("job_id"), "operator", args.get("text", "")
            )
            return {"job_id": args.get("job_id"), "request": request}
        if action == "job":
            job = self.store.job(args["job_id"])
            if job is None:
                raise ValueError("unknown job")
            row = dict(job)
            for key in ("metadata", "data", "result"):
                row[key] = json.loads(row[key]) if row[key] else None
            return row
        if action == "reconcile":
            job = self.store.job(args.get("job_id"))
            if (
                job
                and job["kind"] == "review"
                and (
                    job["state"] in ("failed", "publishing")
                    or (job["state"] == "done" and job["review_id"])
                )
                and job["review_attempted"]
                and job["review_event"]
                and job["result"]
                and job["comment_id"]
            ):
                # Reuse the normal publication path and its remote-write fence.
                # Repeating this command must not reset an existing retry.
                if job["state"] == "failed":
                    self.store.update(
                        job["id"], state="publishing", error=None, retry_at=0
                    )
                return self.command("job", {"job_id": job["id"]})
            if not job or job["kind"] != "work" or job["state"] != "publishing":
                raise ValueError(
                    "reconcile requires a publishing worker or an attempted review"
                )
            return self.worker.reconcile(job)
        if action == "resolve_review_claim":
            return self.resolve_review_claim(args)
        if action == "work":
            return self.worker.enqueue(
                args.get("target_type", "pr"),
                args.get("number", args.get("pr")),
                args.get("hint"),
            )
        if action == "model":
            if self.dispatch_control["paused"] and not _model_recovery:
                raise ValueError(
                    "service is draining; resume dispatch before starting a model-switch turn"
                )
            slot = next(
                (s for s in self.store.slots() if s["id"] == args["slot"]), None
            )
            if slot is None:
                raise ValueError("unknown session slot")
            if not slot["enabled"]:
                raise ValueError("slot is draining; enable it before changing model")
            model = args.get("model", slot["model"])
            effort = args.get("reasoning_effort", slot["effort"])
            if slot["role"] == "classifier" and (model, effort) != (
                CLASSIFIER_MODEL,
                CLASSIFIER_EFFORT,
            ):
                raise ValueError(
                    f"semantic classifier is pinned to {CLASSIFIER_MODEL}/{CLASSIFIER_EFFORT}"
                )
            if (
                slot["role"] == "review"
                and slot["pool_index"] == self.config.python_sdk_review_slot
                and (model, effort)
                != (PYTHON_SDK_REVIEW_MODEL, PYTHON_SDK_REVIEW_EFFORT)
            ):
                raise ValueError(
                    "Python SDK review slot is pinned to "
                    f"{PYTHON_SDK_REVIEW_MODEL}/{PYTHON_SDK_REVIEW_EFFORT}"
                )
            entry = next(
                (
                    m
                    for m in self.models_for(slot)
                    if m.get("model", m.get("id")) == model
                ),
                None,
            )
            if not entry:
                raise ValueError("model unavailable; consult GET /api/models")
            supported = [
                e["reasoningEffort"] for e in entry.get("supportedReasoningEfforts", [])
            ]
            if effort not in supported:
                raise ValueError(
                    f"unsupported reasoning effort; available: {supported}"
                )
            if not self.native_available(slot) or not slot["session_id"]:
                raise ValueError("native session unavailable; model was not changed")
            current = self.turns.get(slot["id"])
            if slot["role"] == "worker":
                reserved = self.store.db.execute(
                    "SELECT 1 FROM jobs WHERE slot_id=? AND kind='work' AND state IN ('queued','reviewing','publishing','canceling')",
                    (slot["id"],),
                ).fetchone()
                if current or reserved:
                    raise ValueError(
                        "worker model change requires idle slot; mandatory delivery gates cannot be lowered"
                    )
                self.store.slot_update(slot["id"], model=model, effort=effort)
                selected = next(s for s in self.store.slots() if s["id"] == slot["id"])
                self.launch(selected)
                return {
                    "slot": slot["id"],
                    "model": model,
                    "reasoning_effort": effort,
                    "effective": "next_worker_task",
                }
            if current and current[0].completed:
                self.finish(slot["id"], *current)
                current = self.turns.get(slot["id"])
            if current and (current[0].model, current[0].effort) == (model, effort):
                return {
                    "slot": slot["id"],
                    "session_id": slot["session_id"],
                    "model": model,
                    "reasoning_effort": effort,
                    "effective": "current_turn",
                    "turn_id": current[0].turn_id,
                }
            job = self.store.job(current[1]) if current and current[1] else None
            if current:
                current[0].stop()
                if not current[0].completion.wait(10):
                    if isinstance(self.backend, Nodes):
                        self.backend.close_slot(slot)
                    else:
                        self.backend.close()
                    raise RuntimeError(
                        "native interruption timed out; no replacement turn started"
                    )
                if not self.native_available(slot):
                    raise RuntimeError(
                        "backend disconnected; no replacement turn started"
                    )
                if current[0].__dict__.get("review_jobs"):
                    self.batches.finish(slot["id"], *current)
                    if slot["id"] in self.turns:
                        raise ValueError("batch tool cleanup is unconfirmed")
                    # Preserve each checkpoint and let unfinished members resume
                    # independently with the newly selected model.
                    job = None
                else:
                    current[0].release()
                    self.turns.pop(slot["id"], None)
            if job:
                pr = self.github.pr(job)
                if (
                    job["state"] == "canceling"
                    or pr["state"] != "open"
                    or pr["head"]["sha"] != job["head"]
                ):
                    self.store.update(
                        job["id"],
                        state="superseded",
                        slot_id=None,
                        error="head changed during model switch",
                    )
                    job = None
                elif self.review_budget_expired(job):
                    self.store.update(
                        job["id"],
                        state="failed",
                        slot_id=None,
                        error=REVIEW_BUDGET_EXHAUSTED,
                    )
                    job = None
            self.store.slot_update(slot["id"], model=model, effort=effort)
            selected = next(s for s in self.store.slots() if s["id"] == slot["id"])
            if job:
                # Same job/head/comment; resume frozen evidence in the SAME thread.
                old = current[0]
                directory = self.job_dir(job) / f"model-switch-{time.time_ns()}"
                try:
                    prompt = self.continuation_prompt(old.directory, directory)
                    self.store.update(job["id"], turn_dir=str(directory))
                    turn = self.backend.start(
                        selected,
                        directory,
                        self.workspace.ensure(slot["id"]),
                        prompt,
                        SCHEMA,
                    )
                    self.turns[slot["id"]] = (turn, job["id"])
                except Exception as error:
                    self.store.update(
                        job["id"], state="queued", slot_id=None, error=str(error)
                    )
                    raise
            else:
                if _model_recovery:
                    self.refresh_status()
                    return {
                        "slot": slot["id"],
                        "session_id": slot["session_id"],
                        "model": model,
                        "reasoning_effort": effort,
                        "effective": "model_restored",
                        "turn_id": None,
                        "continued_job": None,
                    }
                self.launch(selected)
            turn = self.turns[slot["id"]][0]
            self.refresh_status()
            return {
                "slot": slot["id"],
                "session_id": slot["session_id"],
                "model": model,
                "reasoning_effort": effort,
                "effective": "native_turn_started",
                "turn_id": turn.turn_id,
                "continued_job": job["id"] if job else None,
            }
        if action == "enqueue":
            pr_number = args.get("pr")
            if type(pr_number) is not int or pr_number <= 0:
                raise ValueError("pr must be a positive integer")
            if args.get("force") is not True:
                raise ValueError("manual admission requires explicit force=true")
            pr = self.github.api(f"repos/{self.config.repository}/pulls/{pr_number}")
            if pr["state"] != "open":
                raise ValueError("only open PRs can be queued")
            candidate = {
                "repo": self.config.repository,
                "number": pr_number,
                "headRefOid": pr["head"]["sha"],
                "forced": True,
            }
            key = self.store.key(candidate["repo"], pr_number, candidate["headRefOid"])
            # Prefer a live/latest round over the legacy per-head job. Completed
            # rounds are immutable; changed discussion receives its own identity.
            rounds = [
                j
                for j in self.store.jobs()
                if j["kind"] == "review"
                and j["repo"] == candidate["repo"]
                and j["pr"] == pr_number
                and j["head"] == candidate["headRefOid"]
            ]
            existing_job = rounds[0] if rounds else None
            if existing_job:
                key = existing_job["id"]
                if existing_job["state"] == "done":
                    prior_result = json.loads(existing_job["result"] or "{}")
                    if (
                        prior_result.get("assessment", {}).get("decision")
                        == "unchanged"
                    ):
                        if self.store.review_uncertain(candidate["repo"], pr_number):
                            raise ValueError(
                                "prior review writes require reconciliation before forced re-review"
                            )
                        candidate["trigger_key"] = f"force:{time.time_ns()}"
                        key = self.store.key(
                            candidate["repo"],
                            pr_number,
                            candidate["headRefOid"],
                            candidate["trigger_key"],
                        )
                        existing_job = None
                if existing_job and existing_job["state"] == "done":
                    discussion = self.github.discussion(existing_job)
                    rows = inventory(discussion, self.github.author)
                    fingerprint = digest(rows)
                    old_digest = json.loads(existing_job["metadata"]).get(
                        "discussion_digest"
                    )
                    published_at = (
                        next(
                            (
                                r.get("submitted_at")
                                for r in discussion["reviews"]
                                if r.get("id") == existing_job["review_id"]
                            ),
                            None,
                        )
                        or existing_job["updated"]
                    )
                    changed = (
                        fingerprint != old_digest
                        if old_digest
                        else new_since(rows, published_at)
                    )
                    if changed:
                        if self.store.review_uncertain(candidate["repo"], pr_number):
                            raise ValueError(
                                "prior review writes require reconciliation before contextual re-review"
                            )
                        candidate.update(
                            context_review=True,
                            discussion_digest=fingerprint,
                            trigger_key="discussion:" + fingerprint,
                        )
                        key = self.store.key(
                            candidate["repo"],
                            pr_number,
                            candidate["headRefOid"],
                            candidate["trigger_key"],
                        )
                        existing_job = self.store.job(key)
            if existing_job:
                recoverable = (
                    existing_job["state"] == "superseded"
                    and existing_job["error"]
                    in (
                        "merge-only-reviewed",
                        "PR closed or head changed",
                        "PR changed before dispatch",
                    )
                    and not existing_job["claim_attempted"]
                    and not existing_job["review_attempted"]
                    and not existing_job["comment_id"]
                    and not existing_job["result"]
                )
                if (
                    existing_job["state"] in ("queued", "reviewing", "publishing")
                    or recoverable
                ):
                    metadata = json.loads(existing_job["metadata"])
                    metadata["forced"] = True
                    update = {"metadata": json.dumps(metadata)}
                    if recoverable:
                        update.update(state="queued", error=None, retry_at=0)
                    if existing_job["error"] in (
                        "owner-wip",
                        "author-review-cooldown",
                    ):
                        update.update(error=None, retry_at=0)
                    self.store.update(key, **update)
                    self.eligible.add(key)
                return {"enqueued": recoverable, "job": dict(self.store.job(key))}
            remote = self.github.find_comment(
                {
                    "id": key,
                    "repo": candidate["repo"],
                    "pr": pr_number,
                    "head": candidate["headRefOid"],
                }
            )
            self.store.enqueue(candidate)
            if remote:
                job = self.store.job(key)
                state = self.github.owned_marker(remote, job)["state"]
                self.store.update(
                    key,
                    state="done" if state == "done" else "failed",
                    comment_id=remote["id"],
                    comment_state=state,
                    error="remote claim restored; refusing duplicate review",
                )
            else:
                self.eligible.add(key)
            return {"enqueued": not bool(remote), "job": dict(self.store.job(key))}
        if action in ("message", "history", "interrupt"):
            slot_id = args["slot"]
            slot = next(
                (
                    s
                    for s in self.store.slots(include_disabled=True)
                    if s["id"] == slot_id
                ),
                None,
            )
            if not slot or not slot["session_id"] or not self.native_available(slot):
                raise ValueError("session unavailable")
            current = self.turns.get(slot_id)
            if action == "history":
                thread = self.backend.call(
                    "thread/read",
                    {"threadId": slot["session_id"], "includeTurns": False},
                )["thread"]
                page = self.backend.call(
                    "thread/items/list",
                    {
                        "threadId": slot["session_id"],
                        "limit": 20,
                        "sortDirection": "desc",
                        "cursor": args.get("cursor"),
                    },
                )
                turns = {}
                for entry in reversed(page["data"]):
                    turns.setdefault(
                        entry["turnId"], {"id": entry["turnId"], "items": []}
                    )["items"].append(entry["item"])
                return {
                    "thread": {**thread, "turns": list(turns.values())},
                    "nextCursor": page.get("nextCursor"),
                    "history_limited": True,
                }
            if action == "interrupt":
                if current:
                    for key in turn_jobs(*current):
                        if self.store.job(key)["state"] == "reviewing":
                            self.store.update(
                                key, state="canceling", error="operator interrupted"
                            )
                    current[0].error = "operator interrupted"
                    current[0].stop()
                return {"interrupted": bool(current)}
            expected = args.get("expected_turn_id")
            if expected is not None and (not current or current[0].turn_id != expected):
                raise ValueError(
                    "active turn changed; no message or idle conversation started"
                )
            text = args.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 16000:
                raise ValueError("text must contain 1..16000 characters")
            if current:
                response = current[0].steer(text)
                return {"steered": True, "session_id": slot["session_id"], **response}
            if not slot["enabled"]:
                raise ValueError("slot disabled; enable it before starting idle chat")
            if self.dispatch_control["paused"]:
                raise ValueError(
                    "service is draining; idle chat cannot start a new turn"
                )
            if (
                slot["role"] == "worker"
                and self.store.db.execute(
                    "SELECT 1 FROM jobs WHERE slot_id=? AND kind='work' AND state IN ('queued','publishing')",
                    (slot_id,),
                ).fetchone()
            ):
                raise ValueError(
                    "worker slot reserved by a task phase/delivery; chat cannot steal it"
                )
            directory = (
                self.config.state_dir
                / "slots"
                / str(slot_id)
                / f"chat-{time.time_ns()}"
            )
            turn = self.backend.start(
                slot,
                directory,
                self.slot_workspace(slot),
                "Operator conversation. Remain read-only; do not mutate GitHub or source.\n"
                + text,
            )
            self.turns[slot_id] = (turn, None)
            return {
                "steered": False,
                "session_id": slot["session_id"],
                "turn_id": turn.turn_id,
            }
        raise ValueError("unsupported action")

    def tick(self):
        self.handle_commands()
        self.harness.poll()
        if self.stopping:
            return
        self.disk_free_bytes = shutil.disk_usage(self.config.state_dir).free
        disk_space_blocked = (
            self.disk_free_bytes < self.config.minimum_free_gib * 1024**3
        )
        if disk_space_blocked != self.disk_space_blocked:
            if disk_space_blocked:
                LOG.warning("dispatch paused: insufficient disk space")
            else:
                LOG.info("dispatch resumed: sufficient disk space")
        self.disk_space_blocked = disk_space_blocked
        # Maintenance must not depend on Codex being available: reclaiming disk
        # may itself be necessary to start/recover the backend.
        try:
            if self.artifacts.due():
                self.artifacts.poll(
                    self.store.terminal_jobs(),
                    {
                        key
                        for turn, anchor in self.turns.values()
                        for key in turn_jobs(turn, anchor)
                    },
                )
        except (OSError, ValueError) as error:
            self.artifacts.status["errors"] = [str(error)]
            LOG.warning("scratch cleanup deferred: %s", error)
        if not self.backend or self.backend.dead:
            if self.backend:
                for turn, _ in self.turns.values():
                    turn.completed = True
                    turn.error = "Codex backend disconnected"
                for slot_id, (turn, key) in list(self.turns.items()):
                    self.finish(slot_id, turn, key)
                self.backend.close()
            if time.monotonic() < self.cooldown:
                return
            self.backend = self.backend_factory(self.config, self.events)
            try:
                self.models = []
                cursor = None
                while True:
                    page = self.backend.call("model/list", {"cursor": cursor})
                    self.models.extend(page.get("data", []))
                    cursor = page.get("nextCursor")
                    if not cursor:
                        break
                for slot in self.store.slots():
                    self.open_session(slot)
            except Exception:
                self.backend.close()
                raise
        if self.backend.dead:
            return
        for slot_id, (turn, key) in list(self.turns.items()):
            if turn.session_id:
                self.store.slot_update(slot_id, session_id=turn.session_id)
            members = [self.store.job(k) for k in turn_jobs(turn, key)]
            size = (turn.directory / "events.jsonl").stat().st_size
            role = self.store.db.execute(
                "SELECT role FROM slots WHERE id=?", (slot_id,)
            ).fetchone()[0]
            timeout = 120 if role == "classifier" else self.config.job_timeout_seconds
            if not turn.completed and any(
                job["state"] == "reviewing" and self.review_budget_expired(job)
                for job in members
            ):
                turn.error = turn.error or REVIEW_BUDGET_EXHAUSTED
            if (
                any(job["state"] == "canceling" for job in members)
                or turn.error
                or size > 64 * 1024 * 1024
                or time.monotonic() - turn.started > timeout
            ):
                turn.error = (
                    turn.error or "task canceled or execution/log limit exceeded"
                )
                turn.stop()
            self.finish(slot_id, turn, key)
        self.process_model_recoveries()
        if self.dispatch_control["paused"] or self.stopping:
            return
        if time.monotonic() >= self.next_scan:
            self.next_scan = time.monotonic() + self.config.poll_seconds
            self.scan()
        self.poll_discovery()
        self.worker.poll()
        for job in self.store.jobs(("publishing",)):
            if self.stopping:
                break
            if job["retry_at"] > time.time():
                continue
            try:
                self.publish(job)
            except Exception as error:
                self.store.update(
                    job["id"], error=str(error), retry_at=time.time() + 60
                )
                LOG.warning("publication blocked job=%s: %s", job["id"], error)
        for job in self.store.terminal_comments():
            try:
                self.github.patch_comment(
                    job,
                    job["state"],
                    job["error"] or "Task stopped without a review verdict.",
                )
                self.store.update(job["id"], comment_state=job["state"])
            except Exception as error:
                self.store.update(job["id"], retry_at=time.time() + 60)
                LOG.warning("terminal comment blocked job=%s: %s", job["id"], error)
        if self.disk_space_blocked:
            return
        for slot in self.store.slots():
            if self.backend.dead or self.stopping:
                break
            if slot["id"] in self.turns:
                continue
            if self.dispatch_control["paused"]:
                continue
            if slot["role"] == "classifier":
                if not slot["ready"]:
                    self.open_session(slot)
                else:
                    self.worker.dispatch_classifier(slot)
                continue
            if isinstance(self.backend, Nodes) and not self.backend.available(slot):
                self.store.slot_update(slot["id"], ready=0)
                self.open_session(slot)
                continue
            if not slot["ready"]:
                self.open_session(slot)
            else:
                job = self.store.claim(slot["id"], self.eligible)
                if job:
                    try:
                        self.batches.launch(slot, job)
                    except SourceChanged as error:
                        if job["kind"] == "work":
                            self.store.dispose_evidence(job, "superseded")
                        self.store.update(
                            job["id"],
                            state="superseded",
                            slot_id=None,
                            error=str(error),
                        )
                    except Exception as error:
                        if job["kind"] == "work":
                            # Worker admission/capability failures do not stall the review pool.
                            if isinstance(error, ValueError) and not isinstance(
                                error, OwnerWip
                            ):
                                self.worker.fail(job, error)
                            else:
                                self.worker.retry(job, error)
                            LOG.warning(
                                "worker dispatch blocked job=%s: %s", job["id"], error
                            )
                            continue
                        if (
                            self.store.job(job["id"])["attempts"]
                            - json.loads(job["data"]).get("review_recovery_base", 0)
                            > self.config.max_recoveries
                        ):
                            self.store.update(
                                job["id"],
                                state="failed",
                                slot_id=None,
                                error=str(error),
                            )
                            continue
                        # No model has started. Reconcile any ambiguous remote claim
                        # on the next dispatch before another write or model call.
                        self.store.update(
                            job["id"],
                            state="queued",
                            slot_id=slot["id"] if job["kind"] == "work" else None,
                            error=str(error),
                            retry_at=time.time() + 60,
                        )
                        LOG.warning(
                            "review dispatch blocked job=%s: %s", job["id"], error
                        )

    def models_for(self, slot):
        return (
            self.backend.models_for(slot, self.models)
            if isinstance(self.backend, Nodes)
            else self.models
        )

    def resolve_review_claim(self, args):
        """Requeue a legacy review only when an operator knows no POST was sent.

        A missing remote marker alone is not proof: a POST may have succeeded
        and its comment may have been deleted or be temporarily invisible.
        """
        job = self.store.job(args.get("job_id"))
        reason = args.get("reason")
        if not isinstance(reason, str) or not 10 <= len(reason.strip()) <= 500:
            raise ValueError("evidence reason must be 10..500 characters")
        if args.get("post_not_sent") is not True:
            raise ValueError(
                "explicit confirmation that the POST was not sent is required"
            )
        if not job or job["kind"] != "review" or job["state"] != "failed":
            raise ValueError("claim resolution requires a failed review")
        if args.get("head") != job["head"]:
            raise ValueError("confirm the exact frozen head")
        if (
            job["error"]
            != "ambiguous comment creation; remote marker absent; manual reconciliation required"
            or not job["claim_attempted"]
            or job["comment_id"] is not None
            or job["attempts"] != 0
            or job["result"] is not None
            or job["review_attempted"]
            or job["review_id"] is not None
            or job["review_event"] is not None
            or job["slot_id"] is not None
            or any(
                job["id"] in turn_jobs(turn, key) for turn, key in self.turns.values()
            )
        ):
            raise ValueError(
                "job has effects or activity outside initial claim recovery"
            )
        data = json.loads(job["data"])
        if data.get("paused") or data.get("manual_reconciliation"):
            raise ValueError("job has another operator or publication fence")
        pr = self.github.pr(job)
        if pr["state"] != "open" or pr["head"]["sha"] != job["head"]:
            raise SourceChanged("PR changed; cannot resume old review")
        if self.github.find_comment(job) is not None:
            raise ValueError(
                "matching remote claim exists; do not clear the write fence"
            )
        if self.github.find_review(job) is not None:
            raise ValueError(
                "matching remote review exists; do not clear the write fence"
            )
        history = data.setdefault("claim_resolutions", [])
        if not isinstance(history, list):
            raise ValueError("invalid claim resolution history")
        history.append(
            {
                "at": time.time(),
                "head": job["head"],
                "post_not_sent": True,
                "reason": reason.strip(),
            }
        )
        self.store.update(
            job["id"],
            state="queued",
            slot_id=None,
            claim_attempted=0,
            error=None,
            retry_at=0,
            data=json.dumps(data),
        )
        # Re-run normal eligibility, rather than force-admitting a stale policy
        # decision. Explicitly forced jobs retain their original force semantics.
        self.eligible.discard(job["id"])
        if json.loads(job["metadata"]).get("forced"):
            self.eligible.add(job["id"])
        self.next_scan = 0.0
        LOG.warning(
            "review claim resolved job=%s head=%s reason=%s",
            job["id"],
            job["head"],
            reason.strip(),
        )
        return self.command("job", {"job_id": job["id"]})

    def control_job(self, action, args):
        job = self.store.job(args.get("job_id"))
        if job is None:
            raise ValueError("unknown job")
        data = json.loads(job["data"])
        if "hint" in args:
            if action not in ("resume_job", "retry_job") or job["kind"] != "work":
                raise ValueError("hint requires a worker resume or retry")
            if not isinstance(args["hint"], str) or len(args["hint"]) > 8000:
                raise ValueError("hint must be text of at most 8000 characters")
        guidance = args.get("hint", data.get("operator_hint"))
        feedback = (
            job["error"]
            if job["kind"] == "work" and not data.get("paused")
            else data.get("coordinator_feedback")
        )
        current = next(
            (
                (slot, turn)
                for slot, (turn, key) in self.turns.items()
                if job["state"] in ("reviewing", "canceling")
                and job["id"] in turn_jobs(turn, key)
            ),
            None,
        )
        if current and current[1].completed is True:
            self.finish(current[0], current[1], job["id"])
            if current[0] in self.turns:
                raise ValueError("tool cleanup is unconfirmed; keep the task fence")
            job = self.store.job(job["id"])
            data = json.loads(job["data"])
            current = None
        if "hint" in args and job["state"] == "publishing":
            raise ValueError(
                "publishing has no model turn; reconcile or use a fresh-input task"
            )
        if "fresh_session" in args and type(args["fresh_session"]) is not bool:
            raise ValueError("fresh_session must be a boolean")
        if (
            job["kind"] == "review"
            and action in ("resume_job", "retry_job")
            and model_policy_rejection(job["error"] or "")
        ):
            raise ValueError("review was blocked by model safety policy")
        if args.get("fresh_session"):
            if (
                action != "retry_job"
                or job["kind"] != "review"
                or job["state"] != "failed"
                or current
                or args.get("from_input")
            ):
                raise ValueError("fresh_session requires a stopped failed review")
            if (
                job["result"]
                or job["review_attempted"]
                or job["review_id"]
                or job["review_event"]
                or data.get("manual_reconciliation")
            ):
                raise ValueError(
                    "saved or attempted publication requires reconciliation"
                )
            if job["claim_attempted"] and not job["comment_id"]:
                raise ValueError("uncertain comment creation requires reconciliation")
            pr = self.github.pr(job)
            if pr["state"] != "open" or pr["head"]["sha"] != job["head"]:
                raise SourceChanged("PR changed; cannot resume old review")
            if owner_wip(pr, self.config.reviewer) and not json.loads(
                job["metadata"]
            ).get("forced"):
                raise ValueError("owner-wip")
            if self.github.find_review(job) is not None:
                raise ValueError("remote review exists; reconcile before retry")
            target = self.python_sdk_target(pr, job, data)
            slot = next(
                (
                    s
                    for s in self.store.slots()
                    if s["role"] == "review"
                    and s["enabled"]
                    and (target is None or s["id"] == target["id"])
                    and s["id"] not in self.turns
                    and not self.store.db.execute(
                        "SELECT 1 FROM jobs WHERE slot_id=? AND state IN ('queued','reviewing','canceling','publishing')",
                        (s["id"],),
                    ).fetchone()
                ),
                None,
            )
            if slot is None:
                raise ValueError("no idle unreserved review slot")
            data.pop("review_deadline_at", None)
            data.update(
                paused=False,
                review_recovery_base=job["attempts"],
                fresh_session_retry={
                    "at": time.time(),
                    "slot": slot["id"],
                    "previous_session_id": slot["session_id"],
                    "generation": slot["generation"] + 1,
                },
            )
            self.store.fresh_review_retry(job["id"], slot["id"], data)
            self.node_session_retry.pop(slot["id"], None)
            self.eligible.add(job["id"])
            LOG.warning("fresh review retry job=%s slot=%s", job["id"], slot["id"])
            return self.command("job", {"job_id": job["id"]})
        if "from_input" in args and type(args["from_input"]) is not bool:
            raise ValueError("from_input must be a boolean")
        if args.get("from_input"):
            if (
                action != "retry_job"
                or job["kind"] != "work"
                or job["state"] != "failed"
            ):
                raise ValueError("from_input requires a failed worker task")
            if current or job["state"] == "canceling":
                raise ValueError("wait for native/tool cleanup before reentry")
            if self.store.db.execute(
                "SELECT 1 FROM effects WHERE job_id=? AND attempted=1", (job["id"],)
            ).fetchone():
                raise ValueError(
                    "remote effects exist; reconcile them before restarting from input"
                )
            self.worker.check_input(job)
            # Preserve an available owned source, including dirty edits. Legacy
            # failures may have released their clone without archiving it; an
            # explicit from-input retry never borrows another task's source.
            slot_id = data.get("worker_slot")
            if not data.get("workspace_archive") and slot_id is not None:
                path = self.workspace.worker_path(slot_id)
                owner = path.parent / "worker-owner.json"
                if owner.is_file() and path.exists():
                    identity = json.loads(owner.read_text())
                    if identity.get("job") == job["id"]:
                        if slot_id in self.turns:
                            raise ValueError("owned workspace is still in use")
                        data["workspace_archive"] = self.workspace.archive_worker(
                            slot_id, job
                        )
            if data.get("workspace_archive"):
                data["workspace_archive"] = self.workspace.retire_worker_archive(
                    job, data["workspace_archive"]
                )
            record = (
                self.job_dir(job) / f"reentry-{job['attempts']}-{time.time_ns()}.json"
            )
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps(data, indent=2))
            triage = data.get("triage", {})
            data = {
                "reentry_record": str(record),
                "recoveries": 0,
                "paused": False,
            }
            if triage.get("result", {}).get("accepted"):
                data["triage"] = triage
            if guidance:
                data["operator_hint"] = guidance
            if feedback:
                data["coordinator_feedback"] = feedback[:4000]
            self.store.update(
                job["id"],
                state="queued",
                slot_id=None,
                phase="design" if data.get("triage") else "triage",
                data=json.dumps(data),
                result=None,
                error=None,
                retry_at=0,
            )
            self.eligible.add(job["id"])
            LOG.warning(
                "job reentry from frozen input job=%s preserved=%s", job["id"], record
            )
            return self.command("job", {"job_id": job["id"]})
        if action == "rerun_job":
            if self.dispatch_control["paused"]:
                raise ValueError("service is draining; resume dispatch before rerun")
            final = data.get("final_review", {})
            approved = final.get("result", {})
            if (
                job["kind"] != "work"
                or not approved.get("accepted")
                or not approved.get("validation_complete")
                or not accepted_delivery_gate(final.get("model"), final.get("effort"))
            ):
                raise ValueError("rerun requires the accepted frozen delivery gate")
            run = args.get("run_id")
            permitted = {
                r
                for c in self.worker.causes(data["design"]["result"])
                for r in c["rerun_ids"]
            }
            if type(run) is not int or run not in permitted:
                raise ValueError("rerun is outside the approved frozen action plan")
            for cause in self.worker.causes(data["design"]["result"]):
                self.worker.cause_issue(job, cause)
            return self.worker.rerun(job, run)
        if action == "cleanup_job":
            if job["state"] == "done":
                return self.command("job", {"job_id": job["id"]})
            pending = self.store.db.execute(
                "SELECT 1 FROM effects WHERE job_id=? AND attempted=1 AND result IS NULL",
                (job["id"],),
            ).fetchone()
            if pending:
                raise ValueError(
                    "uncertain remote effects require reconciliation; cleanup cannot remove the target fence"
                )
            if current:
                raise ValueError(
                    "pause the running job and wait for cleanup acknowledgement first"
                )
            if (
                job["kind"] == "work"
                and data.get("worker_slot") is not None
                and job["state"] != "publishing"
                and not data.get("workspace_archive")
            ):
                slot_id = data["worker_slot"]
                if slot_id in self.turns:
                    raise ValueError(
                        "workspace slot is in use; refusing another live session's cleanup"
                    )
                data["workspace_archive"] = self.workspace.archive_worker(slot_id, job)
            if data.get("publication_ref"):
                self.workspace.verify_publication(
                    job, data["publication_ref"], data["candidate"]
                )
                self.workspace.publication_git(
                    "update-ref", "-d", data["publication_ref"], data["candidate"]
                )
                data.pop("publication_ref")
            data.update(paused=True)
            self.store.update(
                job["id"],
                state="superseded",
                slot_id=None,
                data=json.dumps(data),
                error="operator cleanup; artifacts preserved",
            )
        elif action == "pause_job":
            if job["state"] in ("done", "failed", "superseded"):
                raise ValueError("terminal job cannot be paused")
            data["paused"] = True
            if current:
                self.store.update(
                    job["id"],
                    state="canceling",
                    data=json.dumps(data),
                    error="operator pause requested; waiting for tool cleanup",
                )
                current[1].stop()
            else:
                if (
                    job["kind"] == "work"
                    and job["slot_id"] is not None
                    and data.get("worker_slot") is not None
                    and job["state"] != "publishing"
                ):
                    data["workspace_archive"] = self.workspace.archive_worker(
                        job["slot_id"], job
                    )
                self.store.update(
                    job["id"],
                    data=json.dumps(data),
                    slot_id=job["slot_id"] if job["state"] == "publishing" else None,
                    error="paused by operator",
                )
                if job["state"] == "publishing" and job["kind"] == "work":
                    self.worker.publish(self.store.job(job["id"]))
        else:
            if current or job["state"] == "canceling":
                raise ValueError(
                    "wait for the active turn/tool cleanup acknowledgement"
                )
            if job["state"] in ("done", "superseded"):
                raise ValueError("completed or newer-head job cannot be replayed")
            if job["kind"] == "work":
                self.worker.check_input(
                    job, allow_delivered=job["state"] == "publishing"
                )
            else:
                pr = self.github.pr(job)
                if pr["state"] != "open" or pr["head"]["sha"] != job["head"]:
                    raise SourceChanged("PR changed; cannot resume old review")
            if data.get("workspace_archive"):
                free = next(
                    (
                        s
                        for s in sorted(
                            self.store.slots(),
                            key=lambda s: s["id"] != data.get("worker_slot"),
                        )
                        if s["role"] == "worker"
                        and s["enabled"]
                        and s["ready"]
                        and s["id"] not in self.turns
                        and not self.store.db.execute(
                            "SELECT 1 FROM jobs WHERE slot_id=? AND state IN ('queued','reviewing','canceling','publishing') AND id<>?",
                            (s["id"], job["id"]),
                        ).fetchone()
                    ),
                    None,
                )
                if free is not None:
                    # Reserve before mutation; a crash cannot reassign this clone.
                    self.store.update(job["id"], state="queued", slot_id=free["id"])
                    self.workspace.restore_worker(
                        free["id"], job, data["workspace_archive"]
                    )
                    data["worker_slot"] = free["id"]
                    data.pop("workspace_archive")
                else:
                    # Admission does not require free capacity. Keep the archive
                    # until the ordinary claim/launch path acquires a slot.
                    self.store.update(job["id"], state="queued", slot_id=None)
            elif (
                job["kind"] == "work"
                and job["state"] == "failed"
                and data.get("before")
            ):
                raise ValueError(
                    "failed workspace needs explicit preservation/cleanup before resume"
                )
            # A stopped, unpublished review can receive a new execution budget.
            # Publication recovery and uncertain claims keep their existing fences.
            renew_review = (
                job["kind"] == "review"
                and (
                    (action == "retry_job" and job["state"] == "failed")
                    or (
                        action == "resume_job"
                        and job["state"] == "queued"
                        and data.get("paused")
                    )
                )
                and not job["result"]
                and not job["review_attempted"]
                and not job["review_id"]
                and not job["review_event"]
                and not data.get("manual_reconciliation")
                and (not job["claim_attempted"] or job["comment_id"])
            )
            if renew_review:
                data.pop("review_deadline_at", None)
                data["review_recovery_base"] = job["attempts"]
            data.update(paused=False, recoveries=0)
            if guidance:
                data["operator_hint"] = guidance
            else:
                data.pop("operator_hint", None)
            if feedback:
                data["coordinator_feedback"] = feedback[:4000]
            data.pop("reentry_attempts_base", None)
            data.pop("manual_reconciliation", None)
            data.pop("publication_next_at", None)
            data.pop("publication_failures", None)
            for key in ("recovery_wait", "correction_progress", "correction_stalls"):
                data.pop(key, None)
            self.store.update(
                job["id"],
                state="publishing" if job["state"] == "publishing" else "queued",
                data=json.dumps(data),
                error=None,
                retry_at=0,
                **({"slot_id": None} if renew_review else {}),
            )
            if (
                job["state"] == "publishing"
                and job["kind"] == "work"
                and not self.dispatch_control["paused"]
            ):
                self.worker.publish(self.store.job(job["id"]))
            else:
                self.eligible.add(job["id"])
        LOG.warning(
            "job control action=%s job=%s pr=%s head=%s",
            action,
            job["id"],
            job["pr"],
            job["head"],
        )
        return self.command("job", {"job_id": job["id"]})

    def native_available(self, slot):
        return bool(
            self.backend
            and not self.backend.dead
            and (not isinstance(self.backend, Nodes) or self.backend.available(slot))
        )

    def run(self):
        def stop(signum, frame):
            LOG.warning(
                "shutdown requested signal=%s pid=%s dispatch_control=%s",
                signal.Signals(signum).name,
                os.getpid(),
                self.dispatch_control,
            )
            self.stopping = True

        previous = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            self.recover()
            from .api import API

            api = API(self)
            self.refresh_status()
            api.start()
            while not self.stopping:
                try:
                    self.tick()
                except Exception as error:
                    self.last_error = str(error)[:2000]
                    LOG.exception("service iteration failed; no unchecked dispatch")
                    self.cooldown = time.monotonic() + 60
                self.refresh_status()
                time.sleep(0.2)
        finally:
            if "api" in locals():
                api.close()
            self.close()
            for s, handler in previous.items():
                signal.signal(s, handler)

    def close(self):
        if self.lock.closed:
            return
        self.stopping = True
        self.model_recoveries.clear()
        while not self.commands.empty():
            _, _, future = self.commands.get_nowait()
            if not future.done():
                future.set_exception(
                    RuntimeError("service stopped before command execution")
                )
        with self.events.condition:
            self.events.condition.notify_all()
        try:
            for turn, _ in list(self.turns.values()):
                try:
                    turn.stop()
                except Exception:
                    LOG.exception("turn stop failed; retaining ownership for recovery")
            for owned in (self.worker, self.discovery, self.backend):
                if owned:
                    try:
                        owned.close()
                    except Exception:
                        LOG.exception(
                            "owned process cleanup failed; retaining recovery record"
                        )
        finally:
            self.artifacts.close()
            self.store.close()
            self.lock.close()
