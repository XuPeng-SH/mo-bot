---
name: mo-bot-service
description: "Install, configure and operate the mo-bot reusable Codex PR review service: inspect queue and sessions, force enqueue a PR, chat with a session, change its model, or diagnose recovery. Use for mo-bot service operations, not standalone PR reviews."
---

# mo-bot service

## Install or configure a new machine

Use the checkout's `python3 scripts/install.py`, or `mo-bot install` after a pip installation. Both use the same installer and install the operator, review and worker skills into Codex and Claude by default. Select `--agent codex`/`--agent claude` or `--skill-dir PATH` when requested. Keep a source-install checkout in place; installed skills link to it. Reload agent skill discovery after installation.

Require Linux, Python 3.11+, Git, gh and Codex CLI with app-server support. Ask the user for the GitHub repository and source checkout if they are unavailable. Use `mo-bot init --repository OWNER/REPO --source-dir PATH`; it uses the authenticated gh user unless `--reviewer LOGIN` is supplied, and never overwrites an existing config. Enable delivery with `--worker-sessions COUNT` when requested. No external review-queue or issue-to-pr skill is needed; existing explicit overrides remain supported.

Run `mo-bot doctor` (or `--config PATH`) to check config, source, gh/Codex login, packaged skills and free disk before starting. Report failed checks accurately. Login needs the user's own account; do not copy credentials from another machine or claim a login check proves a real model turn works. Use `mo-bot serve` for foreground execution. For an authorized user service, `mo-bot install --systemd --start` performs preflight and installs/starts the optional systemd unit. Default installation does not start or restart running jobs.

Repeat installation for updates; conflicts with foreign/modified paths are reported rather than overwritten. `mo-bot uninstall` removes only recorded unchanged installer files, stops an owned user unit, and preserves config/state/history. Pip-installed code must be removed with pip separately. Use the existing drain/restart/resume procedure below for upgrades of running services.

Use the installed `mo-botctl` client from any working directory; it reads the API bearer token locally without printing it:

```bash
mo-botctl status
mo-botctl sessions
mo-botctl jobs
mo-botctl models
mo-botctl nodes
```

Default config is `~/.config/mo-bot/config.toml`. Override with `--config PATH` before the operation. Read [the API contract](references/api.md) for endpoints, SSE/history semantics and remote access. The service is `systemctl --user status mo-bot.service`; logs are `journalctl --user -u mo-bot.service`.

## Review policy

Configured-owner PRs with `do-not-merge/wip` are excluded from automatic review
and repair. Explicit review enqueue overrides review policy filters, including
WIP, draft, exclusion, CI and already-reviewed admission, through launch and
publication. Repair retains its WIP restriction. Automatic tasks wait with their
source/assessment retained; label removal allows normal admission again.
Already-attempted publication is reconciled even if the PR becomes draft or WIP;
it is never reposted blindly. Operator-paused tasks still need explicit resume.

`[review.author_review_delays]` maps case-insensitive GitHub author logins to
minutes to wait after the PR head commit. The table is reloaded during discovery
and immediately before dispatch, so adding, changing or removing an entry takes
effect without restarting the service. Missing exact-head commit evidence blocks
automatic review until it is available. Explicit force enqueue bypasses this
delay along with other review admission filters.

`[review.python_sdk]` optionally routes PRs touching configured `path_prefixes`
to the configured review `slot`. That slot is pinned to `gpt-6.1-sol/xhigh`;
the service verifies the complete PR file list and rechecks head/base before
creating a review claim. If GitHub truncates a very large file list, it routes
conservatively through that slot. Example: `slot = 1` and
`path_prefixes = ["clients/python/"]`.

Review commentary and assessment reports are written in English, as required by the repository review/worker skills. Existing published assessments are not rewritten solely to change language.

The repository's [mo-bot-review skill](../mo-bot-review/SKILL.md) owns reviewer prompt guidance and the decision/publication contract. The coordinator reads it for every new assigned review and snapshots the prompt for recovery. Edit that skill to change review guidance; do not maintain a parallel prompt in this operator skill. `scripts/install.py` installs both repository skills into agent discovery paths.

