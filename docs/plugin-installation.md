# Plugin 安装、升级与恢复

## 支持边界

第一版正式支持 Linux，macOS 为 best-effort，Windows 尚未支持。目标机器需要：

- Python 3.12 或更高版本，并包含标准库 `venv`；
- 已安装且可执行的 Codex CLI；
- 本仓库的本地 checkout；
- 本地 loopback 端口可用，默认 `127.0.0.1:8080`。

控制面核心没有第三方运行时依赖。FastAPI、LangGraph、OpenAI Agents SDK 和飞书
SDK 属于可选集成，不会被默认本地部署安装。

## 首次安装

在仓库根目录执行：

```bash
./scripts/install_local.sh
~/.local/share/agent-dev-platform/bin/agent-dev health
codex plugin list --json
```

安装器会依次执行以下操作：

1. 在 `${XDG_DATA_HOME:-$HOME/.local/share}/agent-dev-platform/runtimes/` 下创建
   路径稳定的 versioned Python 环境，安装当前 checkout，并在切换前执行 CLI/MCP
   smoke；
2. 将受控 RemoteRunner 脚本复制到同一安装根目录；
3. 用 `.agents/plugins/marketplace.json` 注册本地 Marketplace，并从 `plugin/`
   安装最小 Plugin 包；
4. 将解析后的安装根、数据目录、endpoint、Codex home 和 runtime 路径写入当前用户
   私有的安装记录及 discovery pointer；
5. 启动单写者 daemon，等待 endpoint 发布并执行 `health`。

`plugin/` 的安装缓存只包含 `.codex-plugin/plugin.json`、`.mcp.json`、launcher
和 Skill，不包含 `.git`、源码 checkout、虚拟环境、SQLite、Artifact 或项目文件。
MCP launcher 默认寻找受管 Python，也可用 `AGENT_DEV_PYTHON` 指定另一个已安装
`agent-dev-platform` 的 Python 3.12+ 解释器。

常用覆盖变量：

```bash
AGENT_DEV_INSTALL_ROOT=/opt/user/agent-dev-platform \
AGENT_DEV_DATA_DIR=/srv/user/agent-dev-state \
AGENT_DEV_BOOTSTRAP_PYTHON=/usr/bin/python3.12 \
./scripts/install_local.sh
```

自定义 data、database、endpoint 与 runtime 路径会写入安装根中的 `0600`
安装记录和受管 launcher sidecar，并在
`$HOME/.config/agent-dev-platform/install-root`（以及启用时的 `XDG_CONFIG_HOME`
镜像）保存 discovery pointer。后续新 Codex 会话、CLI、升级与卸载默认读取这份
记录，不要求重复导出这些受管运行时路径变量。显式环境变量仍可用于安装新的目标
配置。`CODEX_HOME` 是 Codex 自身在 Plugin 启动前读取的配置根，不属于 launcher
能够恢复的运行时路径。自定义 `CODEX_HOME` 时，安装器会创建该目录并将 Plugin
注册隔离在其中；后续 Codex 会话必须继续设置同一个 `CODEX_HOME` 才能发现该
Plugin。

`AGENT_DEV_DEPLOY_TIMEOUT_SECONDS` 控制每个 pip、Codex 和 daemon 生命周期外部阶段
的总 deadline，默认 300 秒；超时会触发与其他部署失败相同的回滚路径。停机阶段为
完成 `stop_pending` 的本地 PID identity 确认，deadline 至少覆盖
`AGENT_DEV_MAINTENANCE_STOP_TIMEOUT_SECONDS` 再加 2 秒安全余量。

## 数据与权限边界

默认持久数据位于 `~/.agent-dev-platform/`：

- `state.sqlite`：权威控制面状态；
- `artifacts/`：内容寻址 Artifact；
- `checkouts/`：隔离工作目录；
- `token` 与 `endpoint.json`：本地认证和 daemon discovery；
- `backups/`：升级前 SQLite 备份。

token、endpoint 和备份必须由当前用户拥有并保持私有权限；服务只接受 loopback
endpoint，且会校验 PID start-time 防止复用旧 endpoint。Plugin 安装缓存可被 Codex
替换或删除，绝不能作为持久状态目录。项目代码、Agent 文档与知识仍由原
Workspace/Project 目录拥有。

## 升级

切换到目标版本的 checkout 后再次运行：

