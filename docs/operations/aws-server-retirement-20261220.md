# AWS 服务器退役与运维经验沉淀

记录日期：2026-12-20（Asia/Shanghai）

## 结论

Adaptive-RSI 的生产代码已经沉淀在 GitHub。EC2 服务器上的仓库停留在较早提交，主要价值集中在仓库外的 `/home/ubuntu/rsi-ops/` 运维目录、队列记录、审计材料和运行经验。

本文件用于关闭这台 EC2 前的资产对账和经验沉淀。它不是服务器备份，也不包含凭据、模型登录状态、原始运行日志或完整 worktree。

## 2026-12-20 对账结果

| 项目 | 结果 |
|---|---|
| GitHub 仓库 | `Haoog/Adaptive-RSI` |
| GitHub `main` | `ce61cc56c3012e89125847fcfdd0af15dd44ad86` |
| 服务器分支 | `main` |
| 服务器提交 | `2d0ef2711fad04cfb7c9093e2adbc6fe65ab8e9c` |
| 服务器提交时间 | 2026-11-25 23:53:45（UTC+8） |
| 服务器相对 GitHub | 落后 1 个提交，工作区干净 |
| GitHub 开放 PR | #587，分支 `feat/continuous-optimization-20261215` |
| 服务器运维目录 | `/home/ubuntu/rsi-ops/`，约 919 MB |
| 运维目录最近活跃记录 | 2026-11-14 左右 |
| 当前队列 | 17 个待处理、33 个 hold、687 个 done、85 个 failed |
| 当前运行进程 | `magpie serve` 仍在，未发现循环任务进程 |
| 停止标记 | `/home/ubuntu/rsi-ops/STOP` 存在 |
| 敏感配置 | `/home/ubuntu/.config/adaptive-rsi/server.env`，权限 600 |

## 服务器上哪些内容不在 GitHub

以下内容位于仓库外，不能通过 `git clone` 恢复：

- `rsi-ops/loop.sh`、`pr-janitor.sh`、`keeper.sh` 等运行脚本
- `queue/`、`queue/.hold/`、`queue/failed/` 和 `queue/done/`
- `runs/` 中的 prompt、退出码、审计和 PR review 记录
- `preserved/`、`patches/`、`artifacts/` 中的未合入补丁和实验材料
- `staged-guard/` 的隔离与守门实验
- `repros/`、`worktrees/` 中的历史复现和工作树
- `CONTINUATION-20261112.md`、`README.md`、`plan-prompt.md` 等运维说明
- 模型配置备份、路由备份、历史脚本和网关运行材料

这些内容不能整体直接提交到公开仓库。它们包含原始日志、模型调用痕迹、可能的账号信息、重复 worktree 和体积较大的历史材料。

## 应沉淀为长期经验的内容

### 1. 自动化循环的安全边界

- 默认只推送分支并创建 PR，不自动合并 `main`。
- 每轮使用独立 worktree，避免多轮任务互相污染。
- 任务由人工写入队列，不开启开放式自动找活，避免无限消耗额度。
- 任务失败后停止循环，先保留失败证据，再决定是否重试。
- `STOP` 文件是低成本的人工紧急停止入口。
- 发布、合并、关闭 PR 等不可逆动作必须有独立证据和人工确认。

### 2. 证据和状态管理

- 不能把 SSM 在线、进程存在或界面显示“工作中”当成任务完成证据。
- 必须区分远端事件时间、本地观察时间和任务实际完成时间。
- PR review 要按目标 PR、目标提交和 review 身份核对，不能只按时间或数量判断。
- 分页读取必须遵循服务端的下一页信号，不能把满页误当成还有下一页。
- 部分读取、超时和身份不匹配应保留为失败状态，让任务可重试，不能当成空结果。
- 失败记录和 hold 记录有价值，清理前要先确认它们已被归档或转化为项目文档。

### 3. 服务器与本机的边界

- 服务器循环、队列、日志、systemd 配置和模型登录状态不会随 Git clone 迁移。
- 本机桌面运行时、GitHub Actions 和 EC2 上的运行时不是同一个环境。
- 服务器上的局域网 provider 地址不能假定在 EC2 可达。
- 关闭旧机器前必须把运维资产单独导出，不能只保存项目代码。

### 4. 关闭服务器前的最低检查

1. 保存 GitHub `main`、开放 PR、未合并分支和最近 CI 状态。
2. 保存服务器 HEAD、工作区状态和 `rsi-ops` 文件清单。
3. 归档 `queue/`、`preserved/`、`patches/`、`artifacts/`、`staged-guard/` 和关键失败记录。
4. 将原始日志、模型配置和运行 prompt 放到受控的私有备份中，不放入公开 Git 仓库。
5. 确认没有未提交代码、未推送分支、未完成任务或依赖该实例的外部 webhook。
6. 单独核对 EC2 的 EBS 卷、快照、Elastic IP、SSM 和账单资源。
7. 停止 `magpie serve` 及其他常驻进程，复核没有新的运行记录产生。
8. 最后再停止并删除实例。是否删除 EBS 和释放公网 IP，应根据备份和账单需要单独决定。

## 本次决策

- 代码同步以 GitHub `main` 为准，不用服务器的旧提交覆盖 GitHub。
- `rsi-ops` 不整体进入公开仓库。
- 经验、资产清单和退役流程进入本仓库文档。
- 原始运行证据和可能含敏感信息的材料进入私有归档，完成校验后才可删除服务器。
- 在 AWS 控制面完成 EBS、快照、Elastic IP、SSM 和账单核对前，不把“删除实例”视为完整退役。

## 审计边界

本记录基于本机工作树、GitHub API、SSH 只读检查和服务器文件元数据。没有执行项目测试，没有修改服务器，没有读取或复制 `server.env` 内容，也没有把原始日志提交到仓库。服务器到 GitHub 的版本差异已按提交 SHA 核对。AWS CLI 因本机当前没有可用凭据，未能完成账户侧资源和账单核对。