Each review fetches the exact upstream target branch and freezes its tip along
with the PR HEAD. The target commit supplies the repository review entry and its
references. The PR HEAD supplies source and tests, and the diff starts at the
merge-base of the two commits. The saved prompt and `evidence.json.review_base`
identify the selected policy. The repository owns engineering rules.
mo-bot-review owns the external-review procedure. Inspect the saved prompt and
execution history when checking which rules ran.

Full reviews return `request_changes` or `approve`. An automatic same-head discussion follow-up with a verified prior review may return `unchanged` after assessing the new context; the coordinator retains that assessment and updates the status without posting a duplicate formal review. Forced reviews always run the full review. Actionable defects and demonstrated unmet required validation contracts map to `REQUEST_CHANGES`; supported approvals map to `APPROVE`. Historical `needs_validation` assessments remain readable and map to `COMMENT`. Own PRs without an authenticated, marked bot review on the current head are admitted without waiting for CI; draft/exclusion/mergeability gates still apply. Reviews on older heads do not suppress a new commit. Own PRs receive `COMMENT` regardless of assessment because GitHub prevents self-approval and self-requested changes. A completed failed check/status admits repair while sibling checks/workflows are running, subject to the existing target fence and evidence deduplication. A completed legacy comment-only job is not replayed. Each new result produces at most one marked formal review plus its existing status comment.

Automatic discovery skips `merge-only-reviewed` heads when an authenticated,
marked earlier bot review is followed solely by clean merges from the PR target branch.
Git recomputes each merge tree; conflict resolutions, extra edits, other feature
commits, or missing proof retain normal review admission. The admission entry
retains `reviewed_head`; this is not a published review or validation of the new
SHA. Explicit force enqueue bypasses this rule, including an unclaimed task
previously superseded solely for `merge-only-reviewed`.

## Review status and history

`[review] batch_size=2` lets each local reviewer combine two already-admitted
ordinary PRs in one native turn. Default is 1. There is no wait to fill a batch;
forced reviews, discussion follow-ups, retries and SSH turns remain individual.
`batch_max_patch_bytes` (default 120000 per PR) keeps large patches separate.
Each job retains its own source/head/evidence and publication fences. A valid
per-member checkpoint may publish while its sibling continues. Interrupted or
invalid unfinished members retry individually; completed siblings are retained.
Session `job_ids` lists all members; `job_id` remains the original anchor for
older clients. Slot interrupt affects unfinished members; job pause targets the
named member and checkpoints/requeues its unfinished sibling after tool cleanup.
Model switching retains completed results and queues unfinished members under
the new selection. Drain before changing runtime configuration or rolling back.

`token-usage.json` in the native turn directory records usage notifications.
For a batch, find that shared directory in `job.data.review_batch.directory`;
count the shared turn once, never once per member. `turn_tokens` is a difference
from an observed previous thread total; it is null when no baseline is available
or counters reset. `thread_total` is cumulative and is not this job's token cost.
Session `token_usage` exposes the same live data. Missing usage is not zero.

The complete assessment appears in the formal review. Its status comment links
to that review instead of repeating the report. Initial comment-only repair
admission asks the existing semantic session about those comments alone;
informational notices do not warrant work merely because CI is pending. An
accepted bot push preserves handled PR feedback from its frozen input across
successive repairs, while older CI results remain scoped to their head.

Each new turn receives shared `check-run` and `test-exec` launchers in its
diagnostic directory. Isolation preflight checks private `/tmp` identity and
writes plus loopback before test compilation. Tests bind only a dedicated
runtime leaf; task caches remain shared across phases. Timeout/cancellation
reaps the invocation's process group, and scratch follows existing task GC.
Setup failures retain source/evidence and are distinct from product-test
failures. Use the normal task continuation controls after environment recovery.
`check-run` stores command, source fingerprint, timing and exit receipts in the
turn's `checks/` directory. Correlate those and retained logs with claimed UT,
race and static checks; do not judge execution from artifact filenames alone.