```bash
./scripts/install_local.sh
```

安装器先在新的稳定 runtime 路径构建候选版本并完成 smoke，旧 daemon 在这段时间
继续服务。进入短切换阶段后才停止旧 daemon；只要 `state.sqlite` 已存在，每次切换
都会使用 SQLite backup API 创建 `backups/pre-upgrade-<UTC>-<PID>-<nonce>.sqlite`，
执行 `PRAGMA integrity_check`，并以 `0600` 权限和持久化目录项保存。随后切换安装
记录、替换 Plugin 注册、启动新 daemon 并执行健康检查。

任一步失败时，安装器会停止未验收的新 daemon、恢复旧 runtime/Plugin 注册和安装
记录、从本次备份恢复 SQLite，再重启先前运行的 daemon。只有新 health 通过才提交
候选 runtime；安装记录保留上一 runtime 路径作为恢复证据。若失败 daemon 本身无法
安全停止，安装器会 fail closed 并保留 recovery 目录，不会删除它仍在使用的代码。

升级后至少验证：

```bash
~/.local/share/agent-dev-platform/bin/agent-dev health
~/.local/share/agent-dev-platform/bin/agent-dev command workspace_list --payload '{}'
~/.local/share/agent-dev-platform/bin/agent-dev resource-audit
```

## 卸载与重装

```bash
./scripts/uninstall_local.sh
```

卸载器先要求 Codex CLI 可用，然后停止 daemon、移除精确的 Plugin/Marketplace
注册，并删除受管 runtimes、wrapper 和运行脚本。若 Codex 不可用，它会在删除任何
runtime/安装记录之前失败，保证之后仍能重试。它不会删除 `AGENT_DEV_DATA_DIR`、
项目目录或升级备份。重新运行安装器
后，新会话可通过 `workspace_list`、`project_list`、`run_list` 和 `context_list`
发现原有状态。

## 故障恢复

安装器能够自动回滚常规的构建、注册、启动和 health 失败。若日志明确报告 recovery
文件被保留，或自动回滚本身失败：

1. 使用目标安装根目录的 `bin/agent-dev daemon-stop`，确认 daemon 已停止；
2. 保留当前失败的 `state.sqlite`、`-wal` 和 `-shm` 文件作为诊断证据；
3. 选择最近的 `backups/pre-upgrade-*.sqlite`，在独立临时路径打开并执行
   `PRAGMA integrity_check`；
4. 仅在 daemon 停止时，用经过校验的备份恢复 `state.sqlite`，保持当前用户所有权
   和 `0600` 权限，然后 `fsync` 文件及父目录；
5. checkout 到与该 schema 兼容的代码版本，重新运行安装器；
6. 验证 `health`、四个 list action、`resource-audit` 和关键 Run；保留失败数据库直至
   完成诊断。

不要只复制 live SQLite 主文件来备份 WAL 数据库，也不要在 daemon 运行时覆盖它。
安装器生成的备份使用 SQLite backup API，可作为恢复源；事务式升级失败会在旧
daemon 重启前自动恢复本次备份。人工恢复仍必须遵守 daemon 已停止与完整性校验门禁。

## 运行时安全与操作说明

- daemon 由独占锁、instance epoch 和 Store fencing 保证单写者；不要并行启动两个
  数据目录相同的实例。
- `worker-start` 只接受已持久化 ContextBundle 的 ID/revision；调用方不能提交伪造
  ContextSource、Manifest 或 Artifact。
- 本地 approval 的信任边界是当前 Unix 用户和交互式 TTY。高风险部署应使用独立
  OS 用户或更强系统隔离。
- MCP 不能启动/停止 daemon、签发 Grant、Push、创建 PR 或 Merge。Grant 只能在
  daemon 停止后由本地交互式 CLI 签发。
- Workspace 迁移使用 `workspace-export`/`workspace-import`，导入后通过
  `--repository-path repository_id=/new/path` 显式 rebind。
- 发现大型目录时使用 `AGENT_DEV_DISCOVERY_MAX_*` 设置扫描预算；超出预算返回诊断，
  不会无限扫描。
- 远程执行器脚本仍需要部署者独立审计宿主隔离、命令语义和 callback 签名。

本地安装流程不会发布公共 Marketplace，不执行 Push、PR、Issue 或 Merge。
