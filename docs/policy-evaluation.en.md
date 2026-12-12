# Offline scheduling and cost evaluation

[简体中文](policy-evaluation.md) | **English**

Run these commands from the repository root. The offline modes below print JSON and accept `--output` for a new file. They read only the supplied local inputs and run without starting the app, contacting a model, or updating scheduling.

## Replay a legitimate task queue

```sh
python3 -B scripts/benchmark_history.py \
  --policy-replay tests/fixtures/policy_queue_trace.json \
  --workers 1 --planning-slots 1 --old-after 30 --old-quota 1 \
  --urgent-quota 1 --quota-window 100
```

The command runs the same input under serial planning, isolated planning, old task opportunities, and cross-project user urgency. Each change is compared independently with the serial-planning baseline. Replay reuses the app's task and project ranking, accounts for the last 24 hours of worker time by project weight, and models exclusive writers for each repository. Separate planning slots can start a plan while a writer is active in that repository. At claim time, an intervening mainline update makes the plan stale. The task plans again in its writer slot, and the report records the rework seconds. Replay performs no actual planning or Git writes.

See the [fixed queue fixture](../tests/fixtures/policy_queue_trace.json) for format 1. To replay observations, supply a redacted file with `redacted_history` provenance. Tasks provide `id`, `project`, `source`, `created`, `ready_at`, `plan_seconds`, and `work_seconds`. Times are Unix seconds and durations are seconds. `projects` maps project IDs to redacted repository IDs and optional weights. Use the same repository ID for aliases of the same repository. `mainline_changes` must cover every included repository. An empty array indicates that mainline was observed and did not move. Each task is continuously eligible from `ready_at`, or supplies half-open `eligible_windows` with a final open interval ending in `null` so the replay can drain. Exclude periods of ineligibility such as pauses, non-working hours, unsatisfied dependencies, and retry backoff. An admission after a retry can use a distinct redacted ID. Incomplete eligibility or mainline evidence supports only explicitly stated scenarios.

`claimable_wait_seconds` is the time spent eligible and unclaimed, including waits for capacity or fair allocation. Tasks with at least `--old-after` eligible seconds may receive up to `--old-quota` promotions per project in a rolling window. `urgency` retains its normal ranking semantics. Set `urgency_origin` to `user` or `system` only with explicit evidence, and use `unknown` or omit the field when uncertain. User-urgent tasks at the head of their project queues may receive up to `--urgent-quota` cross-project promotions across all projects in each rolling window. Set a quota to `0` to disable that experiment. The report includes changes in waiting time per task, total/median/maximum ordinary-task waiting, and waiting, promotions and weight-adjusted worker time for each project.

Replay starts with an empty queue and fairness ledger. Task durations, mainline updates, and eligibility windows are fixed inputs. The simulation leaves out the Issue synchronization overlap exception, live resource pressure, and feedback from changed claim order to eligibility or mainline. Both fixed and redacted traces support only observation and scenario comparison for the supplied inputs.

## Report stage history and automatic task cost ranges

```sh
python3 -B scripts/benchmark_history.py \
  --policy-history /path/to/offline-snapshot.sqlite3 \
  --start 1700000000 --end 1702592000 --project REDACTED_PROJECT_ID
```

Supply a redacted, standalone SQLite snapshot previously taken using a safe backup of the app database. Keep the snapshot free of `-wal`, `-shm`, and `-journal` sidecars. Avoid a live database or a raw copy of its main file while the app is writing. The reader performs no migrations. The snapshot needs the fields used by the current usage report. `--project` is optional and the time window is `[start, end)`.

- `stage_history` groups by project, task source, role, provider, model, reasoning effort, call unit, and saved tariffs. One observation covers the calls in that group for a run. The report counts runs, distinct tasks, fully priced samples, and quality coverage. A pass requires both evaluation and review to pass. Evidence of either gate failing counts as a failure, and insufficient evidence is counted separately. Run-level quality may appear in multiple role or model groups. Cost and quality each require evidence from at least eight distinct tasks. Comparisons are descriptive. Task complexity, retries, and model selection can all affect the groups.
- `automatic_task_cost` includes all attempts and recorded calls for terminal `system_` tasks, including priced failed calls. It groups by project, source, and the full set of recorded routes and tariffs. To contribute to the range, a task must have been created and reached its snapshot terminal state inside the window, with all attempts inside the same window. P25, median, and P75 in USD require at least eight fully priced tasks. Window-boundary or unfinished tasks, missing calls, unknown usage, and unknown prices are counted separately. Missing estimates remain `null`. An explicit zero tariff can produce a known zero estimate.

The range describes the middle half of the observed sample. See `insufficient_samples` and coverage counts when observations are sparse. The report does not delay tasks automatically.