`status.scratch_cleanup` reports automatic task scratch reclamation and errors.
`status.disk_space` reports free bytes, the configured threshold, and whether
new dispatch is blocked. The service emits a disk alert while below the threshold
and resumes dispatch when enough space is available. Terminal task `tmp` and Go
`cache` are detached only after live-turn and process/bind-mount checks, then
removed in the background. A verified read-only propagation of the host mount at
the same path is treated as inherited visibility; explicit task references and
other binds remain protected. Failures retry every minute and after restart,
including while dispatch is drained. Source, task logs/results/evidence, SQLite
and reusable session history are retained. Keep needed validation logs outside
scratch; failed-task reentry rebuilds caches.

For “在 review 什么 / 进展 / 之前 review 了哪些 / 结果”, use `mo-botctl status` and `mo-botctl jobs` first. These return compact summaries; use `mo-botctl job JOB_ID` for full immutable evidence, data and assessment. Map each session's `job_id` to job `target_type/target_number/kind/phase/head/state`;
`state=reviewing` means an executing task, including issue work; only
`kind=review` is a PR review. report selected versus active model. `updated_at` is snapshot freshness, not proof that tools are advancing.

To ask a RUNNING session directly, use `mo-botctl progress SLOT`. This steers the current turn to report evidence, work remaining and blockers as commentary, then continue review. It does not cancel the turn or create an idle conversation; a stale turn ID is rejected. Read the actual reply via history/events: the steer acknowledgement alone is not a progress report.

For detail, use `mo-botctl history SLOT` for native conversation and `mo-botctl events` for current output. Distinguish facts already established from planned work, running checks and missing evidence; do not invent progress percentages. History spans multiple PRs because sessions are reused: bind observations to exact current job/head and turn ID.

For completed jobs, report `result.assessment.decision`, summary/findings, actual validation and limitations from the full job detail, plus `comment_id`, `review_id` and `review_event`. `publishing` has a saved result awaiting publication; `done` is published, while failed/superseded are not successful reviews. Expose errors for failed tasks. The summary API lists the latest 200 jobs plus active/affine jobs; disclose that limit instead of claiming an exhaustive history. `queued` is not proof of admission: inspect `dispatchable` and `wait_reason`, and the discovery success timestamp/error. Before execution, CI/mergeability waits retain the queued job; an automatic same-head task already decisively reviewed becomes `superseded` with reason `already-reviewed`. A failed/incomplete discovery never implies PR closure. Status operations are read-only and do not authorize enqueue, interruption, model changes or review publication.

## Requested operations

- Enqueue: `mo-botctl enqueue PR_NUMBER`. This is force admission: it bypasses CI/draft/author/exclusion/WIP/already-reviewed filters and can start a review and publish a status comment and a formal GitHub review under the review policy. Execute when requested; a status request does not authorize enqueue. Same PR/head with unchanged discussion reuses the existing job and promotes active automatic jobs to forced admission. New or edited substantive human discussion after a completed review creates a separately marked contextual review round, retaining prior results and per-round write fences. Completed publications and uncertain writes are never replayed. Automatic discovery also admits such discussion updates subject to normal policy gates.
- Fresh review retry: `mo-botctl retry JOB_ID --fresh-session` retries a failed, unpublished review on its unchanged open PR head using a new native thread in an idle enabled review slot. It retains job/comment identity and lifetime attempts, renews the bounded recovery allowance, and reserves that slot for the task. Saved assessments, attempted/uncertain publication, existing remote reviews and live/reserved slots are refused. Check the new session ID and actual turn; admission alone does not prove model authentication works.
- Converse: `mo-botctl chat SLOT 'message'`. Idle chat occupies the slot; active chat steers its existing turn. Inspect job/head first to target the intended review. `events` streams live output; `history SLOT` retrieves the latest 20 native items; use `history SLOT --cursor CURSOR` with the returned `nextCursor` for older items.
- Select model: inspect `models`, then `mo-botctl model SLOT MODEL --effort xhigh`. Change preserves thread/history and job/comment identity. A busy turn is interrupted and the same task continues via a native turn/start with the new model; idle switching starts a brief confirmation turn. Success means the native turn was started, not merely a database setting. In-flight requests are interrupted rather than hot-swapped.
- Interrupt: `mo-botctl interrupt SLOT` only when requested. It cancels that turn and supersedes its current review task; it is not a transparent session recovery action.

