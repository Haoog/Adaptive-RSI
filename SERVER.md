# 服务器部署

**简体中文** | [English](SERVER.en.md)

Linux 服务器负责代码、模型执行、检查和交付。个人电脑只打开浏览器，关机不影响服务器任务。macOS 仍可用 `python3 scripts/start.py` 本机运行。

手机使用：在已配置的 HTTPS 控制台地址后加 `/install`，或点击侧栏「手机安装」。详见 [手机安装与流程指南](EXPERIENCE.md)。

## 安装与访问

准备 Python 3.9+（含 venv）、Git、已登录的 GitHub CLI、可使用的 Docker Engine 和 systemd 用户服务。运行账号需要访问 Docker。请使用单独的服务账号；这是单用户维护工具。

```sh
git clone https://github.com/Haoog/Adaptive-RSI.git
cd Adaptive-RSI
gh auth login
bash scripts/install-server.sh
sudo loginctl enable-linger "$(id -un)"
```

安装器构建 `adaptive-rsi-worker:local`，建立独立 Python 环境，启动用户服务；已有配置不覆盖。`enable-linger` 使用户服务在退出 SSH 和服务器重启后继续运行。

也可以免 clone 直接从官方发布包安装（自动校验 SHA-256，布局与内置自更新兼容）：

```sh
curl -fsSL https://raw.githubusercontent.com/Haoog/Adaptive-RSI/main/scripts/remote-install.sh | bash
```

手动重装前请备份状态，暂停调度并等待运行中的任务和后台操作完成，然后停止用户服务。服务正在运行、已有排队的 systemd 切换，或默认运行目录仍被占用时，安装器会在变更前退出。由内置更新器接管的安装请继续使用内置更新，有待恢复的更新先完成恢复。

两种安装器分别报告 systemd 用户服务状态、限时健康检查和当前用户的 linger 状态。健康检查核对用户服务所属进程实际运行的构建。未能确认本次安装的构建时，命令以非零状态退出，保留已写入的服务配置。需要常驻且 linger 未启用时，按提示手动启用。

服务仅监听回环地址。源码安装默认端口为 `6090`，免 clone 安装请从服务日志中的认证地址读取实际端口。在个人电脑执行以下命令，并按实际端口替换示例中的 `6090`：

```sh
ssh -N -L 6090:127.0.0.1:6090 用户@服务器
```

在服务器执行 `journalctl --user -u adaptive-rsi` 查看启动认证地址，再在个人电脑浏览器打开该地址。认证地址包含会话凭据，不要公开；它会留在浏览器历史记录中，共用设备时请在登录后清除该记录。普通不带凭据的地址会显示登录说明。怀疑链接泄漏时，在控制台「数据与诊断」选择「轮换访问链接」：旧链接和旧会话立即失效，server.json 同步更新，重启后仍有效。

接入项目时填**服务器上的路径**，或使用 GitHub 链接。模型服务配置同样使用服务器的网络和认证环境；个人电脑上的登录不会自动上传。新项目保持暂停，选择模型、确认检查可执行和交付设置后启动。

## 模型与项目环境

- API：页面添加官方或兼容服务；Linux 默认以 0600 私有文件保存密钥，重启后继续使用。也可使用环境变量或仅会话密钥。
- OpenCode：镜像已包含 1.19.3。在页面选择 OpenCode 及实际供应商，使用其支持的官方登录或密钥连接；无需宿主 CLI，认证和模型目录均可使用执行镜像。也可使用 `opencode auth login` 或全局 `provider` 配置。
- Codex：镜像包含 0.163.0。在页面发起设备授权，在个人电脑浏览器打开官方地址并输入一次性验证码；凭据写入服务器服务账号的 `~/.codex/auth.json`。也可使用 Responses API 或兼容服务。操作及故障恢复见 [账号连接](docs/accounts.md)。
- 依赖：默认检查镜像是 `python:3.12-slim`，需事先 `docker pull python:3.12-slim`；本项目可用 CLI 设置项目检查镜像：`adaptive-rsi config --project <项目ID> --json '{"sandbox":{"image":"adaptive-rsi-worker:local"}}'`。其他语言请构建包含对应工具链和缓存依赖的可信镜像。需要下载依赖时在受信任的准备环境完成，检查容器不联网。

CLI 容器只挂载该次工作区与独立 HOME；不挂载控制器、其他项目、评估集、SSH/GitHub 凭据或 Docker socket。只读角色不能修改源代码，所有角色不能写 Git 元数据。CLI 为调用模型需要联网，独立检查和原生命令工具不联网。CLI 能访问执行所需的所选模型连接凭据；这不构成对任意恶意程序的机密计算隔离。

镜像默认以 `node` 用户运行。执行器已有显式 `--user`，仍使用服务账号的宿主 UID/GID，并保留只读根文件系统、`--cap-drop=ALL` 和 `no-new-privileges`；镜像默认用户不会覆盖这些边界。请避免以 root 账号运行服务，拥有宿主 Docker 管理权限的账号仍拥有高权限。

