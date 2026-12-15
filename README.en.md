# Adaptive RSI

[简体中文](README.md) | **English**

Adaptive RSI is a standalone application that uses AI to continuously inspect, fix, and improve your software projects in isolated workspaces. Run it locally or on a server and manage either setup from the desktop app.

Adaptive RSI turns project inspections, user goals, and GitHub Issues into maintenance tasks that must pass value assessment. Changes go through planning, isolated implementation, host checks, and code review before a project's own authorization allows a PR, merge, or delivery. Independent acceptance is reserved for high-risk and performance work.

Claude Code and pi CLI support read-only roles by default. See the [desktop guide](DESKTOP.en.md) for isolated write admission and run checkpoints.

[![Latest release](https://img.shields.io/github/v/release/Haoog/Adaptive-RSI?display_name=tag&label=release)](https://github.com/Haoog/Adaptive-RSI/releases/latest)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

[Download desktop](https://github.com/Haoog/Adaptive-RSI/releases/latest) · [Quick start](#quick-start) · [Documentation](#documentation) · [Boundaries](#safety-and-boundaries)

[Mobile installation and workflow guide](EXPERIENCE.en.md) · [Batch hardening and configuration](docs/audit-hardening.en.md)

Use the [latest official GitHub release](https://github.com/Haoog/Adaptive-RSI/releases/latest) for published builds, download assets, and version-specific notes. The [`main` branch](https://github.com/Haoog/Adaptive-RSI/tree/main) is the evolving source and can contain changes ahead of the installers. For the features in an installed build, use the README and changelog at its release tag. See [Unreleased](CHANGELOG.en.md#unreleased) for pending changes on main.

## Why Adaptive RSI

Autonomous coding tools can treat every suggestion as work and deliver changes with weak evidence. Adaptive RSI adds four constraints around implementation:

- Decide whether a problem is real, duplicated, and worth solving.
- Modify a fixed Git snapshot instead of the user's worktree.
- Evaluate behavior, configuration, and UI changes with isolated new regression tests that fail on the baseline and pass on the candidate, frozen regression checks, and code review; unsupported runners, high-risk, and performance tasks use independent acceptance.
- Create PRs, merge, release, or deploy only after project-level authorization.

Project inspection and Issue sync default to hourly. Both can be customized, paused, or inherited from shared settings. Ordinary tasks have no global call-count, run-duration or finding quotas. Usage reports record tokens and available cost estimates. [Dual search, cross-model counterexample review and paired solver trials](RELIABILITY.en.md#policy-archive-and-idle-consolidation) allow up to 32 provider requests per run or arm.

## Workflow

```mermaid
flowchart LR
    A[Inspection / user goals / GitHub Issues] --> B[Task queue]
    B --> C{Worth doing?}
    C -->|Defer| Z[Save deferred decision]
    C -->|Reject| Y[Save rejection reason]
    Z -->|Baseline, evidence, or policy changes| B
    Y -->|User explicitly reconsiders| B
    C -->|Execute| D[Plan and assess value]
    D --> E[Isolated implementation]
    E --> F[Host frozen regression and full candidate checks]
    F --> G{High-risk or performance task?}
    G -->|Yes| V[Independent before/after acceptance]
    G -->|No| R[One independent code review]
    V --> R
    R -->|Failure or insufficient evidence| X[Keep evidence and resolve]
    R -->|Pass| H[Project-authorized PR, merge, or delivery]
    H --> I[Post-merge verification / release / deployment]
    I --> B
```

Models, tasks, memory, usage, and delivery authorization remain separate per project. Pausing a project or revoking authorization blocks subsequent operations that have not yet been issued.

**An unknown model request settlement stops retries.** In task details, match the call ID and provider request ID against the provider’s records. Confirm non-execution or explicitly accept the risk of duplicate charges to allow requeueing. Confirmed execution requires manual takeover. In a paused project, choose **Retry only this task** to grant a single attempt. Restarting clears the grant. See [Reconciliation and single-task authorization](EXPERIENCE.en.md#reconciliation-and-single-task-authorization).

The task list supports selecting a whole page, clearing the selection or Shift-clicking a range before previewing bulk retries, cancellations and delivery approvals; changing the filter or page drops selections that are no longer visible. Compatible queued goals in one project can be grouped for shared verification. The preview flags known file overlaps and unknown scopes. An unstarted group can be split to restore its original tasks. A transient failure while reading a batch receipt never discards a confirmed operation: it resumes with the same request ID and the server reconciles the stored receipt instead of repeating it.

The workspace brings project status and tasks together. Selecting tasks reveals batch actions, while batch history stays accessible. Added goals link directly to their tasks; details show requirements and waiting reasons before optional supplement, dependency and evidence sections. Model services and runtime settings have separate pages, with model subpages and configuration scope retained on reload. Chinese, English, light and dark themes and mobile layouts are supported; mobile prioritizes tasks and groups less frequent navigation in a menu.

Cancellation previews affected downstream tasks and defaults to cancelling only the current task; cascading requires an explicit selection. Cancelling revokes approval eligibility for undelivered candidates. Restore an archived project before retrying tasks or revising requirements. Requirements can also be supplemented during a run: after the current stage, the old run is retained and the new requirements are replanned and verified in a fresh run. Queued tasks can reserve a start instant from the task detail view: pick a local time, an IANA time zone and the first or second occurrence of a repeated hour; the backend rejects nonexistent or ambiguous daylight-saving times with fixed messages, and the task list shows the authorized instant with its zone. Requirement revisions expose exact before/after snapshots, diffs and paginated history. Task intervention history retains optional reasons, candidate identity and operation effects, and can export loaded records. See [workflow and mobile usage](EXPERIENCE.en.md#cancellation-previews-revisions-and-intervention-history) for scope and historical-evidence limits.

## Quick Start

### Desktop app (recommended)

Download the desktop installer for your platform from the [latest official GitHub release](https://github.com/Haoog/Adaptive-RSI/releases/latest) and open the app. See the [desktop guide](DESKTOP.en.md) for supported systems and installation instructions. You can also [run from source](#run-from-source) and follow the same console steps.

The [Adaptive RSI desktop](DESKTOP.en.md#adaptive-rsi-desktop) offers read-only model discovery, independent routing for five roles, paused Git project registration and a live execution tape. Start with a preset, then choose the model, effort and fallback for each role. Build it from source and open `/desktop/` on the same authenticated service. In a browser, enter the absolute repository path on the server. If another window changes the task or starts a new run, refresh the details and check the latest version before revising or retrying.

Check the repository, model routes and acceptance commands in the queue. **Run this task once** lets a paused project process a new goal while keeping other tasks and inspections paused. **Review changes** compares baseline, candidate and review evidence. When the base advances, review the replayed patch and its checks before approving PR creation or update. Sensitive-path review authorizes candidate checks only. Auto-merge permission and remote merge confirmation are shown separately.

### Run your first candidate

This walkthrough uses a small local Python repository. [Prepare the practice repository](EXPERIENCE.en.md#prepare-the-practice-repository) on the machine running Adaptive RSI.

1. In the sidebar, select **+ Add project**, choose **Local Git repository**, and enter the absolute path of the practice repository in **Project path**. Leave **Enable inspections and execution immediately** unchecked, then select **Add project ↗**. New projects start paused so you can finish setup first.
2. In **Provider → Connections and models**, add a provider and enable the model you want to use. In **Model assignments**, select models for **Plan**, **Implementation / fixes**, and **Independent review**, then select **Save model assignments**. Connecting an account, fetching a catalog, and saving configuration do not trigger paid inference. **Test model** and starting the project can incur charges. A test may keep running on the server after the console times out.
3. Open **Project settings → Verification checks** and select **Add check**. Enter `unit` as the check name, `python3` as the program, `-m`, `unittest`, and `discover` in three separate argument fields, and `.` as the working directory. To run only the exercise, open **Scan timing**, set **Scan timing settings** to **Project overrides**, and turn off **Project scan** and **Issues sync**. Under **Delivery mode**, keep **Keep locally** and select **Save settings**. Return to **Workspace**, select **Check again** in the readiness panel, and address any model connection, dependency, or check command issues until it says **Basic requirements are ready. Real tasks will verify the result.**
4. In **Workspace**, select **+ Add goal**, enter the goal below, and select **Add to current project**. Then select **Start** and use **View task** in the goal receipt.

   > Make `greet(name)` in `greet.py` trim whitespace around the name so `greet(" Ada ")` returns `Hello, Ada!`. Keep the existing test, add a regression test for the spaced name, and make `python3 -m unittest discover` pass.

5. When verification passes, the task shows **Awaiting approval** and keeps the candidate locally. Select **Read code diff** to inspect the changes, then expand **Checks and run records** and open **Execution and improvement checks** and **Code review** to inspect the results. If verification fails or evidence is insufficient, use the same sections to see why. The local candidate completes this exercise. You can then select **Pause** and open **Records and usage** to see calls, tokens, and available cost estimates.

Custom model IDs allow up to 256 characters. Display names are optional and default to the full ID. Custom display names allow up to 160 characters and survive catalog refreshes; names supplied by the service continue to follow catalog updates.

Model details distinguish documented model rules, conservative inference and manual capability overrides, with sources and review dates; these dates are not vendor change dates. Large native-tool output uses run-owned artifacts for on-demand pagination and search. Uncertain release and deployment results can be reconciled by explicitly selecting a candidate from a fresh server query without repeating a remote workflow request. See the [batch validation record](docs/validation/operability-evidence-20261030.en.md) for acceptance limits.

Desktop builds configured with update signing can check and download updates in the background, then install manually or when local work is idle. Updates are signature-verified and wait for local work to finish. Without signing configuration, download from the official releases page. See the [desktop guide](DESKTOP.en.md).

Closing the window hides the app in the menu bar and active tasks continue. Choosing **Quit** from the menu bar stops the service started by the app.

Settings show separate results for **Check for desktop client updates** and **Check for backend service updates**. The bundled backend updates with the client. If the local service fails to start, open its local log directory from the runtime-machine recovery dialog.

### Run from source

Requires Python 3.9+ and Git; GitHub import and delivery also require authenticated `gh`:

```sh
python3 scripts/start.py
python3 scripts/rsi doctor
```

The launcher reuses an existing service. Task details offer paginated dependency selection; unsaved queue settings survive language changes and requirement supplements. Edits made while settings are saving survive project switches; usage searches invalidate old requests so late responses cannot replace newer queries. The dashboard persistently shows save status: saving scan timing reschedules scans, model assignments are saved separately for new tasks, active tasks retain their configuration, and delivery permissions are rechecked before execution. No restart is required. Edit fixed checks as structured fields and read check results and mobile approval summaries with expandable original evidence. Unconfirmed goals can restore their original text and reuse their request IDs. Pending-approval counts in Data and diagnostics exclude approved, delivering and cancelled candidates, and a failed restore leaves no half-created directory that blocks retry. Issue sync counts only newly added tasks or actual body and evidence changes; an unfinished scan says so and continues next cycle, and open task details update with the synced input while preserving unsaved drafts. See [workflow and mobile use](EXPERIENCE.en.md) for recovery controls and evidence boundaries after database restoration, and [server deployment](SERVER.en.md) for Linux and systemd setup.

Data and diagnostics shows recent backups and restore checks on the current machine, and diagnostic downloads match the confirmed preview.

## Core Capabilities

- **Continuous discovery:** hourly checks for bugs, feature gaps, performance, usability, and maintenance work, with rotating code modules. Sync GitHub Issues incrementally or add a goal at any time.
- **Run recovery:** task details show the latest run source, stage checkpoints, and recorded reuse and invalidation. Project advanced settings support dependency files and shared directories for module inspection.
- **Main retrospective:** open **Main retrospective and confirmed rules** from Experience to preview manually or enable weekly summaries for review. If there is no review cursor, enter a full local main SHA or choose the currently visible main revision. When the project is active, background maintenance saves the latest due batch of up to 20 commits with existing evidence. The cursor advances on manual confirmation. If rewritten history invalidates the start, the previous summary and cursor are kept and the retry time is shown.
- **Cross-model project knowledge**  Rules confirmed during main retrospectives stay with the project across model changes. Planning, implementation and review retrieve them by branch and task path and check the snapshot before use. Invalidated rules await reverification. Experiments apply the same selection criteria without adding production hits.
- **Learning and guardrails**  Maintenance drafts lessons from locally verifiable external changes and revert evidence. The host can confirm or ignore drafts through the console or Python API. Repeated lessons can become guardrails that first log hits and then offer advice. Enforcement requires detecting historical mistakes, accepting correct implementations and legitimate exceptions, and independent human confirmation. Existing acceptance gates remain in force.
- **Value gate:** assess current evidence, duplicates, expected benefit, cost, and the impact of doing nothing before implementation.
- **Isolation and verification:** implementation and review use separate contexts. The host runs new behavior tests in isolation on the baseline and candidate, then runs frozen regression and full-candidate checks. Unsupported runners, high-risk, and performance tasks use independent acceptance; model claims do not establish success.
- **Code review:** check correctness, security, maintainability, architecture, tests, and scope. Blocking findings or insufficient evidence stop delivery.
- **Controlled delivery:** keep candidates local by default. Each project can opt into automatic PRs, merging after checks, and release or deployment through pinned workflows. When the blocking checks for a PR commit show only cancelled, stale, or startup-failure results for 10 consecutive observations, task details ask for manual CI review and show the first observation time, commit SHA, and check links supplied by GitHub.
- **PR feedback loop:** delivery tracking associates PR conversation comments, reviews, and failed checks with the original task. An external push puts the PR in read-only tracking until merge or closure. Automatic closing, requeuing and merging pause for that PR. The following actions apply to candidates under system control. A human change request or a failed check requeues the task within the retry budget and closes the superseded PR; if that PR is already merged, the merge commit is recorded and the task is blocked instead of reimplementing the same change. Each observation triggers once and a new attempt can trigger again. Ordinary comments serve as context for later planning without triggering a replan. When a human requests changes on the current candidate commit, the next attempt receives that review's inline comments. A temporary read failure leaves the original PR tracked so the next scan can retry. Automation accounts do not drive replans.
- **Multiple projects and providers:** clone and manage repositories separately. The project selector shows both name and path so same-name repositories remain distinguishable, with support for official providers, gateways, local models, Codex, and OpenCode.

## Model Support

| Route | Use cases |
| --- | --- |
| Codex CLI | OpenAI/Codex accounts and Responses-compatible gateways |
| OpenCode CLI | Providers configured in OpenCode 1.19.3 / 2.1.3 with API/OAuth login |
| Responses / Chat Completions | OpenAI API, DeepSeek, compatible Qwen, gateways, and LM Studio |
| Anthropic / Gemini | Official APIs and compatible gateways |
| Ollama | Local models with tool-calling support |

Models must support tool calls and structured results. Protocol support does not establish tested compatibility with every vendor, model version, or gateway. See [account and model setup](docs/accounts.en.md) for basic connections and [advanced usage and configuration](docs/advanced.en.md) for reasoning effort, pricing estimates, recovery, and other detailed settings.

## Safety and Boundaries

- The dashboard listens only on `127.0.0.1`. Its login URL contains a local session token and must not be shared.
- New projects start paused, and delivery stays local by default. PR creation, merge, release, and deployment require separate project authorization.
- Catalog requests and ordinary settings saves do not call paid models automatically. Explicit model tests may incur charges.
- Code context is sent to the selected model provider under that provider's data policy.
- Frozen checks, separate sessions, and operating-system sandboxes reduce risk but are not a formal security proof against arbitrary malicious code.

Learning history shows the number of fresh holdout cases available. Insufficient fresh cases skip the proposal. Validation stops before exposing holdouts when promotion has become impossible. By default, consistent wins on real tasks must independently pass the sign test. Synthetic controller tests can opt in with `evolution.allow_synthetic_promotion=true`.

Task details collect changes, checks, usage, reused stages and the delivery commit, with optional Helpful, Unnecessary or False positive feedback. Ratings are observational and do not automatically change ranking or strategies; original-merge verification and later-mainline regressions are counted separately. Model pricing supports input, output and cache components with blended-price fallback; usage details provide historical ranges only when enough comparable samples exist. Missing usage and prices remain unknown. Failed usage or detail refreshes identify retained data and the last successful update. See the [reliable improvement loop](RELIABILITY.en.md) for execution and recovery rules.

Task details show the approved candidate, its verification evidence digest, and the delivery commit receipt. A change to the candidate version or verification evidence invalidates the previous approval. Dry-run observation in delivery and strategy details shows the sampling interval, sample threshold, deadline, and attribution. Missing evidence or unresolved attribution leaves the result pending. Existing authorizations and automatic rollback gates remain in effect.

Use the [offline scheduling and cost evaluation](docs/policy-evaluation.en.md) to replay a redacted queue or report stage history and automatic task cost ranges from a local snapshot.


## Documentation

| Topic | Guide |
| --- | --- |
| Desktop installation, lifecycle, and limits | [Desktop app](DESKTOP.en.md) |
| Codex, OpenCode, APIs, and local models | [Accounts and models](docs/accounts.en.md) |
| Detailed settings, CLI, isolation, and advanced configuration | [Advanced usage and configuration](docs/advanced.en.md) |
| Reliability gates, strategy experiments, and recovery | [Reliable improvement loop](RELIABILITY.en.md) |
| Releases, deployment, health checks, and updates | [Releases and updates](RELEASING.en.md) |
| Linux/systemd and HTTPS deployment | [Server deployment](SERVER.en.md) |
| Automated checks and live evidence | [Validation](VALIDATION.en.md) · [Live validation](LIVE_VALIDATION.en.md) |
| Development, testing, and contribution rules | [Contributing](CONTRIBUTING.en.md) |

## Precision Observatory and learning comparisons

On the workspace, select a verification branch in the live pipeline to compare baseline failures with candidate passes. Needs your attention links to approvals, PR takeovers, blocked work and learning drafts. In Recent learning, confirm, edit or dismiss drafts, revoke knowledge with a reason, or review replay evidence to promote a guardrail one tier at a time. Open Inspector for policy compatibility, fresh holdout cases and the latest shadow comparison.

In the sidebar, Project map keeps modules and files in place as you switch between Git activity, confirmed defects, confirmed knowledge and deterministic guardrails. Evolution lineage traces source commits through reuse to production stops. Select a node for its evidence and press Esc to return. Maintenance value shows attribution, rework, noise reduction and assets retained across models. Missing pricing appears as unknown.

After signing in, GET `summary`, `lineage`, `repo-map` or `learning` under `/api/observatory/` with one `?project=<id>`. The summary compares tasks created in the two most recent seven-day windows. It distinguishes direct merges, human-modified merges, open takeovers, rejections, reversions and unknown outcomes. First pass requires evidence of passing evaluation and review. Cost per adoption is `null` when pricing is incomplete. The map uses the last 50 local commits and reports reasons for unavailable layers. A `proven` lineage event records an actual production stop by an independently approved guardrail. Follow-up reviews are recorded separately.

POST under the same prefix with the session cookie, matching Origin, `X-RSI-CSRF` and JSON. Every request includes `project`, target `id` and the fixed `source="human:console"`. The console has one reviewer identity.

| Action | Additional fields |
| --- | --- |
| `learning/decide` | Set `decision` to `confirm` or `dismiss`. Confirmation accepts optional `edits` to `rule`, `reason`, `validation_gap` and optional `supersedes` naming the knowledge it replaces |
| `knowledge/revoke` | Provide a revocation `reason` |
| `guardrails/compile` | Pass confirmed knowledge `id`, a `name` and a host check `kind` (`conclusive_arms`, `activation_parity` or `human_takeover`). Optional `tier` sets the target. Returns the new asset `id`, `requested_tier` and actual starting tier `observe` |
| `guardrails/replay` | Pass the asset `id` and nonempty `mistakes`, `correct` and `exceptions` arrays. Each mistake requires a full locally verifiable `commit_sha`. Returns `replay.digest`, detection and false positive counts. The host retains the cases and specification digest locally |
| `guardrails/promote` | Pass the asset `id` and advance `tier` one step to `advise` or `enforce`. Enforcement requires the current `replay_digest`, complete detection, zero false positives and independent human approval. Console proposals also require an independent `approval_receipt` |
| `guardrails/retire` | Pass the asset `id` and a nonblank `reason`. The next production verification omits the asset. Source knowledge, replay evidence and audit history remain available |

`summary.memory_utility` separates pipeline results, human decisions and delayed regressions. It lists observed and effective counts for each randomized arm. Insufficient samples yield a null `utility`. See the [reliability guide](RELIABILITY.en.md) for ranking and independent approval requirements.

Hosts can opt into text comparisons through `Evolution.shadow_compare`. Assignment and input are frozen before execution and results are kept separate. Only human-adjudicated independent families contribute sequential votes. Hard regressions veto the comparison. Ordinary losses count toward net benefit. Shadow results never trigger production promotion.

```sh
python3 scripts/evaluate_learning.py --experiment b-vs-a --mode simulated --max-calls 24 --output output/ba
python3 scripts/evaluate_learning.py --experiment d0-vs-b --mode simulated --output output/d0
python3 scripts/evaluate_learning.py --experiment learning-slope --mode simulated --output output/slope
```

The learning-slope benchmark freezes policies in chronological order and compares each freeze with its initial policy on identical next-window tasks. All five groups use a fixed base model version. Any drop in early-task solve rate triggers a forgetting alert. Both modes run offline. Fixtures test only the protocol and formulas. For recorded data, follow `slope_fixtures()` in `scripts/evaluate_learning.py` and supply paired boolean results in task ID order.

Choose a fresh output directory each time. Simulated reports validate the workflow only. Give reviewers `report.json` or `report.md` and keep `unblind.json` separate. B/A budgets whole pairs including failed requests. Real inputs require `--mode live --input <frozen JSON file>`. Live B/A also requires `--model`, an HTTPS Chat Completions `--base-url` and the `RSI_EVALUATION_API_KEY` environment variable. This sends tasks, patches and B's knowledge to that service. Supply a full `repository_sha` and a `tasks` array containing a unique `family`, `task`, `patch` and a `knowledge` array per item.

D₀/B stays offline in either mode. Supply a host check `kind`, `variants_unseen=true`, `regression` and `variants`. Both sets require nonempty `mistakes`, `correct` and `exceptions` arrays. Each observation includes the shared `patch`, boolean `b_blocked` and fields for its check. The data owner must verify that variants were unused during rule authoring. The script checks for overlapping patches and observations.

### Desktop policy evidence

Lineage film separates same-kind ε-Pareto evaluations from production status. Select a node to see its parent, rollback target and restored version. Dashed gray lines mark retired, dominated or rejected branches. Text preferences, paired real-task outcomes and production guardrail stops have separate ledgers. Trace diagnoses include the earliest divergence, a simple rule and a verification plan. Idle maintenance processes new events and reports new drafts, diagnoses and disputes.

Ordinary runs freeze the independently approved stable solver compatible with the project configuration. Without a match the baseline is `SolverPolicy()`. In `summary`, inspect the version and parameters in `track.run.solver_policy`. Difficulty forecasts observe the chosen route only. See `difficulty_observations` for predictions and outcomes.

Routing gauge shows recent assignments by role, suggestions, quality lower bounds, expected route costs and route exclusions. A configured, eligible backup can handle missing primary credentials. Cost-based automatic selection requires independent human authorization. Missing prices remain unknown. Authenticated clients can read `pareto_policies`, `trace_diagnoses` and `ledgers` from `lineage`, and `routing_decisions` and `sleep_consolidation` from `summary`. See [Reliability](RELIABILITY.en.md#policy-archive-and-idle-consolidation).

## Development

Start local changes with affected modules and browser scenarios; see the [layered validation commands](CONTRIBUTING.en.md#local-development). Run the full checks when a batch is ready:

```sh
python3 -B scripts/test_parallel.py --durations .ci/test-durations.json
node --check adaptive_rsi/web/app.js
node --check adaptive_rsi/web/i18n.js
npm run test:browser
```

Routine tests substitute the model interface and do not spend model sessions. See [CONTRIBUTING.en.md](CONTRIBUTING.en.md) for the complete local and browser test setup.

## License

This project is available under the [MIT License](LICENSE).

Failed or cancelled groups can be split after a preview: originals return to the queue for fresh independent verification while previous group evidence remains. A complete revised group specification becomes a separate task, preserving changes without guessing their attribution. Task details paginate group lineage and outcomes; a whole-group pass is not individual criterion evidence.

During desktop replacement, admission stays closed for one hour by default after the installer commits the update. If the installer exits early or its process ID is reused by another process, admission recovers with an audit record and tasks remain intact. A hung installer, unknown process status, or window expiry also records recovery and reopens admission. Legacy records without a trusted commit time still recover through the owned desktop restart or explicit lease cancellation.

Queue settings support up to 100 predecessor tasks and a combined ancestry budget of 1000 nodes. All predecessors must merge before a task can start. Cycles, missing nodes and cross-project dependencies are rejected. A failed or cancelled predecessor blocks its dependent for manual review while retaining unrelated prerequisites. Multi-selection survives paging, language changes and live detail refreshes.

Experiment cards compare paired quality, token usage (not currency) and latency, with real/synthetic and task-size cohorts. Unknown usage and zero baselines remain incomparable; observed subgroup losses remain visible. Expand a card to inspect or export its recorded plan, input manifest and evidence. Native tool activity records invocation hashes, status and timing without arguments, source text or command output. Interrupted search retains bounded file/line locations. A started step without a terminal receipt needs investigation and is never automatically replayed. Source reads check cancellation between 64 KiB chunks and search checks every 256 lines; an individual blocked operating-system filesystem call cannot be interrupted by these cooperative checks.

Database diagnostics correlate slow query fingerprints with opaque request/task/run IDs, separating SQL execution from connection waiting and excluding SQL text and bound parameters. Pool wait quantiles include capacity timeouts and declare their process/window scope. Normal metrics do not perform full relationship scans; explicit diagnostics inspect ownership and evidence links, disclosing per-check truncation. Explicit orphan-stage quarantine is transactional and bounded, retains every original column, and does not automatically delete other kinds of evidence.

Settings include redacted change history and safe undo. Only the latest change with matching revision and content can be undone; later project or global changes reject stale undo.

Deployment supports consecutive-success gates and multiple health endpoints. A round counts only when every endpoint confirms the same commit; rollout and rollback use the same rules.

Automatic deployment rollback also requires an explicit backward-data-compatibility declaration; otherwise rollback is blocked and maintainer-provided manual recovery steps are shown.

Execution resources queue model calls, commands and exclusive benchmarks by priority. Requests waiting at least 30 seconds take FIFO precedence; diagnostics include bounded wait samples and cancellation receipts.

Workflow quality and timing shows first independent acceptance and review passes, first confirmed delivery merges, and time to first start for newly created tasks over the last 30 days. Timing includes sample counts. Remote waits enter the window when they end. Run details surface concrete evidence requests from additional high-risk review. A first-round evidence gap still requires verification with new evidence.

Stage budgets accumulate per task across attempts: when a run is interrupted by a crash, upgrade or service stop, consumed preparation and evaluation time is kept, and the next attempt after recovery — including a manual retry — only gets the remainder. Only non-interruption endings such as completion, failure or a stage-deadline block clear it, so a manual retry after those starts with a full budget. Consumed time is checkpointed every 15 seconds, so a hard kill loses at most one interval.

Optional disk and memory low-water admission keeps new tasks queued until resources recover. Both checks default to disabled; when configured, unavailable measurements also defer admission with an explicit reason.

Diff reading folds by file and loads content when expanded. Mobile defaults to wrapping; search opens the matching file, and large diffs locate matches using their actual wrapped layout.

Task details can explain why work has not started, showing prerequisite chains, pause, retry time, working hours, global capacity and resource pressure together. Clearing one condition preserves the others.

Configuration validation shows localized stable reasons and safe field paths. Unknown request errors retain a copyable diagnostic ID for log correlation.

Project and page navigation enter browser history. Back, forward and reload retain the selected project; notification task details can be restored through history, and closing details preserves project and page context.