## Recovery invariants

SQLite is the workflow authority; Codex owns native thread history. Healthy IDs are resumed; missing/corrupt threads are replaced in their existing slot, retaining job/comment identity and bounded attempts. Do not delete the database, change service ID or remove GitHub markers to force recovery: this can destroy duplicate protection. Do not launch two deployments with the same service identity and separate databases.

A failed/ambiguous initial comment POST is deliberately fenced. Inspect the job error and authenticated-author marker on the PR before proposing manual reconciliation; do not blindly retry writes or force another review. `publishing` means a saved assessment awaits formal review/status-comment publication; GitHub outages must not trigger a fresh model review. An old head is superseded, never treated as a review of the current commit. Formal review POSTs are fenced before submission. After an uncertain response, reconcile the authenticated exact-head review marker; an absent, duplicated, dismissed or mismatched marker requires manual reconciliation, never a blind second POST. Inspect both review and comment identities before proposing recovery.

For a legacy failed review claim, `resolve-review-claim JOB_ID --head FULL_SHA --post-not-sent --reason 'evidence'` requeues the same task only if independent evidence proves the POST was never sent. Absence of a marker is not proof: a previously created comment may have been deleted or temporarily hidden. The command validates the current head and authenticated remote markers, records the explanation, and returns the job to normal admission; it can lead to GitHub comments and a review. Use it only when the operator has requested that recovery. The command cannot resolve truly ambiguous POSTs or worker claims.

Use `updated_at`, queue counts and backend/session state to distinguish stale status, eligibility wait, model failure and actual execution. SSE is bounded and emits gaps: reload the paginated native history when events are missing. Do not describe green CI or an idle session as proof of a successful review. Report exact job/head, session/model, validation evidence and limits.

New same-head feedback joins the existing unattempted worker task as pending evidence, without changing a live turn's input. At a checkpoint, the existing harness may dismiss informational comments with a retained rationale; failed CI and formal reviews cannot be dismissed. Relevant feedback reopens the necessary design/review gate on the preserved source/candidate. Model failure, stale advice or timeout never discards feedback or creates a replacement task; conservative worker continuation remains available. Inspect `data.pending_evidence_count` and the full job's `pending_input`. A changed head still supersedes the old task, and a previously attempted effect keeps its reconciliation fence.

If `mo-botctl` is missing from PATH, try `~/.local/bin/mo-botctl`. If neither exists, report installation missing; do not guess a running service or silently start a replacement daemon. The source installer is `python3 scripts/install.py`; packaged installs use `mo-bot install`.

## Exceptional coordination and task intent

The existing local `classifier` slot shares its reusable `gpt-6-luna/xhigh` session between issue grouping and harness advice; it is not another worker or approval authority. Normal worker phases do not call it. Blocked checkpoints, repeated execution/protocol errors and five minutes without native activity may request advice. Silence alone never authorizes interruption; an inactivity decision is rate limited to ten minutes per task. Requests bind job/head/phase/attempt/native turn, expire after three minutes and survive restart. Queued tasks await a pending decision only until that deadline. Timeout, unavailable model, disabled pool or invalid advice releases that wait and preserves diagnostics and original guidance. Repeated execution failures retain source and use backoff rather than exhausting a lifetime task budget; ownership/cleanup/write uncertainty remains fenced.

