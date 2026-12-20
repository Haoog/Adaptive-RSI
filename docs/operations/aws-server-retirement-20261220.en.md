# AWS Server Retirement and Operational Knowledge

Recorded on 2026-12-20, Asia/Shanghai.

## Conclusion

Adaptive-RSI production code has been preserved in GitHub. The EC2 checkout is stale, while the remaining value is concentrated in the out-of-repository `/home/ubuntu/rsi-ops/` directory, queue records, audit material, and operational decisions.

This document records the pre-retirement inventory and reusable operating knowledge. It is not a server backup. It contains no credentials, model login state, raw run logs, or complete worktrees.

## Reconciliation on 2026-12-20

| Item | Result |
|---|---|
| GitHub repository | `Haoog/Adaptive-RSI` |
| GitHub `main` | `ce61cc56c3012e89125847fcfdd0af15dd44ad86` |
| Server branch | `main` |
| Server commit | `2d0ef2711fad04cfb7c9093e2adbc6fe65ab8e9c` |
| Server commit time | 2026-11-25 23:53:45 UTC+8 |
| Server relative to GitHub | One commit behind, clean worktree |
| Open GitHub PR | #587, branch `feat/continuous-optimization-20261215` |
| Server operations directory | `/home/ubuntu/rsi-ops/`, about 919 MB |
| Last observed operations activity | Around 2026-11-14 |
| Current queue | 17 pending, 33 held, 687 done, 85 failed |
| Current process | `magpie serve` remains, no loop process observed |
| Stop marker | `/home/ubuntu/rsi-ops/STOP` exists |
| Sensitive configuration | `/home/ubuntu/.config/adaptive-rsi/server.env`, mode 600 |

## Content that is not in GitHub

The following content lives outside the repository and cannot be restored by `git clone`:

- Runtime scripts such as `loop.sh`, `pr-janitor.sh`, and `keeper.sh`
- `queue/`, `queue/.hold/`, `queue/failed/`, and `queue/done/`
- Prompts, exit codes, audits, and PR review records under `runs/`
- Unmerged patches and experimental material under `preserved/`, `patches/`, and `artifacts/`
- Isolation and guard experiments under `staged-guard/`
- Historical reproductions and worktrees under `repros/` and `worktrees/`
- Operations notes such as `CONTINUATION-20261112.md`, `README.md`, and `plan-prompt.md`
- Model configuration backups, route backups, historical scripts, and gateway material

This content should not be copied wholesale into a public repository. It may contain raw logs, model-call traces, account information, duplicate worktrees, and large historical artifacts.

## Knowledge worth keeping

### 1. Safety boundaries for automation

- Push branches and open PRs by default. Do not merge `main` automatically.
- Use one isolated worktree per iteration to prevent cross-iteration contamination.
- Human-authored queue entries are safer than open-ended automatic task discovery.
- Stop after a task failure, preserve the evidence, and decide about retry separately.
- A `STOP` file provides a low-cost emergency stop mechanism.
- Irreversible actions such as publishing, merging, or closing a PR need independent evidence and human confirmation.

### 2. Evidence and state management

- SSM online, a live process, or a “working” label is not completion evidence.
- Separate remote event time, local observation time, and actual completion time.
- Match PR reviews to the intended PR, commit, and review identity rather than relying on time or counts.
- Follow the server-provided pagination signal. A full page does not prove that another page exists.
- Preserve partial reads, timeouts, and identity mismatches as retryable failures instead of empty results.
- Failed and held records are valuable. Archive or convert them into documentation before cleanup.

### 3. Server and workstation boundaries

- Server loops, queues, logs, systemd configuration, and model login state do not migrate with Git.
- The desktop runtime, GitHub Actions, and EC2 runtime are different environments.
- A private-network provider address cannot be assumed reachable from EC2.
- Before retiring a machine, export operations assets separately from project source code.

### 4. Minimum retirement checklist

1. Save GitHub `main`, open PRs, unmerged branches, and recent CI status.
2. Save the server HEAD, worktree status, and an `rsi-ops` file inventory.
3. Archive `queue/`, `preserved/`, `patches/`, `artifacts/`, `staged-guard/`, and important failed records.
4. Put raw logs, model configuration, and run prompts in a controlled private backup, never in the public Git repository.
5. Confirm that no uncommitted code, unpushed branch, unfinished task, or external webhook depends on the instance.
6. Separately check the EC2 EBS volume, snapshots, Elastic IP, SSM, and billing resources.
7. Stop `magpie serve` and other resident processes, then verify that no new run records appear.
8. Stop and delete the instance last. Decide separately whether to retain the EBS volume and release the public IP.

## Decisions for this inventory

- GitHub `main` is the source of truth for project code. Do not overwrite it with the stale server checkout.
- Do not place the whole `rsi-ops` directory in the public repository.
- Keep the inventory, operational knowledge, and retirement procedure in repository documentation.
- Keep raw evidence and potentially sensitive material in a private archive. Delete the server only after that archive is verified.
- Do not treat instance deletion as complete retirement until EBS, snapshots, Elastic IP, SSM, and billing resources have been checked in the AWS control plane.

## Audit boundary

This record is based on the local worktree, GitHub API, read-only SSH checks, and server file metadata. No project tests were run. The server was not modified. The contents of `server.env` were not read or copied. Raw logs were not committed. The server-to-GitHub version difference was checked by commit SHA. AWS CLI could not complete account-side resource and billing checks because the local machine currently has no usable AWS credentials.
