# multica-t3-bridge

把 **Multica** 的异步 Agent 任务桥接到本地 **T3 Code** 运行时（实现 Multica `antigravity` CLI 协议，支持路由到 T3 内任意 Provider：Antigravity / Claude Code / Codex）。

## 为什么用它（3 个核心爽点）

1. **All in T3**：所有本地研发对话 + Slack/Multica 异步 Bot 任务统一收口到 T3 Code（Desktop / Web / Mobile），在一个工作台里看到全部实时推理、命令输出与 PR 状态。
2. **跨线程互读，零重复上下文**：本地 T3 线程与 Multica Bot 线程可以互相 `t3_thread_read` / `t3_thread_list`——本地线程能直接读取 Bot 排查进展、汇总多单状态，Bot 开查前也能扫活跃线程避免重复排查。
3. **随时介入 + 复用 T3 编排**：运行中随时点进 Bot 线程实时 `steer` 纠偏或接管继续开发，同时 Bot 任务可直接调用 T3 的 `delegate_task` / `create_threads` 实现多线程并发编排。

---

## 架构分层（轻内核 + 插件口）

```mermaid
flowchart LR
    MC["Multica Daemon"] -->|antigravity CLI 协议| CLI["multica-t3-bridge (cli)"]
    CLI --> CFG["config: 动态探测 T3 Provider/模型"]
    CLI --> HK["hooks.d/* 并行前置插件 (可选)"]
    CLI --> ENV["env_bridge: 0600 任务级环境变量"]
    CLI --> ST["steer: loopback 实时引导代理 (可选)"]
    CLI --> T3["t3_client -> T3 Code Server"]
    T3 --> AG["T3 Agent 线程"]
    AG -.->|~/.zshenv 1行 source env.zsh| EH["multica-t3-env-hook"]
    AG -.->|PreInvocation + Stop hooks.json| SH["multica-t3-steer-hook"]
    EH -.-> ENV
    SH -.-> ST
```

- **纯协议桥接内核**（`src/multica_t3_bridge/`）：零业务耦合，按职责拆分为 `config` / `t3_client` / `env_bridge` / `steer` / `hooks` / `cli`。
- **任务级环境变量转发**：T3 Server 是独立常驻进程，不继承 daemon 的 `MULTICA_*`。Bridge 在运行期间写入 `0600` 权限状态文件（带 PID 存活校验，退出即删），由独立的 `shell/env.zsh`（`~/.zshenv` 仅 `source` 1 行，并在桥接任务内自动保证 `~/.local/bin` 优先于 Homebrew）与透明 `multica` shim 按线程/目录精准恢复。
- **通用前置插件口（`hooks.d`）**：可把自己的工单预热、记忆索引、团队上下文脚本放进 `~/.local/share/multica-t3-bridge/hooks.d/`，Bridge 并发执行并将输出自动注入 prompt 与任务 env（全部 fail-open，详见 [examples/hooks/10-context-example.py](examples/hooks/10-context-example.py)）。

---

## 3 分钟安装

### 前置条件（必读）
1. **macOS**，已安装并**保持运行** **T3 Code** 或 **T3 Code (Beta)**
2. **T3 Code 权限模式**：在 T3 Code 中将默认运行时权限设为 **`full-access` 或 `auto`**（否则无人值守的 Bot 调命令弹审批时，线程会进入 `waiting` 状态并中止任务）
3. `python3`（3.10+）、`zsh`，以及已登录的 `multica` CLI

### 1. 克隆并安装

```bash
git clone https://github.com/Luz-Liu/multica-t3-bridge.git
cd multica-t3-bridge
./install.sh
```

`install.sh` 会自动完成（默认软链模式，`--copy` 可复制独立副本）：
- 安装核心库到 `~/.local/share/multica-t3-bridge/lib/multica_t3_bridge`
- 安装可执行入口到 `~/.local/bin/`：`multica-t3-bridge`、`multica-t3-env-hook`、`multica-t3-steer-hook`、`multica`（透明 CLI shim，可用 `--no-multica-shim` 跳过）
- 安装独立 shell 钩子到 `~/.local/share/multica-t3-bridge/shell/env.zsh`（兼容 `set -u`，仅在 Multica 任务内激活）
- 在 `~/.zshenv` 幂等写入 **1 行** `source`（自动备份原文件并保留权限）
- 为现有 `~/.t3/projects/multica*` 注册 `.agents/hooks.json` 并运行 `tests/doctor.py` 体检

### 2. 绑定到 Multica Daemon

先查看你本机 `~/.multica/config.json`（或 Multica 后台 Agent Runtime 设置）中 Antigravity runtime profile 的 UUID，然后在 `~/.multica/config.json` 中添加 `profile_command_overrides`（将 `<your-name>` 替换为你的系统用户名）：

```json
{
  "profile_command_overrides": {
    "<profile-uuid>": "/Users/<your-name>/.local/bin/multica-t3-bridge"
  }
}
```

重启 `multica daemon`，然后运行体检确认绑定生效：

```bash
python3 tests/doctor.py
```

---

## 常用配置（环境变量）

