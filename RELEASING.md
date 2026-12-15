# 发布、部署与用户更新

**简体中文** | [English](RELEASING.en.md)

本仓库的日常主线合并只累积改动，不自动增加版本号或推送用户更新。明确启动稳定批次发布后才准备版本 PR；只有版本补丁检查、完整验证和 GitHub 必需检查及评审全部满足，才按正常分支保护合并并发布正式 GitHub Release。构建插件本身没有推送或发布副作用。发布产品不代表已经部署任何用户服务器。

## 本仓库的版本与发布

`.github/workflows/release.yml` 的主线触发仅识别已经核验的机械版本提交并继续正式发布，普通代码合并不创建版本 PR。准备好一批稳定改动后，在 Actions 手动运行该流程，勾选 `prepare_release`；默认版本级别固定为 `patch`，因此 `0.5.1 → 0.5.2 → 0.5.10` 都只改变末位。只有明确进入新的产品阶段时，才同时选择 `minor` 或 `major` 并勾选 `new_product_stage`；缺少这项确认会被脚本拒绝。缺省不勾选 `prepare_release` 时不准备新版本。此前的 `release:*` PR 标签不再触发发版或决定级别。自动测试、版本 PR 门禁、打包和正式发布保持自动化；这个节奏只约束本仓库，不修改受管项目的交付授权。

四处版本为 `plugin.json`、`pyproject.toml`、`adaptive_rsi/__init__.py`、`update.json`，中英文 `CHANGELOG` 的 `Unreleased` 内容移入相应版本；提交标题使用中文。

版本 PR 的分支包含目标版本和主线 SHA。主线更新后，系统仅在确认旧 PR 完全等于可重建的机械版本补丁时关闭旧 PR，并针对新基线创建一个替代 PR；发现人工改动会阻断。重复触发会复用同一 PR；关闭的相同 PR 不会自动重开。本地执行 `PREPARE_RELEASE=true GITHUB_REPOSITORY=Haoog/Adaptive-RSI python3 -B scripts/release.py prepare` 只请求可信 `main` 上的 `release.yml`，不在本地创建版本 PR 或写 Checks 回执；本地登录需要 Actions 触发权限。Actions 统一在串行锁内准备 PR，并针对精确 SHA 触发专用验证，不能再用普通 Desktop 检查后手动合并代替。写入版本 PR 和回执的权限只由可信工作流持有。

准备脚本按专用运行标题中的 PR/SHA 查找已有运行：活跃或成功的运行会复用，已失败运行返回同一个 run 的 `gh run rerun` 命令。发出 dispatch 前先创建并读回独立回执；请求结果不确定且尚未查到运行时报告 `dispatch_unknown`，停止自动重发，维护者先在 Actions 对账。该回执不表示验证通过。所有标准准备入口都进入同一个远端串行锁，避免两个本地入口同时创建回执和触发验证；不要绕过 CLI 直接调用内部准备函数。GitHub 对尚未开始的并发请求仍可能进行合并或替换，不承诺每个重复点击都独立执行。

默认 `GITHUB_TOKEN` 创建的 PR 不会自动触发 `pull_request` 检查；GitHub 仍会为版本 PR 生成一个不含任何作业的失败「项目检查」run，这是预期产物，不代表检查失败。因此准备流程明确触发可信主线的 `release-verify.yml`：独立核对 PR 的仓库、目标分支、精确 SHA，并从基线重新生成六个文件的预期补丁；之后运行完整测试、浏览器检查和 ZIP/wheel 安装升级 smoke。独立报告作业使用 `checks:write` 在该精确 PR SHA 写入正常 `verify` 检查；准备作业只写独立的中立 dispatch 回执。执行候选的检查作业只有读取权限，不接收写入 token。合并使用 `--match-head-commit`，没有管理员绕过；必需人工批准、检查失败或冲突会阻断。