Use `mo-botctl guide JOB_ID 'continue the missing validation / revise the invalid plan / pause …'` for task-level natural-language guidance. `POST /api/jobs/JOB_ID/guide` accepts `{"text":"…"}`. It applies to queued, running or failed worker tasks, never publishing/terminal completed tasks or attempted remote effects. Existing `chat SLOT`, `pause`, `resume`, `retry --hint` remain direct controls; prefer them for an urgent deterministic operation or when the semantic model is unavailable.

Harness may steer the exact active turn, suggest concrete continuation, return an invalidated plan to the mandatory read-only gpt-6.1-terra/max design gate, ask for missing input, or route explicit operator pause/resume through existing controls. Its `wait` action identifies an unavailable external prerequisite and a readiness check. At a preserved, unleased checkpoint it uses the existing queued state and durable retry deadline (5 minutes to 1 hour), retaining source/evidence and releasing model capacity. Active work must checkpoint before waiting. `data.recovery_wait`, `wait_reason`, `next_retry_at` and alerts expose the prerequisite. New feedback, operator `guide`/resume/retry, or deadline expiry can resume the same task; a dependency wait is not an operator pause or permanent failure. Recover supported local setup before using wait. Automatic advice cannot pause; no recommendation approves, publishes, reruns CI or changes a frozen target. Low-confidence advice asks instead of acting. Blocked questions receive a bounded wait; active workers can continue independent work without assuming an answer. Check `job.data.harness_request` and `harness_result` for IDs, reason, deadline, action, explanation and execution status, also exposed in status summaries and `harness/result` events. An acknowledgement only queues advice; it is not proof that an action ran. Uncertain steering acknowledgements are reported without replaying the message.

Independent environment/flaky failures do not create GitHub issues by default (`worker.cause_issues=false`). This includes transient size-label GitHub API socket resets and proven flaky TLS/network failures. Keep logs, concrete control evidence, PR/task explanation and bounded approved reruns. An existing attempted cause-issue write still needs reconciliation; disabling new writes never drops an uncertainty fence. Do not enable cause-issue publication unless the operator explicitly requests it.

## Delivery pool

Operate the shared worker queue using `mo-botctl repair PR [--hint TEXT]` (explicit open, non-draft PR assignment) and `mo-botctl issue NUMBER` (explicit issue assignment). The service
also admits configured-owner issues assigned to them with `bot-ready`; one
optional local classifier uses pinned `gpt-6-luna/xhigh` and groups only clear
same-root-cause matches into a compatible, early task (maximum three issues).
Uncertain matches and classifier/model failures remain separate issue jobs.
Automatic PR discovery stays limited to the configured owner. Explicit assignments freeze operator authority and initial guidance in SQLite; workers execute that scope without requiring PR authorship. For another author's PR, the scheduler retains the original source identity and uses the operator's owned upstream fork for delivery, opening a marked repair PR against the original author's source branch. The original upstream PR number remains the task target. Saved unattempted reviews do not block repair execution; active review turns and uncertain review writes retain their fences. Inspect role, phase, error and native session in jobs/sessions.
`[worker] sessions` controls delivery capacity; its default model is
gpt-6.1-sol/low. Worker assignments live in repo-owned mo-bot-worker; the bundled
issue-to-pr workflow owns shared requirements and mandatory gpt-6.1-terra/max design/final
gates. Do not bypass default-ref guards
or retry uncertain GitHub writes manually.

## SSH session nodes

Inspect `nodes` and each session's `node` before diagnosing remote execution.
`GET /api/nodes` shows transport, endpoint, connectivity/cleanup errors and each
remote account's model catalog; `/api/models` is the local catalog. History,
progress, chat and model commands use the global slot ID and route to its original
host. Worker mandatory design/final gpt-6.1-terra/max gates remain in force.

Only Codex runs remotely. Queue/SQLite/source/tests/Git/GitHub and API stay local;
remote tools use `host_exec` back to the coordinator sandbox. Do not install a
second coordinator/database or copy credentials. Nodes need verified known_hosts,
noninteractive SSH, Python 3 and compatible signed-in Codex. Explicit proxy-only
`[node.env]` may be needed. Repo config.example.toml documents node/slot bindings.

