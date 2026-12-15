# Server deployment

[简体中文](SERVER.md) | **English**

A Linux server runs code, model execution, checks and delivery. Your personal computer only opens the dashboard and can be turned off. macOS also supports local operation with `python3 scripts/start.py`.

For phones, append `/install` to the configured HTTPS console origin or choose Install on phone in the sidebar. See [Mobile installation and workflow guide](EXPERIENCE.en.md).

## Install and connect

Install Python 3.9+ with venv, Git, authenticated GitHub CLI, a working Docker Engine and systemd user services. The service account needs Docker access. Use a dedicated account; this is a single-user maintenance tool.

```sh
git clone https://github.com/Haoog/Adaptive-RSI.git
cd Adaptive-RSI
gh auth login
bash scripts/install-server.sh
sudo loginctl enable-linger "$(id -un)"
```

The installer builds `adaptive-rsi-worker:local`, creates an isolated Python environment and starts a user service without overwriting existing settings. Lingering keeps it running after SSH logout and across reboots.

Alternatively, install directly from the verified release bundle without cloning (SHA-256 checked; the layout stays compatible with built-in self-updates):

```sh
curl -fsSL https://raw.githubusercontent.com/Haoog/Adaptive-RSI/main/scripts/remote-install.sh | bash
```

Before reinstalling manually, back up state, pause scheduling, let running tasks and background operations finish, and stop the user service. The installers exit before making changes if the service is running, a systemd job is queued, or the default runtime directory is in use. Continue using the built-in updater for installations it manages, and complete any pending update recovery first.

Both installers report the systemd user service state, a bounded health check, and the account's linger status. The health check verifies the build served by a process belonging to the user service. If it cannot confirm the installed build, the installer exits with a nonzero status and leaves the service configuration in place. When persistent operation is needed and linger is disabled, follow the printed command to enable it.

The service listens on loopback only. A source install defaults to port `6090`. For a release install, find the actual port in the service journal's authenticated URL. On your personal computer, substitute the actual port for `6090` below:

```sh
ssh -N -L 6090:127.0.0.1:6090 user@server
```

Run `journalctl --user -u adaptive-rsi` on the server for the authenticated startup URL, then open it in your local browser. The URL contains session credentials; keep it private and note that it stays in the browser history—clear that entry on shared devices. A plain URL displays recovery instructions. If the link may have leaked, choose **Rotate access link** in the console's data and diagnostics dialog: the old link and sessions become invalid immediately, server.json is updated, and the rotation survives restarts.

Register a path **on the server**, or import a GitHub URL. Model connections also use the server's network and authentication; logins from your personal computer are not uploaded. New projects remain paused until models, executable checks and delivery settings are ready.

## Models and project environments

- APIs: add official or compatible connections in the UI. Linux defaults to private 0600 credential files that survive restarts; environment variables and session-only credentials remain available.
- OpenCode: the image includes 1.19.3. Select OpenCode and a provider in the dashboard, then use its supported official authorization or API-key method. Authentication and model discovery can use the worker image without a host CLI. CLI login and global `provider` configuration remain available.
- Codex: the image includes 0.163.0. Start device authorization in the dashboard, then open the official page and enter the one-time code in your personal browser. Credentials are saved to the server service account's `~/.codex/auth.json`. Responses API and compatible connections remain available. See [Account connections](docs/accounts.en.md).
- Dependencies: default checks use `python:3.12-slim`; pull it in advance with `docker pull python:3.12-slim`. For this project, configure the check image with `adaptive-rsi config --project <PROJECT_ID> --json '{"sandbox":{"image":"adaptive-rsi-worker:local"}}'`. Build trusted images with required language tools and cached dependencies for other projects. Downloads belong in trusted environment preparation; check containers have no network.

CLI containers mount only the current workspace and isolated HOME. They do not mount controller data, other projects, evaluator cases, SSH/GitHub credentials or the Docker socket. Read-only roles cannot edit source and Git metadata remains read-only. CLI networking is available for model requests; independent checks and native command tools have no network. CLIs can access the selected model connection credentials they need; this is not confidential-computing protection against arbitrary hostile programs.

The image defaults to the `node` user. Executors already pass explicit `--user` with the service account's host UID/GID and retain a read-only root filesystem, `--cap-drop=ALL` and `no-new-privileges`; the image default does not override these boundaries. Avoid running the service as root. Host Docker administration remains a privileged capability.

The base image defaults to `node:22-bookworm@sha256:63538dfe497cc29dfafdda25ada09b46db68a3f4cc205abf1f5d6bf0913f3384`, pinning a multi-platform OCI index so Docker selects the matching platform. Verified on 2026-10-25 against the official Docker registry's [`library/node:22-bookworm` manifest](https://registry-1.docker.io/v2/library/node/manifests/22-bookworm): SHA-256 hashes of the raw JSON fetched by tag and digest both matched `Docker-Content-Digest`. The index includes `linux/amd64`, `linux/arm/v7`, `linux/arm64/v8` and `linux/ppc64le`; the amd64 and arm64 child manifest hashes and lengths were also verified. `docker buildx imagetools inspect node:22-bookworm` returned the same index digest.