版本 PR 验证及正式发布回退重建均在 macOS、Python 3.12 环境中，针对各自检出的精确 SHA，通过 `scripts/test_parallel.py` 完整发现 Python 测试，按模块测试数量均衡分配到最多四个独立子进程；不按平台过滤，保留 Darwin 测试。分组选择器须与发现的测试逐项一致且无重复，任一组失败都会阻断后续步骤。回退发布将 Python 全量、完整 Node 检查、浏览器和桌面构建拆为独立并行作业，发布必须等待四项全部成功；可信产物复用成功时才允许跳过这些回退作业。源树与资产字节核对、浏览器检查、桌面构建和最终安装及升级 smoke 均保留。测试运行器的递归护栏与[事故记录](docs/validation/test-runner-recursion-20261028.md)不因提速而放宽。

机器人合并后，专用验证的 merge 作业在确认 `main` 已指向合并提交、且验证产物已上传后，显式 dispatch 正式发布入口；保留 `workflow_run` 作为候选触发，但不再依赖它，因为由 `GITHUB_TOKEN` 启动的运行不保证产生该事件。复用前仍核对产物所属运行、精确源树和完成/未失败状态；已存在的产物可来自仍在收尾的同一验证运行，查询不会凭空接受缺失资产。版本 PR 的验证作业记录精确源树、每个资产的 SHA-256，并使用 GitHub 原生 artifact attestation 签发构建来源；正式发布先查找同一源树的未过期证明，核对可信签名工作流、源 ref、源 digest、proof、校验和、DMG 内应用签名及 bundled engine，再在隔离状态目录实际启动 ZIP 服务、检查版本与状态保留。squash 合并后的提交 SHA 与 PR SHA 不同，因此复用条件是文件树完全一致；没有证明、证明无效、源树变化或任一步复验失败时自动回退到完整重建。正式发布无论复用还是重建都执行最终 smoke，不因复用跳过安装验证。存在旧版正式 wheel 时，还实际安装旧 wheel 再升级新 wheel；首次发布没有旧 wheel 时明确记录只执行安装及重复安装检查，不将其称为跨版本升级。正式发布作业只使用同一次验证上传的资产，先创建固定标签和草稿、完整上传后转为正式 Release。已有标签指向其他提交或已有正式资产不一致时停止，绝不移动标签或替换正式资产。ZIP 时间与权限固定，wheel 设置 `SOURCE_DATE_EPOCH`，支持同提交重试对账。

smoke 可使用可选的 `GH_TOKEN` 读取本仓库固定的官方 latest Release API；工作流为这一步提供仅读权限的 token。该请求拒绝所有重定向，资产下载不携带 token；只有 API 的 404 表示暂无正式版本，403 限流及其他错误仍阻断验证。

普通 PR 的 Desktop 工作流按路径选择验证深度：仅 `adaptive_rsi/**` 变化时构建并实际启动 bundled engine；`desktop/**`、打包脚本、`pyproject.toml` 或发版工作流变化时执行 Rust 测试、Tauri 构建、应用签名、DMG 及包内 engine 验证。手动触发和正式发版始终执行完整构建。npm、Playwright、uv、pip、Docker BuildKit 和 Cargo 缓存只保存公开构建输入，键或作用域包含对应 lockfile、`pyproject.toml` 或 Dockerfile，不缓存凭据、运行状态或用户数据。

纯机械版本 PR 由可信基线上的分类器核对完整补丁、文件类型、权限和生成分支身份后，普通 Desktop 工作流跳过重复打包，桌面包由专用 `release-verify.yml` 构建。版本候选夹带其他改动时仍完整构建。普通 CI 在版本路径只生成 `version_metadata_summary`，不能提供正常必需的 `verify` 成功结果；该结果必须由专用流程在精确 PR SHA 上完成全部门禁后写入。

`CI timing evidence` 在普通检查、Desktop、专用验证或发布结束后，使用默认分支的只读脚本采集各 attempt、job 和 step，生成 Actions summary 和 JSON artifact，不执行被测分支代码、不读取日志。发布内部还保留携带 `release_path` 与 `artifact_reuse_reason` 的报告，区分候选可复用、缺失、过期、不可信及查询错误，并记录实际 `reuse`/`build` 结果。等待指标区分依赖/调度与 runner 分配加启动估计；缺时间戳保持 `unknown`，跳过作业为 `not_requested`，分配失败仅按真实 annotation 标注，不依据约十五分钟的时长推断执行超时。报告采集故障不改变源工作流的验证结论。

