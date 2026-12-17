# multica-t3-bridge

把 **Multica** 的异步 Agent 任务桥接到本地 **T3 Code** 运行时（实现 Multica `antigravity` CLI 协议）。

## 为什么用它（3 个核心爽点）

1. **All in T3**：所有本地研发对话 + Slack/Multica 异步 Bot 任务统一收口到 T3 Code（Desktop / Web / Mobile），在一个工作台里看到全部实时推理、命令输出与 PR 状态。
2. **跨线程互读，零重复上下文**：你本地的 T3 线程与 Multica Bot 线程可以互相 `t3_thread_read` / `t3_thread_list`——本地线程能直接读取 Bot 排查进展、汇总多单状态，Bot 开查前也能扫活跃线程避免重复排查。
3. **随时介入 + 复用 T3 编排**：运行中随时点进 Bot 线程实时 `steer` 纠偏或接管继续开发，同时 Bot 任务可直接调用 T3 的 `delegate_task` / `create_threads` 实现多线程并发编排。

---

## 工作原理

```mermaid
flowchart LR
    MC["Multica Daemon"] -->|antigravity CLI 协议| BR["multica-t3-bridge"]
    BR -->|写入 0600 env/steer 状态| ST["~/.local/state/multica-t3-bridge/"]
    BR -->|启动/续跑线程| T3["T3 Code Server"]
    T3 -->|Antigravity ACP| AG["Agent 线程"]
    AG -.->|~/.zshenv 1行 source env.zsh| EH["multica-t3-env-hook"]
    AG -.->|PreInvocation hooks.json| SH["multica-t3-steer-hook"]
    EH -.-> ST
    SH -.->|loopback HTTP proxy| BR
```

- **任务级环境变量转发**：T3 Server 是独立常驻进程，不继承 daemon 的 `MULTICA_*` 变量。Bridge 在运行期间把变量写入 `0600` 权限状态文件（带 Bridge PID 存活校验，结束立即清理），由独立的 `shell/env.zsh`（`~/.zshenv` 仅 `source` 1 行）与透明 `multica` shim 按线程/目录精准恢复。
- **运行中实时引导（Mid-turn Steering）**：通过本地 loopback proxy + `.agents/hooks.json` 的 `PreInvocation` 钩子把 Multica 的引导指令实时转发给正在跑的 T3 主线程（锁定父会话，不被子代理抢走）。
- **可选零感加速（Fail-open）**：若任务工作区存在 `.agents/skills/slack-workflow/scripts/bootstrap.py`，Bridge 会并发预热并将上下文直注首轮 prompt；不存在则自动跳过，无任何强依赖。

---

## 3 分钟安装

### 前置依赖
- macOS（已安装 **T3 Code** 或 **T3 Code (Beta)**）
- `python3`（3.10+）与 `zsh`
- 已安装并登录 `multica` CLI

### 1. 克隆并安装

```bash
git clone https://github.com/Luz-Liu/multica-t3-bridge.git
cd multica-t3-bridge
./install.sh
```

`install.sh` 会自动完成：
- 在 `~/.local/bin/` 安装（默认软链，`--copy` 可复制独立文件）：
  - `multica-t3-bridge`
  - `multica-t3-env-hook`
  - `multica-t3-steer-hook`
  - `multica`（透明 CLI shim，自动查找真实 `multica` 并仅在桥接任务内注入 `MULTICA_*`；可用 `--no-multica-shim` 跳过）
- 安装独立 shell 钩子到 `~/.local/share/multica-t3-bridge/shell/env.zsh`（兼容 `set -u`）
- 在 `~/.zshenv` 幂等写入 **1 行** `source`（自动备份原文件，并自动迁移旧版内联块）
- 为现有 `~/.t3/projects/multica*` 自动注册 `.agents/hooks.json`
- 运行 `tests/doctor.py` 体检

确保 `~/.local/bin` 在 `PATH` 中位于真实 `multica` 之前（例如在 `~/.zshrc` 中 `export PATH="$HOME/.local/bin:$PATH"`）。

### 2. 在 Multica 中绑定为 Antigravity 运行时

在 `~/.multica/config.json` 中为你的 Antigravity runtime profile 添加 `profile_command_overrides`（将 `<profile-uuid>` 替换为你的 profile ID，路径替换为你的 `$HOME`）：

```json
{
  "profile_command_overrides": {
    "<profile-uuid>": "/Users/<your-name>/.local/bin/multica-t3-bridge"
  }
}
```

然后重启 `multica daemon` 即可生效。

---

## 常用配置（环境变量）

可通过 `multica agent env` 为不同 Bot 单独配置，实现 **按 Bot 分 T3 Project 归集**：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `T3_BRIDGE_PROJECT` | `~/.t3/projects/multica` | 目标 T3 Project 路径或 ID（如按 Bot 拆为 `~/.t3/projects/multica-botA`） |
| `T3_BRIDGE_PROJECT_TITLE` | `Multica` | 自动注册 T3 Project 时的展示名（如 `Multica · BotA`） |
| `T3_BRIDGE_PROVIDER` | `antigravity` | T3 provider instance ID |
| `T3_BRIDGE_MODEL` | `gemini-4-neon` | 默认模型 slug |
| `T3_BRIDGE_THOUGHT_LEVEL` | `high` | 默认 Antigravity `thought_level`（`low` / `medium` / `high` / `xhigh`） |
| `T3_BRIDGE_NODE` / `T3_BRIDGE_BIN` | 自动探测 `/Applications` | T3 Code 安装在自定义路径时覆盖 |
| `T3_BRIDGE_BASE_DIR` | 空 | 透传给 T3 CLI 的 `--base-dir` |
| `MULTICA_REAL_BIN` | 自动从 `PATH` 探测 | 显式指定真实 `multica` 二进制路径 |
| `BOT_MEMORY_AGENT` | 从 `multica-<slug>` 自动推导 | 可选：配合 `multica-bot-memory` 注入记忆索引 |
| `T3_BRIDGE_BOT_TASKS_AGENTS` | 空（默认关闭） | 可选：逗号分隔 bot 名或 `*`，配合 `bot-tasks` 注入待办摘要；也可在 `~/.local/share/multica-t3-bridge/config.json` 配置 `{"bot_tasks_agents": ["<bot>"]}` |

---

## 体检、测试与卸载

```bash
# 运行本地安装体检
python3 tests/doctor.py

# 运行完整自动化单测（完全隔离临时目录，不碰本机环境）
python3 tests/test_bridge.py

# 一键干净卸载（自动清理 ~/.local/bin 与 ~/.zshenv 托管行）
./uninstall.sh
```

## 许可证

MIT
