# Workflow and mobile use

[简体中文](EXPERIENCE.md) | **English**

## Prepare the practice repository

On the machine running Adaptive RSI, open a terminal and make sure Git and Python 3.9 or later are available. Run the commands below to create a separate Git repository with one passing test in a temporary directory.

```sh
rsi_practice_dir=$(mktemp -d "${TMPDIR:-/tmp}/adaptive-rsi-first-run.XXXXXX")
cd "$rsi_practice_dir"
git init
cat > greet.py <<'PY'
def greet(name):
    return f"Hello, {name}!"
PY
cat > test_greet.py <<'PY'
import unittest

from greet import greet


class GreetTest(unittest.TestCase):
    def test_name(self):
        self.assertEqual(greet("Ada"), "Hello, Ada!")
PY
python3 -B -m unittest discover
git add greet.py test_greet.py
git -c user.name="RSI Practice" -c user.email="practice@example.invalid" commit -m "Add greeting baseline"
pwd
```

Copy the absolute path printed by `pwd`. Keep the repository in place and return to [Run your first candidate](README.en.md#run-your-first-candidate).

## Install on your phone

Choose **Install on phone** in the console sidebar and open the actual installation link. Alternatively, append `/install` to your HTTPS console origin. The installation page contains no login credential and can be saved. Use login links containing `?token=` only on your own devices.

- Android: open the page in Chrome, tap Install, or use Install app in the browser menu.
- iPhone / iPad: open it in Safari, then Share → Add to Home Screen. Opening from the home screen may require logging in again.
- This is a browser-installed PWA without an APK or App Store package. Execution remains on the computer or server; the phone provides monitoring and controls.

Your phone cannot reach your computer's `127.0.0.1`. Configure a reachable HTTPS origin using [Server deployment](SERVER.en.md), sign in on your phone with the runtime-generated login link, then open installation. Neither the manifest nor shortcut stores a token. The service worker does not cache API responses, code or private pages. A network connection is required.

Minimum requirements follow the browser: the console needs a modern browser equivalent to iOS 15.4+ or Android 8+ (requires `structuredClone` and PWA support). Older systems render a blank page; upgrade the system or use the desktop app instead.

## Tasks and recovery

The submit button retains the original text, content digest and request ID for up to 32 unconfirmed goals per project in the current browser session. After changing text or reloading, select an unconfirmed goal in the form to restore its text, then submit explicitly using its original ID. Restoring replaces the current draft without sending automatically. Success removes only the matching record, freeing capacity for new goals. Legacy digest-only records require the original text to match. Invalid records or storage failures prevent sending without a retained deduplication ID. Retrying an ambiguous response returns the original task; submitting after success creates a new task. CLI users can specify `goal --request-id`. Reusing an ID with different content is rejected; project submissions remain isolated.

Shared and project settings remain editable while saving. Later drafts survive project switches, including edits back to values from before the save, and can be explicitly saved or undone on return. Success confirms only the submitted values and compares unsaved edits against the newly saved values.

Saving inspection or Issue-sync intervals reschedules the next check; an older finishing scheduler cycle cannot overwrite that plan. Project overrides remain separate from shared settings. Next times follow working hours in the runtime machine's local timezone. When daylight saving skips an entire window, the next check moves to an actually existing eligible time.

Newly claimed tasks use the settings saved before their claim; active runs retain their sealed settings. Pausing retains a stop request for current runs, and quickly resuming does not withdraw it. Interrupted tasks can be explicitly retried. Editing or removing a model connection retains its old credential until referencing runs finish, after which periodic maintenance removes it.

The queue shows ordering, urgency, and reasons for waiting: pause, backoff, working hours, current work or a predecessor. Urgency is separate from value. A waiting task can depend on another task in the same project. Once that task merges, downstream work starts from a fresh baseline. Cycles are rejected, and independent work can proceed. Dependency candidates load at most 200 tasks per page; use Previous and Next to reach older tasks. Paging keeps the selected dependency without automatically downloading all history. Unsaved dependency and priority edits survive language changes, requirement supplements and task-state refreshes; click “Save queue settings” to apply them. Closing details or switching tasks or projects ends the current queue draft. While a task save is pending, rebuilt details cannot submit another queue save. Edits made after submission, including undoing to earlier values, remain as later drafts; the acknowledgement confirms only the submitted values. A queued task waiting on backoff offers “Retry now” in the list and detail to run early and clears its infrastructure retry count; ordinary queued tasks do not show this entry.

Requirements can be supplemented in task details while a run is active; the interface acknowledges receipt. After the current stage, the old run is retained and the same task returns to the queue with the combined requirements for fresh planning and verification. The supplement is not injected into an already running model session. Pause and cancellation take precedence: paused work requires an explicit retry, and after cancellation retrying or supplementing waits for the active run to stop completely. Manual retries and requirement supplements invalidate undelivered candidates and their queued approvals, requiring fresh verification. Existing PRs and merge records remain available. Failed remote closes of stale PRs retain reconciliation intent; old tracking cannot terminate replanned work. Local Issue supplements are stored separately from upstream text and combined into new task input during synchronization. Historical supplements cannot be recovered automatically if both the overwritten text and its revision history have already been removed. An empty supplement, one over 10,000 characters, or a combined Issue requirement over 30,000 characters is explained inside the form instead of surfacing only a generic error.

If synchronization finds an update while an Issue candidate is awaiting delivery, it invalidates the candidate and queued delivery, then replans the same task with the new requirements. If the Issue is closed or excluded, the candidate is stopped. Updates for an active run are held as a synchronization snapshot until that run finishes.

Deferral decisions persist independently of runs, including reason, input fingerprint, baseline and wake conditions. Identical inputs do not requeue repeatedly. Only an explicitly complete dependency-path record can suppress unrelated changes. Implementation scope or an issue location alone is insufficient; uncertain relationships trigger conservative reassessment. Supplement requirements on the same task to retain revisions and invalidate stages based on older inputs. Deferred and rejected decisions from batch triage are written to the same decision store when the finding lands; the reason shows in the task list and detail, and rejected work is reconsidered manually via retry or requirement supplements.

Ordinary code tasks schedule up to three retries with jittered backoff for rate limits and transient network failures known to be safe to retry, separately from code repair attempts. Every retry creates a fresh isolated run. Background inspections and strategy experiments retain their existing schedules and manual retry path; they are outside this automatic backoff and connection-resume scope. Authentication, protocol, checks and review failures do not receive transient recovery. Resuming a connection in Model Center only resumes matching temporary failures for that project and connection revision. Cancellation, pause, old connections and uncertain remote deliveries cannot be bypassed.

Retry feedback retains specific review locations, consequences and suggestions, plus bounded failed regression summaries. Protected independent acceptance sources remain excluded. When protected samples exist, a feedback field rewritten by URL or credential redaction is hidden in full to avoid exposing sample remnants; other fields still provide bounded specific feedback. Rejected candidates still require implementation, checks and review again. Plans can declare behavior, performance, refactor, documentation, configuration or UI changes. Defect fixes still need behavioral evidence and cannot evade gates through reclassification.

Performance tasks freeze a metric, unit, target, tolerance and direction before implementation. Independent checks report measurements for each version. The host verifies the target and an improvement exceeding tolerance; missing thresholds or matching measurements yield insufficient evidence. Preservation contracts require an explicitly behavior-preserving request. Other types demonstrate the requested before/after change and still require fixed regressions and independent review.

With automatic promotion off, verified candidates remain in a ready state and can be enabled manually after confirmation. Only ready candidates are accepted; enabling replaces the stable strategy of the same project and kind, starts limited monitoring, preserves the paired evidence and rolls back step by step through the immediately preceding verified strategy. The page shows used/limit exposure per split and separates independent-case counts from total paired runs. Exhausted exposure explains how to import new cases or raise `evolution.max_holdout_uses` instead of only reporting insufficient samples. Rollbacks, imports and promotions refresh candidates and statistics immediately; other polling keeps its cache interval.

### Reconciliation and single-task authorization

Open the affected task from task details or the desktop inbox. Check the provider’s billing and execution records against the provider, model, time, call ID and provider request ID when available. Choose a resolution, enter supporting evidence and submit one request at a time.

| Resolution | Effect |
| --- | --- |
| Confirmed not executed (`confirmed_not_executed`) | Clears this request. Work can resume once all requests are cleared. |
| Confirmed executed (`confirmed_executed`) | Requires manual takeover. The task stays blocked even if every other resolution allows retry. |
| Retry authorized (`retry_authorized`) | Accepts the risk of a duplicate charge. The task returns to the queue once every other resolution permits it. |

In a paused project, select **Retry only this task** on the last eligible resolution. You can also grant one attempt from the details of an interrupted, failed or queued non-system task. The grant applies to that task version and respects working hours, dependencies and resource limits. Other queued tasks and inspections stay paused. If the pool rejects submission before work starts, the same process restores the grant with backoff. Editing, cancelling, pausing again or restarting invalidates it. A normal retry only requeues work. A fresh run checks stage inputs and evidence before reusing valid checkpoints.

**API.** The `settlement` field of `GET /api/task?project=P&id=T` identifies the request and remaining count. Reconciliation requires an authenticated session, a matching Origin and a CSRF token. Replace the IDs and evidence in this example for a non-system task in a paused project.

```http
POST /api/task/settlement/resolve
Content-Type: application/json

{"task":"T","call_id":"C","expected_run_id":"R","resolution":"confirmed_not_executed","reason":"Checked provider execution log","request_id":"c9f70007-8f73-4ec3-a505-de35977739ce","run_once":true}
```

Supply a nonblank `reason` of at most 2,000 characters. Use a new UUID for each decision. Replaying the same request returns the original receipt without issuing a second grant, even after restart. Reusing a UUID for different content, a stale run or a mismatched call returns HTTP 409. The receipt’s `pending`, `queued` and `run_once` describe the original transaction. For a separate grant send `{"task":"T","run_once":true}` to `POST /api/retry`. Pending settlements reject normal, single-task and forced retries with HTTP 409 and `settlement_unknown`.

**Storage.** Migration 020 adds `call_settlements` and `settlement_receipts` and retains `calls.remote_attempt`. Historical calls receive no inferred outcome. Native HTTP and all four CLI adapters commit an intent before dispatch and record `not_sent`, `rejected`, `confirmed` or `unknown`. The CLI boundary is one command invocation. Unfinished intents stay `unknown` with `retry_may_duplicate=1` and `pending`, blocking fallback, automatic retries, claims after restart and scheduled wake-ups. Reconciliation retains the original request outcome and separately records the resolution, operator, evidence and time.

### Module inspection triggers

For a multi-module repository, set `inspection.module_paths` in the project's advanced JSON settings. `cwd` identifies a detected module and `paths` lists repository-relative dependency files or shared directories. For example:

```json
{"inspection":{"module_paths":[{"cwd":"services/api","paths":["shared/contracts","package-lock.json"]}]}}
```

Nested modules keep their own directory in scope. For `cwd` set to `.`, `paths` defines the root module's explicit scope. Paths match at file or directory boundaries. Modules without a rule keep their detected scope. First scans, unavailable commit diffs, and independent signals such as CI can still trigger inspection. Inspection prioritizes shared code paths. Text matches serve as related-work hints. Distinct source quotes retain separate tasks.

**Run source and stage recovery** in task details shows the latest run source, saved checkpoints from the latest two runs, confirmed stage reuse and its source, invalidation reasons, and the first execution point. A task waiting for its next run is marked for fresh verification. Historical runs with no source evidence are marked accordingly. Provider admission cooldown has a separate limit on deferrals. Eligible remote failures with known settlement use infrastructure backoff. The queue persists wait times and honors cancellation.

## Results and attention

Task details load the latest run first and fetch historical runs on expansion. Current state updates periodically; task URLs support direct navigation. Saved checkpoints are distinguished from actual execution. No fabricated percentages or completion estimates are shown. Results include independent before/after acceptance, review findings and readable diffs; original evidence is preserved. Unbroken long text and long URLs in sources, evidence and revisions wrap inside the detail instead of scrolling horizontally.

The **Attention inbox** covers every project. System notifications require opt-in and fire on new states or reasons. Unchanged polling stays quiet. Denied notification permission does not remove inbox items, and viewing a notification does not resolve work. Browser notifications navigate to tasks. When the desktop notification service reports a click, the window opens the corresponding task. Notifications from a previously connected runtime cannot navigate into another runtime. Web Push while the page or desktop client is closed is not provided.

Usage list searches update after typing stops. Earlier responses cannot cancel new searches or replace later results; switching projects or leaving the page invalidates old requests.

**Records and usage → Workflow quality and timing** reports logical tasks created in the last 30 days: first pass, acceptance, merges, infrastructure failures, repeated failures, revisions and reused stages. Accumulated phase durations include parallel runs and are not total elapsed time. Unknown usage remains explicit rather than becoming zero. These metrics do not establish model capability improvements.

Metrics also report average time to PR and merge with sample counts, repeated failure signatures, user interventions, tokens per accepted/delivered task, invalidation reasons and recorded CI/review waits. Missing historical wait durations are not fabricated. Preparation, model calls, checks and review are recorded separately.

### Main retrospective and candidate review

Open **Records and usage → Main retrospective and confirmed rules** to see main history and fixed check evidence. The retrospective reads the project's locally visible `origin/main`, falling back to `main`. Enter an exclusive full starting SHA on the first review. Each batch contains up to 20 first-parent commits, including ordinary commits and squash merges. Preview reads only. Confirmation checks the preview again and requires a new preview if main, the cursor, or its evidence changed. A failed save leaves the cursor in place.

Confirm a rule by recording the practice, reason, actual changed paths, and test evidence or an acceptance gap. Each review records the commit and any PR and validation summary available from the existing merge record. Planning and review each receive up to three confirmed rules whose paths match exactly and whose evidence commits belong to the active baseline history. The read-only pilot uses existing Issue sync to read GitHub Actions results, matching completed `push` runs on `main` with the same full SHA. A missing match stays under investigation without creating a repair task.

**Inspection observations** in task details shows the latest 50 observations, including the run, time, revision, path, source quote, and waiting or reopening reason. Matching uses the title, problem description, acceptance criteria, and code anchor. Distinct descriptions keep separate tasks.

A candidate touching a sensitive path is blocked before host-run candidate checks. Open the latest blocked run, read the diff, enter a review reason, and select **Confirm review and verify again**. An ordinary retry faces the same gate. Approval is tied to the current state directory, exact patch, baseline, and task inputs. Existing validation and delivery gates still apply. Patches over 2 MiB and sensitive experiment candidates remain blocked. This review grants no PR publication rights.

Read `candidate_review.revision` from `GET /api/run?id=R`. Use the same `id` and `revision` for `/api/patch`, `/api/diff-files`, and every download chunk with an `offset`. Replay diffs compare the new base to the sealed commit. On 409 or 428, reload the run and review the version and evidence. A 404 indicates an unavailable artifact. A 413 indicates that the preview limit was exceeded. Submit the reviewed revision with `run` to `/api/deliver` when approving publication.

## Backups and retention

**Data and diagnostics** provides storage totals, consistent online SQLite backups, downloads and diagnostic previews. Backups contain private task content and configuration; keep them private. Diagnostic summaries contain only the version, row counts, invalid evidence count and SQLite version. After consent, the download contains the exact preview shown. If the preview expires, generate and confirm it again.

The panel opens immediately and loads backups and approvals, recent operations, and storage usage independently. Usage figures show the scan time and remain visible if a refresh fails. After a reload or a lost receipt, look for the original operation under Recent backups and restore checks on this machine. Entries show the time, status and operation ID. New restore checks also show the associated backup ID. The panel shows up to 30 entries, and terminal records follow the existing maintenance retention rules.

Backups remain absent from the download list while being generated. They become downloadable only after copying, portability preparation and file closure, preventing incomplete snapshots from being exported as successful backups. Failures remove staging files without overwriting existing backups. The pending-approval count in **Data and diagnostics** includes only candidates that can still be approved; approved, delivering and cancelled candidates are excluded, and in-progress deliveries are reported separately.

A failed restore removes only the state directory it newly created while empty, keeps the original error, and can be retried immediately. Existing directories, user data and symlink targets are never deleted.

Restore into a new state directory:

```sh
adaptive-rsi --state-dir /NEW/STATE restore /PATH/BACKUP.sqlite3
```

Existing state is never overwritten. Restored projects remain paused, active runs become interrupted, old candidate approvals expire, and queued deliveries are blocked for reconciliation. Imported runs stop using source-state artifact paths and local verification caches expire; known PR receipts and remote delivery records remain. Missing acceptance or dependency artifacts produce insufficient evidence during post-merge verification. Supply trusted artifacts inside the current state directory or verify again; evidence from another directory cannot be reused. Database backups exclude candidate workspaces and machine credentials. On another machine, reconnect credentials, verify project paths and remote delivery state before enabling projects.

Candidate files expire under project retention settings and cannot be approved afterward. Retry expired tasks to verify the latest code again. Original summaries remain; cleanup does not imply successful delivery. When restoring from a database backup, undelivered candidates are invalidated because candidate files are not in the backup; the interface states this restore reason instead of reporting retention cleanup.

## Cancellation Previews, Revisions and Intervention History

Selecting **Cancel task** in task details first displays downstream impact. Only the current task is cancelled by default; **Also cancel eligible downstream tasks** explicitly expands the scope. Finished or delivered tasks retain their state. If tasks or dependencies change before confirmation, the entire operation is rejected and requires another preview. Large dependency chains preview at most 999 downstream tasks and disclose truncation. The current task can still be stopped, but an incompletely previewed cascade is forbidden. Cancellations and per-item audit events commit together.

For requirement revisions through the API, `POST /api/task/revise` accepts an optional nonblank `request_id` of up to 100 characters. If the response is lost, retry with the same ID, task, supplement, and reason to recover the original receipt. Reuse with a different task or content is rejected. Use a fresh ID for each new revision. Omitting the field submits an ordinary revision.

When the runtime advertises `task-revisions`, send `expected_run_id` and `task_revision` from the displayed `GET /api/task` or `GET /api/run` response unchanged to `POST /api/task/revise` or `POST /api/retry`. The run ID is an empty string before the first attempt and identifies the displayed attempt in a historical view. The revision fingerprints the task row. If either supplied value is stale, the server returns HTTP 409 with `task_revision_conflict`. Refresh and review the current task before submitting again. Omitting both fields preserves legacy behavior. Retry also accepts a `request_id`. Both endpoints check successful receipts first, so replaying the same request returns the original result without reissuing a single-task grant.

**Requirement revisions** loads each diff and complete before/after text when expanded, with more history available through pagination. New revisions atomically retain the resulting snapshot, input hashes and candidate invalidation effects; later runs require fresh verification. Older entries without resulting snapshots retain their original supplements and state the missing evidence explicitly. They do not infer the final requirements. Above 2,000 lines, complete before/after text replaces expensive diff computation. History remains subject to retention policies.

Cancellation, revision and approval can include an optional reason, retained verbatim without translation or rewriting. **Human intervention history** provides timestamps, original reasons and raw effects for retries, cancellations, queue changes, revisions and approvals. Approval records identify the candidate and publication task. Older records may lack reasons or complete before/after states; that does not imply no human intervention occurred.

**Export loaded intervention records** exports only records already loaded. The JSON `complete` and `next_before` fields disclose remaining pages; load more before exporting when needed. Pagination follows stable record IDs backward so newly arriving operations do not displace older pages being inspected.

Task groups: failed or cancelled groups can be split for fresh verification. The confirmation lists restored originals and discloses any separate task retaining the complete revised specification. Revised unstarted groups cannot be directly ungrouped, preventing lost supplements. Group lineage and outcomes retain failed runs and source relationships, with pagination for older history.

During desktop replacement, admission stays closed while the installer process is alive, regardless of elapsed time. If the owned installer exits before stopping the service, admission recovers with an audit record and tasks remain intact. Unknown process status keeps the barrier closed; legacy barriers recover through the owned desktop restart or explicit lease cancellation.

Queue settings support up to 100 predecessor tasks and a combined ancestry budget of 1000 nodes. All predecessors must merge before a task can start. Cycles, missing nodes and cross-project dependencies are rejected. A failed or cancelled predecessor blocks its dependent for manual review while retaining unrelated prerequisites. Multi-selection survives paging, language changes and live detail refreshes.

Experiment cards compare paired quality, token usage (not currency) and latency, with real/synthetic and task-size cohorts. Unknown usage and zero baselines remain incomparable; observed subgroup losses remain visible. Expand a card to inspect or export its recorded plan, input manifest and evidence. Native tool activity records invocation hashes, status and timing without arguments, source text or command output. Interrupted search retains bounded file/line locations. A started step without a terminal receipt needs investigation and is never automatically replayed. Source reads check cancellation between 64 KiB chunks and search checks every 256 lines; an individual blocked operating-system filesystem call cannot be interrupted by these cooperative checks.

Database diagnostics correlate slow query fingerprints with opaque request/task/run IDs, separating SQL execution from connection waiting and excluding SQL text and bound parameters. Pool wait quantiles include capacity timeouts and declare their process/window scope. Normal metrics do not perform full relationship scans; explicit diagnostics inspect ownership and evidence links, disclosing per-check truncation. Explicit orphan-stage quarantine is transactional and bounded, retains every original column, and does not automatically delete other kinds of evidence.

Open Settings change history to page through revision sources and redacted differences. Undo restores the exact previous sparse overrides and creates a new audited revision; active runs retain their snapshots. Revision, project ownership and content hashes are checked before undo, so later edits in another window or global settings reject stale requests. Unsaved local drafts remain available. Exact undo snapshots stay in private SQLite storage; ordinary activity endpoints omit credential values. Legacy raw audit evidence remains in the private database. Snapshot rotation is not yet automatic; treat database backups as sensitive data.

Mobile diff reading: open Read code diff, expand individual files, or use Collapse all files / Expand all files. Narrow screens wrap by default and wrapping remains manually selectable. Search and hunk navigation open the target file; unopened files defer content-node creation. Diffs exceeding 2000 lines use plain text per file; search scrolls using the actual layout rather than assuming fixed-height unwrapped lines. Server artifact size bounds still apply. Expanding all files may increase browser memory use.

Blocking-cause chains: queued or attention-needed tasks can expand Why has this not started? to inspect unmerged prerequisites and their causes, alongside project pause, retry time, active work, global concurrency capacity, working hours, resource pressure, updates and imports. Refresh rechecks conditions; clearing one cause does not hide the others. Only current-project titles are returned. Corrupt historical dependencies pointing to another project show only an identifier and invalid-dependency cause. Traversal/display is bounded to 1000 nodes/edges, and truncation explicitly does not prove omitted causes are absent. This view explains observations without retrying tasks, releasing update leases or performing recovery; admission leases awaiting reconciliation remain visible.

Structured errors: settings validation returns a general error type, stable reason code and allowlisted field path. The UI provides equivalent Chinese/English guidance without reflecting arbitrary input fields or values from exception text. Unknown HTTP errors retain the server X-RSI-Request-ID through Copy diagnostic ID; if clipboard access is denied, a manually copyable ID is shown. Expanded raw diagnostics retain status, reason, field and request identity. Nonconfiguration service failures continue to use existing error codes or safe generic guidance; arbitrary runtime strings are not all statically translatable.

Browser navigation: Back and Forward replay routes without adding history entries. An initial page without a hash records its original project, allowing a first-action project switch and later reload/back navigation to restore that project. The project selector and data stay synchronized. Notification task routes retain project and page parameters; closing details removes only the task parameter. Programmatic close, close button, Escape and backdrop clicks consistently identify old close events so they cannot cancel a new notification while refresh is pending. Goal/settings drafts stay scoped to their projects; navigation itself does not submit tasks.
