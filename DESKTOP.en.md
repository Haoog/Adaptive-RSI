# Desktop App

[简体中文](DESKTOP.md) | **English**

The desktop app uses Tauri 2 and a bundled Python runtime. No separate Python installation is needed. UI assets ship locally; authenticated API requests use a native bridge rather than loading a remote dashboard.

## Lifecycle

- Opening the app starts its local service with projects paused. Connect a model, then explicitly click Start for a project.
- Closing the window hides it to the menu bar. Already-started projects continue.
- Choosing Quit stops only the app-owned service, preserving projects, settings and records. Reopening requires Start again.
- An existing independent local service is attached without pausing projects or stopping it on app exit.
- Use the runtime-machine button to paste an authenticated HTTPS server URL. Connections last for this app process only. Server tasks do not depend on the desktop window. The current contract is API v2; capability negotiation retains supported operations with older services.

State remains in `~/.local/share/adaptive-rsi`; `ADAPTIVE_RSI_HOME` selects a separate directory. Do not run different versions against the same directory simultaneously. Upgrade an older existing service first.

## Connect to a server through an SSH tunnel

If your server generates an authentication URL such as `http://127.0.0.1:6090/?token=…`, run the following command in Terminal on your Mac. Replace `user@server` with your SSH login:

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:6090:127.0.0.1:6090 user@server
```

Keep the SSH session running in Terminal. Open the runtime-machine menu at the top right of the desktop app, change **Server connection method** from **HTTPS** to **SSH tunnel**, paste the full HTTP authentication URL, and click **Connect server**. This mode accepts HTTP only at the literal address `127.0.0.1` and uses the forwarding you have already set up.

If the authentication URL uses a different port, replace both instances of `6090` with that port so the local listener matches the URL and forwards to the runtime's loopback port on the server. The authentication URL contains session credentials. Retrieve it privately from the server logs and share it only through a private channel.

The connection dialog shows address validation and connection progress. The address is read-only while the request is pending and remains available to edit after failure. If the local service fails to start or disconnects, choose **Open local log directory** in the recovery dialog. The directory keeps `runtime.log` and the previous run’s `runtime.log.1`.

## Records and Usage

Real call records are grouped by task, including failures and retries. Filter by project, dates, model/task search, and inspect details. Background checks and connection tests are identified separately. Missing usage is unknown, not zero; missing historical input/output/cache fields cannot be reconstructed. Model time is summed call duration, not task wall time. Daily buckets and date ranges follow the browser timezone. Estimates prefer frozen input, output and cache prices, falling back to blended pricing when components are incomplete. Unpriced calls are disclosed; estimates do not represent bills or impose quotas.

## Adaptive RSI desktop

Build the preview from the repository root. [Start the runtime from source](README.en.md#run-from-source) and open its authenticated link. Visit `/desktop/` in the same browser using the same host and port. The original console remains at `/`.

```sh
npm ci --ignore-scripts --prefix desktop/ui
npm run --prefix desktop/ui build
```

Native builds include the new desktop and advanced console by default. After installing the dependencies below, use `RSI_DESKTOP_UI=classic npm run --prefix desktop build` to bundle the original console alone.

1. Choose an implementation model, then select a preset to fill the five rows. Balanced and Deep flagship prefer another model family or engine for independent review. Fast saver favors local, lower-cost or lightweight models for discovery and self-evolution. You can save a single model for all five roles. Discovery checks executable paths, three fixed loopback catalogs and the presence of environment variables. Catalog entries and CLI aliases do not verify account access.
2. Use the title bar model picker to edit global defaults or the current project. In each row, choose an engine, select or type a model ID, set effort and optionally expand the fallback. Edits show **Customized**. Applying a preset again refills all rows and clears fallbacks. Select a primary or fallback route, check the target below and use **Verify connection (may incur charges)** to test that route. **Use configuration** saves all five rows against the original revision without inference. Other scopes and delivery permissions stay intact. Press ⌘K or Ctrl+K to search projects, views, presets or actions. Use arrows and Enter to select, and Esc to close.
3. Add a Git root from the project sidebar. In a browser or over remote HTTPS or an SSH tunnel, enter the absolute repository path on the server. Local folder selection and drag-and-drop require a native desktop connection confirmed to be local. New projects stay paused. The queue shows model access, checks and wait reasons. **Run this task once** preserves maintenance settings. On paused projects the grant applies to one unchanged goal in the current process. Claiming it consumes the grant. Pausing again or restarting revokes pending grants. **Start continuous maintenance** enables queued work and scheduled inspections. Runs may incur model charges.
4. Expand the execution tape to see stages, tool events in pages of 512 and actual model calls. Inspect checkpoint snapshots at their recorded times. CLI session records cannot reproduce internal process steps. The learning strip counts drafts, confirmations, references and production guardrail stops for the run. The project stream reports queue changes, task transitions and global model or settings updates. Disconnections trigger polling. A full refresh that catches up with the event cursor clears the connection gap. Connected clients check versions every minute. Truncated tool history or incomplete calls still carry a gap indicator.
5. Load more approvals, ready policies, PR takeovers, blocked tasks, knowledge reviews and learning drafts from the quiet inbox. **Review changes** compares files, acceptance evidence and review findings. After a replay, check the new base, replay commit and matching results. Approval is unavailable when a patch cannot be read or verified, exceeds the 2 MiB preview limit, or a remote receipt is being reconciled. Large patches remain available for download in chunks. For sensitive paths, inspect the hash and changes, enter a reason, and select **Confirm review and rerun checks**. This permits checks only. Auto-merge permission and remote merge confirmation have separate indicators. Publication and retry jobs on paused projects wait for resumption.
6. The lineage film arranges lessons by origin and record time. Select a node to trace its upstream and downstream evidence. Confirm, edit or dismiss drafts, revoke knowledge with a reason, or review replay evidence to promote a guardrail one tier at a time. Enforcement requires a complete replay and independent human confirmation.
7. The repository section groups Git activity, associated failures, confirmed knowledge and deterministic guardrails by directory. Hatching marks missing path evidence. The routing gauge displays five roles and their fallbacks. Seven-day call and pricing totals come from runtime records. The unpriced share uses call counts. Missing first response measurements are marked as unrecorded. The native tray tracks active runs, PR takeovers and the latest result for the current project.
8. The native desktop sends system notifications for new approvals, blocked tasks, unresolved settlements and PR takeovers in the current project’s inbox. Existing items load silently when the window has focus. Each project, task and state is announced once, with at most three attempts per 60 seconds. Additional items remain in the inbox. Click a notification to open the task or review in its project.
9. Choose **Export diagnostics** in the app menu or command palette. Review the redacted summary and full JSON, check the consent box, then select **Export JSON**. Expired snapshots or changed content require a fresh preview and confirmation. With older services that lack snapshots, the desktop saves the reviewed text directly. **Open local log folder** opens a separate folder. Logs are excluded from the export.

The desktop enables queue, single-task execution, candidate review and settlement reconciliation according to the runtime’s advertised capabilities. Without queue or single-task support, new goals follow existing maintenance settings. If model discovery fails, you can continue working with projects and tasks and retry discovery separately.

**Claude Code and pi CLI** run with a temporary HOME, default effort and separate credentials. Install the chosen CLI on the runtime or in its Docker worker image. Set `CLAUDE_CODE_OAUTH_TOKEN` for `claude_code` or `PI_ANTHROPIC_API_KEY` for `pi`. The pi adapter uses the Anthropic provider and plain model IDs. Suggested IDs are unverified. Each invocation is tracked as a CLI session. pi token usage is unknown in print mode.

Select the Claude Code or pi card to inspect the executable, credential presence and eligible roles, run a potentially billable probe or toggle controlled writes globally. Both start read-only. Use the title bar to assign individual read roles. To permit implementation, explicitly set `cli_writes.claude_code` or `cli_writes.pi` to `true` in the runtime configuration. The worker checks the private snapshot and CLI tool restrictions before enabling file editing. Failed write sessions cannot switch routes. Existing scope, verification and publication gates still apply.

The run detail endpoint `/api/run` includes the latest 256 graph checkpoints, a truncation flag and active interrupts. A replay copies unchanged evidence references. A changed acceptance contract requires fresh verification. Switching conversation branches leaves files intact. An interrupt receipt cannot publish a candidate.

## Build

Official releases include a macOS ARM64 installer named `adaptive-rsi-version-macos-arm64-adhoc.dmg` and its `.dmg.sha256` checksum on GitHub Releases. Installation on other platforms has not been verified; the local runtime is not supported on Windows yet.

```sh
# Requires Node.js, Rust, uv and platform-specific Tauri build dependencies
npm ci --prefix desktop
npm ci --ignore-scripts --prefix desktop/ui
npm run --prefix desktop build
# Development
npm run --prefix desktop dev
```

`npm run` uses uv to obtain and run the pinned Python 3.12 release, so a system `python3` is optional. The build records the engine's Python dependencies before installing build tools such as PyInstaller, then packages the engine as a standalone process. The app version comes from the Python package. Bundles are under `desktop/src-tauri/target/release/bundle/`.

Current public installers use local ad-hoc signatures, so macOS may show a security warning. Publishers can follow [macOS notarized candidate acceptance](RELEASING.en.md#macos-notarized-candidate-acceptance) for a separate Developer ID candidate and its first launch on a clean Mac. The desktop updater signature independently verifies the archive and version. Server source hot-updates are disabled for an app-owned engine to prevent UI/engine version mismatch. Replacing the app preserves its data directory.

## Software updates

**Local desktop client** and **Backend service in the current runtime** have separate check controls and results. Independently running local or remote backends use the service check. The bundled backend updates with the desktop client, so its separate check and install controls are disabled.

Check for updates from the new desktop’s app menu or command palette. The desktop first checks for a **Signed update**. After download and signature verification, select **Restart and update** to confirm installation. An owned runtime stops admitting new tasks and waits for active work to finish. The new app checks its bundled engine version before resuming. You can cancel during download or while waiting. The advanced console also offers automatic installation when tasks are idle.

**Manual DMG download** appears only on macOS when the signed updater command, public key or platform support is missing. Install the downloaded DMG manually. Network, signature verification and authorization failures show an error and never trigger a switch to DMG.

Changing update mode, version scope, or install window increments the local authorization revision and revokes a waiting installation while it can still be cancelled. Stale authorization cannot cross the replacement boundary. Before installation, a transaction is persisted in a private directory with source and target versions, artifact and signature digests, authorization revision, and install window. After restart, `pending` becomes `succeeded` only when the app matches the target version, its bundled engine matches, and the local service is healthy. Version or health failures become `failed`. On Windows, which has no bundled runtime, the attempt remains `pending` while health evidence is unavailable. An external installer handoff error is recorded as `failed`. The exported `receipt_version:2` uses the running version’s successful receipt as `transaction` when available and otherwise reports the latest pending or failed attempt. It includes `transaction_error` if the receipt is unavailable. Before a later attempt begins, the app archives the previous terminal receipt in `update-receipts/update-receipt-<operation_id>.json` under its app data directory.

Run `python3 -B scripts/upgrade_harness.py --stage signing receipt authorization` for disposable-key signature, receipt, and authorization checks. `--stage isolation --app <built-artifact.app>` verifies a private copy and refuses an installed app. The harness currently covers `staging_only`: real signed N→N+1 replacement still needs a release environment. `--require-complete` exits nonzero until real replacement has been exercised.

Publishers must configure the updater signing key and publish matching manifests and artifacts. Builds without a public key provide the manual download link. Existing desktop versions require one manual installation of an updater-enabled build. App replacement preserves the data directory; independent and remote runtimes are not replaced by the desktop updater. Real signing, notarization, and cross-version upgrades still require release-environment acceptance.