按历史时间窗汇总复用和回退，或按 run/attempt 复查指定验包样本，可用 `scripts/release_path_metrics.py`。用法、计时口径和已完成运行的样本见[发布复用路径实测](docs/validation/release-paths-20261123.md)。

可在 Actions 手动运行 `ci-metrics.yml`，传入一个已存在的 `run_id`，进行不创建版本、不发布的受控采集。提速后的端到端耗时和产物复用成功率仍需下一次真实版本记录；不能把 DAG 并行或合成测试当作已测得的发布提速比例。

GitHub 必须允许 Actions 创建 PR，并允许既定工作流申请对应仓库权限；禁用这些能力时流程会明确失败，不假设已配置额外 PAT。仓库管理员仍应维护必需检查与评审规则。标签和工作流文件应纳入规则保护。

## 受管项目的发布与部署授权

新项目默认只保留本地候选，不授予 PR、合并、发布或部署权限。本仓库维护授权也不传递给其他项目。项目面板先列出该项目 GitHub 上已存在、满足契约的工作流；用户选择并授权后，系统把默认分支当时的提交固定为 `rsi-workflow/<完整SHA>` 标签。此操作只保存所选发布或部署授权，不改变 PR 模式和自动合并开关。

`delivery.release` 与 `delivery.deploy` 都有 `enabled`、`workflow`、`ref`、`sha`。工作流路径固定为 `.github/workflows/*.yml` 或 `.yaml`；ref 必须是指向预先信任 commit 的轻量标签。高级用户可手动配置同样的固定目标。工作流必须使用以下契约，现成模板见 [rsi-delivery-workflow.example.yml](scripts/rsi-delivery-workflow.example.yml)：

- 顶层 `run-name: ${{ inputs.rsi_operation_id }}`。
- `workflow_dispatch.inputs` 中必须有 `rsi_operation_id` 和 `rsi_sha`，均为 `required: true`、`type: string`。
- 只发布或部署输入的完整 `rsi_sha`，目标端持久化 `rsi_operation_id`，对同一操作的重试保持幂等。
- 目标、命令和 secrets 由维护者事先配置在既定工作流及 GitHub environment；模型不能生成任意命令、选择 secrets 或自行授予发布权限。模板默认失败，配置真实目标后才可使用。

工作流文件必须事先位于该仓库默认分支；控制器不会将模型候选自动变为受信任的工作流。主线正常门禁及合并后验证通过后，控制器才使用封存授权触发它，传入实际合并 SHA。每次发出外部操作前都重查项目、仓库、工作流标签、暂停、取消和当前授权；撤销或切换目标会阻止尚未发出的动作。已在 GitHub 发出的工作流可能仍继续执行，需要维护者按 GitHub environment 规则处理。

操作状态、精确目标 SHA、工作流版本、稳定操作 ID、GitHub run ID/attempt、URL 和错误持久保存。服务重启后按稳定 ID 对账。超时不能证明请求未到达 GitHub，因此 `dispatch_unknown` 会继续查询，绝不盲目重复触发；无法对账时应检查原工作流，不能用“重试”强行创建第二次发布。确认失败的工作流通过同一个 run ID 的 GitHub rerun 重试；重复点击不会重复发出尚未确认的 rerun。

GitHub 明确以 4xx 拒绝 rerun（408 超时除外）时，恢复为失败并保留 HTTP 状态，可修正原因后再重试。网络中断、408 或 5xx 不能证明请求未被接受，系统只核对同一 run 的 attempt；五分钟仍无新 attempt 则进入 `rerun_unknown`，停止自动轮询并提示到 GitHub 核对。此时“对账”只读取结果，绝不重新发送不确定的请求；回退工作流同样适用。

## 部署健康与回退

没有 `delivery.deploy.health_url` 时，成功状态仅为 `workflow_succeeded`，健康证据为 `unverified`。用户可明确配置固定 HTTPS 健康地址，不接受 URL 凭据、query、fragment 或跨 origin 重定向。端点必须返回 HTTP 200 和 JSON `{"sha":"完整部署SHA","healthy":true}`（也接受 `status: "ok"`），只有精确版本匹配才记为 `healthy`。网络超时、无效响应或旧 SHA 都记为健康失败。