`recovering` means a connection/resume wait, not a failed review. `fenced` means
tool cleanup is unconfirmed: retain leases/artifacts and inspect the exact error.
Do not delete ownership records or start a duplicate service. Nodes retry with
backoff; one remote outage does not restart other sessions. Changing endpoints
refuses active/affine slots and replaces idle identity. Restart is required for
transport configuration changes.

A review's `job_timeout_seconds` budget starts with its first model turn. It
covers automatic retries, backoff and model switches. Expiry stops unfinished
review work through the existing cleanup path. Saved publication results keep
their existing retry path. An explicit retry of a stopped unpublished review
can renew its budget. Use `--fresh-session` when the old conversation also needs
replacement. Model safety rejections terminate the review and do not trigger
model fallback.

## Blocked tasks and controlled recovery

Use `mo-botctl alerts` for repair-admission budget/discovery failures, publication failures, manual reconciliation and native
inactivity over five minutes; inactivity alone does not prove a model is hung.
`status.worker_discovery_exclusions` lists known PR policy restrictions, including
unapproved source repositories and default branch destinations. These are normal
exclusions, not discovery outages or alerts. They are refreshed on subsequent
scans; removing a restriction permits normal admission without a manual retry.
Authentication, unavailable repository evidence and transport failures remain
in `worker_discovery_errors`. Explicit repair retains the same restrictions.
Jobs expose the error and next retry time. Publication releases model slots after
preserving reviewed commits in private coordinator Git refs; target/write fences
remain. A GitHub outage must not consume another model review.

Missing final validation continues in final_review with the accepted design retained. Only source/design findings or an explicit replan reopen earlier phases. Retry pacing uses source, frozen input and successful execution receipts rather than the wording of limitations; repeating the same check does not reset a stalled task.
Completed review publication is independent of CI, mergeability and discovery
admission. Those filters select new model work; they must not withhold a saved
assessment. Publication still checks the open head, frozen discussion/issue
inputs, operator pause, owner WIP and write ownership. Transport retries retain
the saved assessment without another model turn.
Waiting for an active task on the same PR uses the existing PR fence: it clears
obsolete pre-write transport errors once, does not rewrite a minute retry timer,
and proceeds when the fence clears. Uncertain attempted writes retain their
reconciliation fence and errors. External dependency waits appear as
`job_waiting` alerts; after the deadline, `wait_reason` identifies a queued
readiness recheck even while model capacity is occupied. Unchanged progress
uses the existing exponential wait (five minutes up to one hour), without a
second retry state machine. New evidence and operator guidance can wake it early.
A structured merge dependency names a PR in the assigned repository. The
scheduler reads its state/head at the existing wait deadline. Unchanged or failed
reads preserve the checkpoint, release capacity and back off without a worker
model turn. A changed head, merge or closure wakes the same task for reassessment;
none is approval or permission to rewrite source identity. Other prerequisites
still require the worker's bounded readiness check. Existing open fixes must be
evaluated as alternative solutions, not assumed to revoke issue authorization.
External-wait reentry checks actual readiness once, then returns a checkpoint if
still blocked. The scheduler owns the waiting interval; model turns should not
sleep or repeat previously passing checks to simulate progress.

Task controls use exact durable job IDs:

```bash
mo-botctl pause JOB_ID
mo-botctl resume JOB_ID
mo-botctl retry JOB_ID
mo-botctl cleanup JOB_ID
mo-botctl rerun JOB_ID --run-id RUN_ID
```

For a running turn, `mo-botctl chat SLOT 'guidance'` steers it immediately. For a stopped worker, use `mo-botctl retry JOB_ID --hint 'guidance'` or `resume JOB_ID --hint 'guidance'`. The latest hint stays with that durable task, appears in subsequent worker prompts and never carries into other jobs sharing the slot; an empty hint clears it. The coordinator also includes its previous rejection reason in the next worker prompt. Hints do not change the frozen target or bypass publication/write fences. Publishing has no model turn: reconcile uncertain effects or allow fresh-input work to replace a safely unpublished stale assessment.