The repository's [history-scale benchmark](validation/history-performance-20261028.json) uses synthetic tasks. The [desktop usage review](validation/desktop-task-usage-review-20261023.json) records validation summaries. These sources lack observed eligibility intervals, complete mainline events, and priced task-level samples needed to estimate production benefits or costs.

## Report task value

```sh
python3 -B scripts/benchmark_history.py \
  --task-value /path/to/offline-snapshot.sqlite3 \
  --boundaries 1700000000 1702592000 1705184000 --output task-value.json
```

Use the standalone redacted snapshot described above. Fix the scope and strictly increasing Unix-second boundaries before reviewing outcomes. Adjacent boundaries form consecutive `[start, end)` windows. Each window includes every recorded task created within it, so each task belongs to one window. The optional `--project` filter should also be fixed in advance. JSON groups observations by project ID and task source and retains empty windows. The window end cuts off events and calls. Window length and the time from task creation to the cutoff affect the observed outcomes.

- `tasks` is the group denominator. An attempt that started before the cutoff and had yet to end is unfinished. Other tasks are classified from the saved state only when `tasks.updated` is at or after creation and before the cutoff. Terminal states are `completed`, `merged`, `failed`, `cancelled`, `expired`, `obsolete`, `rejected`, `pr_closed`, `unverified_merge`, `reverted`, `superseded`, and `insufficient_evidence`. Other nonempty states, including pending approval, open PR, blocked, and budget wait, count as `unfinished_tasks`. An indeterminate state counts as `unknown_state_tasks`.
- `feedback` covers runs that ended before the cutoff. It uses the last matching `value_feedback` event per run before the cutoff. A deletion clears the earlier rating. A task counts as helpful if at least one run retains a `helpful` rating. Distinct runs can contribute multiple ratings for the same task. The report gives both run and task counts with missing ratings.
- `adoption` requires a recorded merge state and a full merge commit SHA. `confirmed_tasks` counts direct merges of verified candidates. `external_takeover_tasks` separately counts tasks merged into the sealed target after external edits, excluding tasks with direct adoption. Only direct adoptions enter the cost and rollback denominators. It uses the actual GitHub merge time `github_merged_at` when available, even if the poll or run end falls after the cutoff. For legacy receipts, a local observation `merged_at` before the cutoff proves the merge had already occurred and provides only an upper bound. `github_time_tasks` and `local_observation_tasks` count confirmed tasks by time source, giving priority to GitHub evidence for each task. Without a trustworthy actual merge time, an observation at or after the cutoff, a missing observation, or an invalid one counts toward `uncertain_time_tasks`. `after_cutoff_receipt_tasks` counts tasks with an actual merge receipt at or after the cutoff and no pre-cutoff confirmation or uncertain merge receipt. `without_evidence_tasks` is the number of tasks without confirmed adoption before the cutoff. Approval, an open PR, a model’s claim of success, external use, and deployment provide no evidence for this metric.
- `rework` counts tasks for which at least two distinct runs recorded an actual implementation-stage start. It measures neither rework cost nor completion.
- Among confirmed adoptions, `rollback` checks whether the original run’s `reverted_by` points to a merged rollback run in the same project. Both merges must precede the cutoff, and the latest possible original merge must be at or before the earliest possible rollback merge. An actual merge time supplies both bounds. With a local observation, the rollback run’s start supplies its lower bound. Confirmed rollbacks with GitHub times on both receipts count toward `github_time_tasks`. Those that rely on local observation bounds count toward `local_observation_tasks`. Linked merge receipts with unresolved timing or order count toward `uncertain_time_tasks`, within `without_evidence_tasks`.
- `cost.known_usd` is the estimated subtotal of pricable calls created before the cutoff, using snapshot usage and the tariffs saved with the calls. It includes priced failed attempts. With no pricable calls the subtotal is `null`. An explicit zero estimate can yield `0`. Separate denominators cover unknown usage, unknown prices, missing call evidence, and incomplete task costs. Task-level gaps can overlap. An attempt still open at the cutoff makes the task cost incomplete. Usage may have been written after the cutoff, so the subtotal cannot serve as a bill as of that time. `cost.usd_per_confirmed_adoption` divides total estimated cost by the number of confirmed adoptions when every task in the group has complete cost records and at least one adoption is confirmed. It is `null` otherwise.

The report marks `coverage: limited`. The snapshot alone cannot establish continuity, retention, or coverage of all activity. The committed public materials provide no redacted snapshot covering consecutive periods for these metrics. Real observations require a redacted SQLite snapshot for the predefined period, with task and run rows, merge and rollback links, feedback and implementation events, call usage, and frozen tariffs. Record its source, observed period, and known gaps. The synthetic tests verify report behavior only.