`delivery.deploy.automatic_rollback` 默认关闭，且开启时必须配置健康地址。系统只记住同一项目、仓库及健康目标上实际检查通过的 SHA。健康失败后，仅在这项授权仍有效且存在先前健康 SHA 时，才使用同一个固定部署工作流重新部署那个 SHA，并再次检查健康。回退工作流成功仍不足以宣布恢复，必须第二次健康检查通过才为 `rolled_back`；否则为 `rollback_failed`。没有历史健康版本时保留 `health_failed` 和 `rollback_unavailable`，不宣称已回退。

同一项目的同一部署目标按持久化所有者串行交付；较新的部署接管后，旧操作不会再次触发过期回退。健康失败可重试健康检查，回退工作流失败可重试原 GitHub run。这里的回退是受信任工作流重新部署已知 SHA，不是数据库回退保证；应用的数据迁移与兼容策略必须由该工作流的维护者实现。

## 用户端稳定更新

检查期间显示「正在检查更新」，暂时禁用再次检查和安装操作，但不阻止普通项目工作。临时网络错误保留已明确确认且绑定原版本的空闲安装请求；发现目标版本变化后须重新确认。默认每日检查正式 GitHub Release 并提醒。`updates.mode` 可设为 `manual`、`notify`、`automatic`；自动模式还须选择 `updates.auto_policy`：`patch`（默认，仅同 major/minor）、`minor`（同 major）、`stable`（任何更高稳定版本）。草稿、预发布、同版本和降级均不安装。自动更新等待项目运行、模型测试和浏览器授权全部空闲；调用与 tokens 只记录，不设额度。

内置服务更新器仅在官方 latest Release API 返回 HTTP 403、`X-RateLimit-Remaining: 0`，且 `X-RateLimit-Reset` 是未来一小时内的有效整数时间戳时识别主额度冷却。界面显示本地可重试时间；到期前服务端阻止手动检查、安装和调度重试，普通项目工作继续。冷却持久保存，保留目标版本、原安装确认及已有普通失败计数，不额外消耗三次安装重试。到期后，提醒模式恢复检查，已获确认或符合自动策略的安装恢复重试资格并等待空闲；手动模式下尚未确认安装的用户可再次点击检查。其他 403、缺失或无效及超出一小时的重置时间沿用原错误处理；不使用 `Retry-After` 扩展识别范围。此规则仅适用于内置服务更新器。

更新源固定为 `Haoog/Adaptive-RSI`。每个正式版本必须有 `adaptive-rsi-X.Y.Z-plugin.zip` 和同名 `.zip.sha256`；ZIP 根目录为 `adaptive-rsi/`。目前没有独立发布签名，校验和仍由同一 GitHub Release 提供。`update.json` 只接受 `format: 1`、`python_min: [3, 9]`、`state_schema: 1`；不兼容的数据迁移会被拒绝，不能仅改版本号绕过协议。

桌面版同批提供 `adaptive-rsi-X.Y.Z-macos-arm64-adhoc.dmg` 和 `.dmg.sha256`，目前只有 macOS ARM64。正式发布还须生成签名应用归档和 `desktop-latest.json`；清单与产物随同源树校验，客户端安装前验证签名和签名版本。发布构建需要设置仓库变量 `RSI_UPDATER_PUBLIC_KEY` 和 secrets `TAURI_SIGNING_PRIVATE_KEY`、`TAURI_SIGNING_PRIVATE_KEY_PASSWORD`，公钥必须与私钥匹配并保持稳定。缺少公钥或私钥时正式发布检查失败；未配置公钥的本地构建提供手动安装入口。不能提交私钥。

桌面更新在任务排空后替换应用和捆绑引擎，独立或远程服务不由桌面更新器替换。临时 ad-hoc 签名不是 Apple Developer ID 签名或公证；这与更新包签名及 provenance 是不同保障。首次从旧桌面版本迁移仍需手动安装支持更新的新版本；自动回滚、正式签名和公证必须按真实环境另行验证。