The worker image supports `linux/amd64` and `linux/arm64`. Its CLI manifest and npm lockfile live in [deploy/worker-cli](deploy/worker-cli). The build uses `npm ci --ignore-scripts` to install locked direct and transitive dependencies, including platform-specific optional packages. Codex uses its npm launcher. OpenCode uses the locked native binary directly, with the baseline package on amd64 for compatibility with CPUs without AVX2. Both commands are available in `/usr/local/bin`. The image build checks both versions offline as `node`, and the source installer checks them again with the service account's UID/GID.

The legacy `CODEX_VERSION` and `OPENCODE_VERSION` build arguments now assert the locked versions. Omit them or keep passing values that match the manifest. A mismatch fails the build. To upgrade a CLI, edit its exact version in `deploy/worker-cli/package.json` in a clean checkout. Update the lockfile using npm 11.20.0, which generated the current lockfile, and commit both files together. Check that the lockfile still includes the optional packages and integrity hashes for both Linux architectures, build and check both platforms, then run the Linux CLI integration tests.

```sh
npm --prefix deploy/worker-cli install --package-lock-only --ignore-scripts --include=optional --no-audit --no-fund --registry=https://registry.npmjs.org
```

The CI Linux job builds `linux/amd64` and loads the image as `adaptive-rsi-worker:local`. The build step logs the resulting `ImageID`. The source installer prints the local image ID and platform. To check the loaded image, run `docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' adaptive-rsi-worker:local`. To update the base, verify the multi-platform digest against the official registry, then rebuild with `docker build --build-arg NODE_IMAGE='node:22-bookworm@sha256:ACTUALLY_VERIFIED_DIGEST' -f deploy/Dockerfile.worker -t adaptive-rsi-worker:local .`. Custom check images can use verified digest references in `sandbox.image`.

## HTTPS domain access

Configure a reverse proxy (see [Caddyfile](deploy/Caddyfile.example)) and add to `~/.config/adaptive-rsi/server.env`:

```sh
ADAPTIVE_RSI_PUBLIC_URL=https://rsi.example.com
```

Restart with `systemctl --user restart adaptive-rsi` and use the new authenticated startup URL. The public endpoint uses HTTPS while the app stays on loopback. Host, Origin, session-cookie and CSRF checks remain enforced; domain cookies use `Secure`. Do not expose model executor services or Docker APIs publicly.

The Caddy example sends `Strict-Transport-Security: max-age=31536000` at the HTTPS edge, instructing browsers to prefer HTTPS for the following year. Consider `includeSubDomains` or preload only after every subdomain supports HTTPS. The application's local HTTP listener does not send HSTS.

Authentication failures share a 60-second window per listener: the first 30 retain the existing 401 response; later API requests receive 429 with `Retry-After` and the distinct `session_required_rate_limited` code, while opening `/` or `/index.html` still returns the recovery login page so unrelated traffic cannot hide the only recovery path. Valid cookies or startup links always permit login, API access and health checks, unaffected by the limit. Visitors behind a proxy share the failure counter; forgeable forwarded-IP headers do not establish identity. Host/Origin/CSRF rejections and session failures share at most one security audit per minute, with fixed reasons and a suppressed count, excluding URLs, tokens, cookies and request bodies. `/api/health` retains Host and cookie authentication.

API exceptions return fixed messages or allowlisted machine error codes, keeping filesystem paths, credentials and upstream response bodies out of exception responses. Session rotation atomically saves a private file before updating memory; failed persistence keeps the existing session valid.

## Operations and data

```sh
systemctl --user status adaptive-rsi
systemctl --user restart adaptive-rsi
systemctl --user stop adaptive-rsi
journalctl --user -u adaptive-rsi -f
```

State defaults to `~/.local/share/adaptive-rsi`; clones live beside it in `adaptive-rsi-projects`. Back up state, private credentials and projects without committing them to GitHub. The existing supervised updater handles runtime upgrades; the user service tracks replacement processes and failed starts attempt restoration. Rebuild execution images separately. Active tasks keep their frozen configuration.

Backup downloads retain cookie authentication, accept files up to 1 GiB and allow at most two concurrent transfers. Binary responses stream in 64 KiB blocks, with a 30-second write timeout and a 120-second total transfer budget; JSON chunks retain their 512 KiB maximum. Symlinks and non-regular files are rejected. Interrupted downloads close the connection; use the service account to back up local state when these limits are exceeded.

Project inspection and Issue sync are the only schedules, both hourly by default. Findings, calls, task duration and changed-file counts have no quotas; pause and cancellation remain available. Bounded logs, network request timeouts and container boundaries protect implementation resources without limiting the number of findings or tasks.