Pause interrupts the turn, waits for tool cleanup, archives owned worker source
including uncommitted edits/rebase metadata, then releases the slot. Resume restores
the checkpoint in a free slot. Failed source without a preserved owned checkpoint
cannot be blindly restored. Publication retry reconciles the existing outbox;
it does not repeat the model task. Cleanup cancels a stopped task and frees its
lease/ref, retaining diagnostics/source evidence. It refuses uncertain remote
effects; reconcile first. Completed/superseded tasks cannot be replayed. Ordinary `retry` restores a preserved failed source and retains the current phase. If an older failure lacks a recoverable source checkpoint, explicitly use `mo-botctl retry JOB_ID --from-input`: it retains prior diagnostics/source archives, restarts the same job/comment at design (or triage) on the frozen input, and invalidates subsequent implementation/validation. It refuses attempted remote effects and live tools. Explicit retries reset interruption recovery counts while preserving lifetime attempt numbers. Incomplete worker assessments do not terminate delivery: blocked triage advances to the design gate, while blocked design/implementation continues its current phase with retained gaps and source. Unknown causes remain unapproved; missing validation must be investigated or executed, never treated as a pass. Worker correction and lifetime turn counts do not terminate delivery. An identical incomplete assessment for the same phase, source and gaps enters exponential backoff (one minute to one hour), preserves source, releases its model slot and reports an alert; the normal queue restores it when capacity is available. A changed candidate or rejection resets backoff. Explicit resume/retry can queue preserved source even when all worker slots are busy. Automatic admission remains bounded. An explicit `repair PR` can reconsider input after the automatic admission budget is exhausted and reuses an already active matching task. Rerun
requires the actual frozen delivery gate, approved run ID, verified causal evidence,
current head/latest attempt and budget; repeated requests reconcile the same effect.

Before deployment, `mo-botctl drain --reason 'deployment …'` freezes new turns and
publication attempts. Existing turns settle into durable checkpoints. Wait for
`status.dispatch_control.drained=true`, restart, inspect sessions/jobs, then
`mo-botctl resume-service --reason 'deployment verified'`. Drain survives restart.
Session interrupt retains its cancel/supersede contract; use job pause for resume.
Signals and control reasons are logged. Status is a snapshot: check updated_at and
use history/progress before interrupting work on an inactivity alert alone.


## Online pool resizing

Use `mo-botctl pools` and `mo-botctl resize review COUNT` / `mo-botctl resize worker COUNT`
when requested (integer 0..8). This sets pool capacity, not a delta. SQLite saves
counts across restart, taking precedence over TOML defaults. Enlargement creates
or reactivates stable slots; confirm native readiness via sessions. Shrink stops
new tasks on higher pool indices and allows assigned work to drain without
interruption. Disabled slots remain visible and retain native identity/history,
source and model/node selection. No deletion or forced task cancellation.
Report enabled capacity separately from draining work; temporary active work can
exceed the new enabled capacity. Reenable before idle chat/model changes; active
progress/steering remains available. Global deployment drain still blocks launches.

## Discussion-aware review rounds

All PR issue comments, inline review comments/replies and formal review bodies are
paginated into frozen evidence with a chronological discussion_index. Automated
notices and authenticated marked mo-bot output remain visible but cannot trigger
review loops. New/edited substantive human discussion can reopen the same head;
unchanged snapshots coalesce. An unattempted assessment whose discussion changed
before publication is retained as superseded and a fresh context round is queued.
Each round has its own job ID/markers and at most one formal review. Existing
uncertain writes must be reconciled before another round is admitted.

Frozen evidence includes up to 32 issue references from official closing links,
PR prose and human discussion; unavailable or omitted context is marked. Before
publication, changes to the PR body or linked issues supersede the saved result.
Issue-only changes after publication do not automatically schedule a new review.