更新器使用独立版本目录和活动指针，重新读取官方 feed、校验 SHA-256 并检查归档路径。已经暂存且内容相同的版本可恢复继续；内容不同则停止。下载中断后可重试；自动失败采用退避并限制三次，后续可再次检查或手动重试。监督进程使用独占锁、持久化阶段和原始数据库备份；重启发现监督进程中断时，在禁止新任务及写入的状态下恢复计划。启动健康通过后才允许工作，启动失败仅在没有运行器占用数据库时恢复受保护的启动前快照。缺失备份、状态协议不兼容或磁盘损坏须人工处理；不能保证任意迁移、断电或已发生外部写入都能安全倒退。

旧 0.3.0 监督协议没有阶段日志或监督锁，因此先给予原监督器 90 秒完成窗口，不因缺少新协议的锁接管或终止候选；届时仍无法确认则保留当前数据库并转为人工恢复。已使用实际已安装的 0.3.0 监督代码，在临时状态目录向当前候选代码执行升级并连续轮询状态，验证正常交接和数据库保留；这不替代正式发布资产的验证。

Codex 已加载的插件元数据仍需刷新 marketplace 并重启 Codex。成功托管升级后，`STATE/installations/current` 是稳定目录入口；wheel 用户使用 pip 更新，或改用随插件提供的启动器。

可选 `updates.require_provenance=true` 会在安装前额外核对 GitHub attestation；默认关闭，详见 [本批加固与配置说明](docs/audit-hardening.md)。桌面 Developer ID 和公证通路需要真实 Apple 凭据；缺少凭据时仍为 ad-hoc 产物。

纯机械版本 PR 只有在六个改动文件逐字匹配独立重建的发布补丁时，普通 CI 才走版本元数据检查；源码、工作流、分类器或生成脚本有变化均走完整普通 CI。该路径减少重复源码检查，自动合并版本 PR 仍必须通过 `release-verify.yml` 对最终提交的全量 Python、浏览器、桌面构建、smoke 和 provenance 门禁。耗时缓存只影响工作线程分配；无效记录回退完整发现，缓存不能跳过测试。

## macOS 公证候选验收

1. 获得独立授权后，在隔离的 macOS ARM64 发布环境从指定提交构建。准备 Xcode 命令行工具（含 `notarytool` 和 `stapler`）、本仓库桌面构建依赖、批准的 `Developer ID Application` 签名身份和私钥，以及 Apple 公证权限与网络。通过受控凭据注入为现有 Tauri 构建设置 `APPLE_SIGNING_IDENTITY`，并完整设置其中一组公证变量：`APPLE_ID` / `APPLE_PASSWORD`（App 专用密码）/ `APPLE_TEAM_ID`，或 `APPLE_API_KEY` / `APPLE_API_ISSUER` / `APPLE_API_KEY_PATH`。`npm run --prefix desktop build` 为该构建启用 hardened runtime。更新包仍由独立的 Tauri 更新密钥签署。凭据只留在经授权的构建及公证环境。
2. 对 Tauri 构建的 `.app` 执行 `xcrun stapler validate "$APP"`，确认应用已公证并附有票据。用 Finder 或 `ditto` 把已附票据的应用复制到仅包含分发内容的候选暂存目录，可在其中加入指向 `/Applications` 的快捷入口。下列示例仅限已获授权的发布环境，`STAGING` 指该暂存目录，`DMG` 指独立候选目录中的全新绝对路径，`NOTARY_PROFILE` 指已配置并获准使用的公证凭据配置名称。每一步成功后再继续，尤其要确认 Apple 返回 `Accepted` 后才附票据。最终生成 SHA-256 并锁定候选字节。若同时验证更新包，应在应用签名及附票据完成后生成归档和更新签名，再独立验证清单、签名及版本。

   ```sh
   hdiutil create -srcfolder "$STAGING" -format UDZO "$DMG"
   codesign --sign "$APPLE_SIGNING_IDENTITY" --timestamp "$DMG"
   xcrun notarytool submit "$DMG" --keychain-profile "$NOTARY_PROFILE" --wait
   # 确认 Accepted 后执行
   xcrun stapler staple "$DMG"
   shasum -a 256 "$DMG" > "$DMG.sha256"
   ```