可通过 `multica agent env` 为不同 Bot 单独配置，实现**按 Bot 分 T3 Project 归集**或**不同 Bot 走不同 T3 Provider**：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `T3_BRIDGE_PROJECT` | `~/.t3/projects/multica` | 目标 T3 Project 路径或 ID（如按 Bot 拆为 `~/.t3/projects/multica-botA`） |
| `T3_BRIDGE_PROJECT_TITLE` | `Multica` | 自动注册 T3 Project 时的展示名（如 `Multica · BotA`） |
| `T3_BRIDGE_PROVIDER` | `antigravity` | 任意 T3 provider instance ID（如 `antigravity` / `claudeAgent` / `codex`） |
| `T3_BRIDGE_MODEL` | `gemini-4-neon` | 默认模型 slug（`models` 子命令自动从 `~/.t3/caches/<provider>.json` 动态读取） |
| `T3_BRIDGE_EFFORT` / `T3_BRIDGE_THOUGHT_LEVEL` | `high`（Antigravity） | 自动映射为各 Provider 的推理强度参数（`thought_level` / `effort` / `reasoningEffort`） |
| `T3_BRIDGE_OPTIONS` | 空 | 透传任意 `--option`，支持 `k1=v1,k2=v2` 或 JSON `{"fastMode":"true"}` |
| `T3_BRIDGE_STEER` | `1` | 设为 `0` 可关闭 mid-turn steering 代理与 hook 注入 |
| `T3_BRIDGE_COMPACT_RESUME` | `1` | 续跑无变更 Issue 时自动精简 Multica 重复 CLI 套话（仅保留新增评论与 `--parent` 命令）；设为 `0` 关闭 |
| `T3_BRIDGE_ENV_ALLOWLIST` | 空（默认转发 `MULTICA_*` + 排除系统变量） | 严格白名单模式，逗号分隔键名或前缀通配（如 `TEAM_*,CUSTOM_KEY`） |
| `T3_BRIDGE_HOOKS` / `T3_BRIDGE_HOOK_TIMEOUT` | `hooks.d/*` / `12` 秒 | 额外前置插件路径（`:` 分隔）与单插件超时 |
| `T3_BRIDGE_POLL_INTERVAL` | `Stop` 推送 + 30s 兜底（其他 Provider `2s→3s→5s`） | 显式覆盖轮询间隔（秒） |
| `T3_BRIDGE_NODE` / `T3_BRIDGE_BIN` / `T3_BRIDGE_BASE_DIR` | 自动探测 `/Applications` | 自定义 T3 Code 路径或数据目录 |
| `MULTICA_REAL_BIN` | 自动从 `PATH` 探测 | 显式指定真实 `multica` 二进制路径 |

---

## 自定义前置插件（`hooks.d`）

把任何可执行脚本放进 `~/.local/share/multica-t3-bridge/hooks.d/`（如 `10-my-context.py`）并 `chmod +x`：
- Bridge 启动线程前会**并发**执行所有钩子，通过 `stdin` 传入任务上下文 JSON（`cwd`、`project_target`、`issue_id`、`task_tmp_dir`、`prompt`、`is_resume`、`provider`、`model`）。
- 钩子只需往 `stdout` 输出纯文本（直接拼入 prompt 头部），或输出 JSON `{"prompt_prepend": "...", "prompt_replace": "...", "env": {"KEY": "VAL"}}`（`prompt_replace` 可在续跑时剥离已处理的冗余载荷）。
- 任一钩子报错或超时都会自动跳过（fail-open），绝不阻塞主任务。

参考模板：[examples/hooks/10-context-example.py](examples/hooks/10-context-example.py)。

---

## 已知限制与架构权衡

- **取消/超时不自动中断 T3 线程**：当前 T3 CLI 尚未提供独立的 `t3 thread interrupt` 子命令；在 Multica 侧取消任务或超时后，Bridge 会立即退出并在日志打印对应 `threadId`，如需彻底中止请直接在 T3 Code 桌面端点击停止。
- **Steer 强耦合 Antigravity 私有钩子协议**：运行中实时引导依赖 Antigravity 的 `PreInvocation` hook 与 Multica daemon 的内部 transcript 约定——切换到 Claude / Codex Provider 时不生效，上游协议变更也可能静默降级（默认 fail-open 不影响主流程，也可用 `T3_BRIDGE_STEER=0` 关闭）。
- **软隔离而非 OS 级沙箱**：各并发任务通过独立 `workdir` 与独占 `$TMPDIR` 做目录级隔离，但 Agent 进程仍运行在宿主机 T3 Code 中、具备当前 macOS 用户权限，并非容器硬沙箱。
- **过程观测以 T3 Code 为主**：Antigravity 默认通过 `Stop` 生命周期钩子毫秒级推送完成事件（运行期 `0%` 轮询 CPU，仅保留 30 秒低频兜底；其他 Provider 自动回退 `2→3→5s` 渐进轮询）；实时推理与命令输出在 T3 Code 查看，Multica Web UI 侧在结束时收到最终汇总回复。
- **Shell 与平台**：当前支持 macOS + `zsh`（`shell/env.zsh` 依赖 `~/.zshenv`）；如使用 `bash`/`fish`，可保留 `~/.local/bin/multica` shim（不依赖 zsh）。

---

## 体检、测试与卸载

```bash
# 本地体检
python3 tests/doctor.py

# 全量隔离单测（不碰本机环境）
python3 tests/test_bridge.py

# 一键卸载（自动清理 ~/.local/bin、lib 与 ~/.zshenv 托管行，保留你的 hooks.d/config.json）
./uninstall.sh
```

## 许可证

MIT