基础镜像默认固定为 `node:22-bookworm@sha256:63538dfe497cc29dfafdda25ada09b46db68a3f4cc205abf1f5d6bf0913f3384`，通过多架构 OCI index 让 Docker 选择对应平台。2026-10-25 从 Docker 官方 registry 的 [`library/node:22-bookworm` manifest](https://registry-1.docker.io/v2/library/node/manifests/22-bookworm) 核验：标签与摘要地址返回的原始 JSON SHA-256 均匹配 `Docker-Content-Digest`，index 包含 `linux/amd64`、`linux/arm/v7`、`linux/arm64/v8` 和 `linux/ppc64le`；另核验 amd64 与 arm64 子 manifest 的摘要和长度。`docker buildx imagetools inspect node:22-bookworm` 返回相同 index digest。

执行镜像支持 `linux/amd64` 和 `linux/arm64`。CLI 清单与 npm 锁在 [deploy/worker-cli](deploy/worker-cli)。镜像用 `npm ci --ignore-scripts` 安装锁定的直接和传递依赖，保留平台可选包。Codex 使用 npm 启动器，OpenCode 直接使用锁定的原生二进制，amd64 选用兼容无 AVX2 的 baseline 包。两个命令都通过 `/usr/local/bin` 暴露。镜像构建以 `node` 用户执行离线版本检查，源码安装器再以服务账号的 UID/GID 检查两个命令。

旧的 `CODEX_VERSION` 和 `OPENCODE_VERSION` 构建参数现在用于校验锁定版本。可省略，或继续传入与清单一致的版本。不同版本会使构建失败。升级时在干净检出中修改 `deploy/worker-cli/package.json` 的精确版本，然后用生成当前锁的 npm 11.20.0 更新锁，并一起提交清单和锁。确认新锁仍包含两种 Linux 架构的可选包及完整性摘要，分别构建并检查两个平台，并通过 Linux CLI 集成测试。

```sh
npm --prefix deploy/worker-cli install --package-lock-only --ignore-scripts --include=optional --no-audit --no-fund --registry=https://registry.npmjs.org
```

CI 的 Linux 作业构建 `linux/amd64` 并加载为 `adaptive-rsi-worker:local`。实际镜像 ID 见构建步骤的 `ImageID` 日志。源码安装器会打印本地镜像 ID 和平台，也可运行 `docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' adaptive-rsi-worker:local` 复查。升级基础镜像可在核验官方 registry 的多架构摘要后，使用 `docker build --build-arg NODE_IMAGE='node:22-bookworm@sha256:实际核验的摘要' -f deploy/Dockerfile.worker -t adaptive-rsi-worker:local .` 重建。自定义检查镜像可在 `sandbox.image` 中使用经核验的 digest 引用。

## HTTPS 域名访问

如需直接通过域名访问，在服务器配置反向代理（示例见 [Caddyfile](deploy/Caddyfile.example)），并在 `~/.config/adaptive-rsi/server.env` 添加：

```sh
ADAPTIVE_RSI_PUBLIC_URL=https://rsi.example.com
```

然后执行 `systemctl --user restart adaptive-rsi`，从新的启动认证地址登录。公网入口使用 HTTPS；应用仍只监听回环地址。Host、Origin、会话 Cookie 和 CSRF 检查继续有效，域名访问的 Cookie 带 `Secure`。不要将模型执行服务或 Docker API 暴露到公网。

Caddy 示例在 HTTPS 入口设置 `Strict-Transport-Security: max-age=31536000`，浏览器随后一年会优先使用 HTTPS。只有确认全部子域都支持 HTTPS 后才考虑 `includeSubDomains` 或 preload；应用的本地 HTTP 入口不发送 HSTS。

认证失败在每个监听器内以 60 秒窗口计数，前 30 次返回原有 401，之后 API 请求返回带 `Retry-After` 的 429（错误码 `session_required_rate_limited`，与 401 的 `session_required` 区分）。限流期间直接打开 `/` 或 `/index.html` 仍返回带恢复指引的登录页，第三方请求不会掩盖唯一的恢复入口；有效 Cookie 或启动链接始终可登录、使用 API 和健康探测，不受限流影响。代理后的不同访问者共享失败计数，不根据可伪造的转发 IP 头建立身份。Host/Origin/CSRF 拒绝及会话失败共用每分钟至多一条安全审计，记录固定原因和抑制数量，不保存 URL、令牌、Cookie 或请求正文。`/api/health` 保留 Host 与 Cookie 认证。

API 异常只返回固定提示或白名单机器错误码，避免将底层异常中的路径、凭据或远端响应正文发回浏览器。会话轮换先原子写入私有文件再更新内存；失败时原会话继续有效。

## 管理与数据

```sh
systemctl --user status adaptive-rsi
systemctl --user restart adaptive-rsi
systemctl --user stop adaptive-rsi
journalctl --user -u adaptive-rsi -f
```

运行状态默认存于 `~/.local/share/adaptive-rsi`，项目克隆在旁边的 `adaptive-rsi-projects`。备份状态、私有凭据目录和项目；不要将它们提交到 GitHub。运行器更新由原有监督流程处理，用户服务跟踪更新后的进程；失败会尝试恢复旧版本。执行镜像更新需重新构建，已有任务保留自己的配置。

备份下载保持 Cookie 认证，单个文件最多 1 GiB，至多同时传输两个备份。二进制响应按 64 KiB 分块，单次写入最长等待 30 秒，总传输预算 120 秒；JSON 分片保持每次最多 512 KiB。拒绝符号链接及非普通文件，下载失败时关闭连接；超限时应使用服务账号在本机备份状态文件。

项目检查和 Issues 同步默认均每小时；只保留两种计划。发现、调用、任务时长和改动文件数不设额度，暂停与取消随时有效。日志大小、网络请求超时及容器执行边界属于实现保护，不作为发现或任务数量额度。