3. 在具备 `stapler` 且 Gatekeeper 已启用的 macOS ARM64 验证机上，以可信来源提供的预期 Team ID 和同一候选的绝对路径运行以下命令。验证机无需签名身份、私钥或公证账号。该预检检查 DMG 与应用的 Developer ID Application 签名及团队、已附票据、Gatekeeper 判定和包内引擎文件。DMG 以只读方式临时挂载，预检不执行其中的程序。任一检查失败即退出非零；成功输出仍标记 `first_launch: unverified`。Apple 的票据或信任评估可能访问网络。

   ```sh
   shasum -a 256 "$DMG"
   python3 -B scripts/package_desktop.py verify-dmg --image "$DMG" --notarized-team-id "$TEAM_ID"
   ```

4. 在另一台干净的受支持 macOS ARM64 机器或全新 VM 快照上，用浏览器从经批准的测试分发入口下载同一份候选 DMG，将 SHA-256 与锁定的值对照，并用 `xattr -p com.apple.quarantine "$DMG"` 确认下载隔离属性存在。测试账户应没有旧安装、旧应用数据或 Gatekeeper 放行记录，也没有预先启动的 Adaptive RSI 服务。保持 Gatekeeper 默认保护，从 Finder 挂载 DMG、拖入「应用程序」、弹出 DMG，再从「应用程序」双击打开。可接受 macOS 正常的首次打开确认；若系统要求在设置里额外放行，记为失败。验证主窗口正常加载、「本机」服务健康、应用和引擎版本均匹配预期、项目保持暂停，且通过菜单栏「退出」能停止自带服务。记录源提交、最终 DMG 的 SHA-256、公证提交状态或 ID、macOS 版本与构建号、架构和每项结果，排除凭据及运行时会话信息。记录后恢复测试快照或使用下一台干净机器重试。

这套验收使用独立的候选目录。当前 `release-verify.yml` 的 GitHub 发布资产仍使用 `-adhoc.dmg` 命名及原有门禁。将公证候选接入正式资产、执行真实公证、发布到 GitHub 或部署到 AWS，都需要各自的授权。mock 通过只证明检查顺序、失败处理及兼容性；真实签名、票据和干净 Mac 首启要分别保留结果。

## 桌面平台支持矩阵

`scripts/package_desktop.py` 中的 `SUPPORTED_TARGETS` 是唯一来源；`python3 -B scripts/package_desktop.py --print-support-matrix` 输出同一矩阵的 JSON 且不触发构建。打包入口按当前 `system`/`machine` 校验目标，未支持的组合以清晰错误退出（退出码 2 或 `ValueError`），不会静默产出资产。表中「已验证」表示存在可复核的构建或校验证据，「部分」表示只覆盖部分环节，仍需人工确认。

| 平台组合 | 状态 | 签名 | 构建证据 | 安装证据 | 更新证据 |
| --- | --- | --- | --- | --- | --- |
| macOS arm64（`Darwin` + `arm64`/`aarch64`） | 支持 | ad-hoc | 已验证：CI 构建 DMG，并校验磁盘映像、应用签名与包内 engine | 部分：已校验 DMG 挂载、签名与包内 engine；拖入「应用程序」后的首次启动仍需人工确认 | 部分：签名更新归档与 `desktop-latest.json` 已校验；旧桌面版本迁移仍需手动安装一次 |
| macOS x86_64（`Darwin` + `x86_64`） | 不支持 | 无 | 不支持 | 不支持 | 不支持 |
| Windows（`Windows` + `x86_64`/`arm64`） | 不支持 | 无 | 不支持 | 不支持 | 不支持 |
| Linux（`Linux` + `x86_64`/`arm64`） | 不支持 | 无 | 不支持 | 不支持 | 不支持 |
| 其他未识别组合 | 不支持 | 无 | 不支持 | 不支持 | 不支持 |

未支持组合的原因一致：当前没有该平台的构建、签名和更新端到端证据。Windows 与 Linux 目前不支持，不得据此宣称已支持；ad-hoc 签名也不等于 Developer ID 签名或公证。
