# `codex-bridge` — 轻量跨 Agent 桥接器 & 三池监工台

纯 Python 3.10+ 标准库实现（零第三方运行时依赖），用于 **Antigravity (Gemini)** 与 **Codex CLI** 之间的任务编排、Git Worktree 隔离开发、Prompt Cache 复用及三池实时额度监控（Gemini / Codex Plus / Claude）。

## 核心特性

1. **Prompt Cache 复用与命中率追踪**：全程锁定首轮 `model` 与 `--ignore-user-config`（`--slim`），通过 `session_id` 在同一工作目录续跑，自动解析 `input_tokens` / `cached_input_tokens` 并统计缓存命中率。
2. **Git Worktree 物理隔离**：默认在同级 `_worktrees/<repo_name>-<task_id>` 目录下创建隔离工作树与 `codex/<task_id>` 分支，互不干扰、不污染主工作区。
3. **结构化协作交接与轮次护栏**：`start` / `resume` / `review` / `inspect` / `merge` / `cleanup` / `list` / `quota` 全部输出结构化 JSON，自动记录每轮输出到 `state/outputs/`；默认 `--max-rounds 6` 防止长上下文退化。
4. **门禁验证合并 & 可选遥测联动**：`merge` 前校验主仓库洁净、在 worktree 内跑通全部 `--verify-cmd`，冲突自动 `git merge --abort` 回滚保护现场；可选投递事件到外部 `data/inbox`（目录不存在时静默跳过）。
5. **原生 Antigravity MCP App 侧边栏（三池监工台）**：内置零依赖 MCP stdio 服务端（`mcp_app_server.py`）与单文件零外链 UI（`ui/monitor.html`），实时展示三池 5h/7d 额度、路由建议、上下文 token 水位、Git 项目健康度与连接器状态。

---

## 目录结构

```text
codex-bridge/
├── codex_bridge.py                 # CLI 主入口（start/resume/review/inspect/merge/cleanup/list/quota）
├── quota_monitor.py                # 三池实时额度与忙闲采集引擎（agy / codex app-server / sessions）
├── workspace_context_monitor.py    # 工作区项目、连接器与会话上下文体检采集
├── mcp_app_server.py               # MCP over stdio 服务端（暴露 ui://codex-bridge/monitor.html）
├── ui/
│   └── monitor.html                # 构建生成的单文件内联 HTML 面板
├── web-src/                        # 前端源码（@modelcontextprotocol/ext-apps + esbuild）
├── examples/
│   └── tribody-monitor-plugin/     # Antigravity 插件配置模板（plugin.json / mcp_config / logo）
├── tests/                          # unittest 单元测试与 MCP stdio 集成测试
├── state/                          # 本地运行时状态目录（已由 .gitignore 忽略）
├── pyproject.toml
├── LICENSE
└── README.md
```

---

## 环境依赖

- **Python**：`3.10+`（后端及 CLI 零第三方依赖，仅使用标准库）
- **Git**：支持 `git worktree`
- **Codex CLI**：需已安装并完成登录认证的 `codex` CLI（用于任务执行与审查；纯运行监控/测试可不需要）
- **Antigravity CLI (`agy`)**：可选，用于读取 Gemini / Claude 额度窗口
- **Node.js 18+**：仅在修改 `web-src/` 前端代码并重新构建 `ui/monitor.html` 时需要

---

## 快速开始

> 以下示例以在仓库根目录执行为例（跨平台兼容 Windows PowerShell 与 macOS/Linux Bash）。

### 1. 规划 → 同会话施工保缓存（`plan` → `code`）

先以只读 `plan` 模式（默认 `high` 推理强度）在隔离 worktree 内梳理方案，确认后再用同一 `task_id` 切换为 `code` 模式施工，复用同一 `session_id` 与工作目录以保留 Prompt Cache：

```bash
# 第 1 轮：只读规划
python codex_bridge.py start \
  --repo /path/to/my-app \
  --task-id auth-refactor \
  --mode plan \
  --prompt "阅读 src/auth/ 并给出拆分 token 刷新逻辑的改造方案，不要修改文件"

# 第 2 轮：同会话切换为可写施工（默认 effort=medium）
python codex_bridge.py resume \
  --task-id auth-refactor \
  --mode code \
  --prompt "按刚才确认的方案实施改造并补齐单元测试"
```

### 2. 隔离开发 → 检视 → 门禁验证合并

```bash
# 1. 启动隔离开发任务
python codex_bridge.py start \
  --repo /path/to/my-api \
  --task-id feat-csv-export \
  --mode code \
  --prompt "实现 /api/export/csv 接口与对应测试"

# 2. 查看改动、提交与缓存命中率
python codex_bridge.py inspect --task-id feat-csv-export

# 3. 门禁验收并合并回主仓库（主仓必须干净；验证通过才合并；合并后自动清理 worktree）
python codex_bridge.py merge \
  --task-id feat-csv-export \
  --auto-commit \
  --verify-cmd "python -m unittest discover -s tests -v"
```

### 3. 异构代码审查（`review`）

```bash
# 审查当前未提交改动
python codex_bridge.py review \
  --repo /path/to/my-app \
  --uncommitted \
  --prompt "重点检查路径安全、子进程超时与资源泄漏"

# 对比基线分支 main 进行审查
python codex_bridge.py review \
  --repo /path/to/my-app \
  --base main
```

### 4. 查看三池额度与任务列表

```bash
# 实时采集 Gemini / Codex Plus / Claude 额度、忙闲与路由建议
python codex_bridge.py quota --force

# 列出所有桥接任务状态与缓存命中率
python codex_bridge.py list
```

### 5. 作为 Python 包安装（可选）

```bash
pip install -e .
codex-bridge --help
```

---

## 环境变量配置

CLI 参数优先级始终高于环境变量，环境变量高于内置默认值：

| 环境变量 | 适用模块 | 说明 | 默认值 |
|---|---|---|---|
| `CODEX_BRIDGE_STATE_DIR` | `codex_bridge.py` / `mcp_app_server.py` | 任务状态（`tasks.json`）与输出留痕目录 | `<repo>/state` |
| `CODEX_BRIDGE_WORKTREE_ROOT` | `codex_bridge.py` | Git Worktree 统一隔离根目录 | `<repo>/../_worktrees` |
| `CODEX_BRIDGE_TRIBODY_DIR` | `codex_bridge.py` | 可选外部遥测目录（`data/inbox` 不存在时静默跳过） | `<repo>/../TriBody-Agents` |
| `CODEX_BRIDGE_MODEL` | `codex_bridge.py` | `start` / `review` 默认 Codex 模型名 | `gpt-6.3-astra` |
| `CODEX_BRIDGE_CODEX_BIN` | `codex_bridge.py` | CLI 调用的 `codex` 可执行文件路径（次优先 `TRIBODY_CODEX_BIN`） | `codex` |
| `TRIBODY_AGY_BIN` | `quota_monitor.py` | `agy` CLI 可执行文件路径 | 自动探测 `PATH` 与平台默认安装路径 |
| `TRIBODY_CODEX_BIN` | `quota_monitor.py` / `codex_bridge.py` | `codex` 可执行文件路径 | 自动探测 `PATH` 与平台默认安装路径 |
| `CODEX_HOME` | `quota_monitor.py` | Codex 本地配置与 `sessions/` 根目录 | `~/.codex` |
| `TRIBODY_GEMINI_ROOT` | `quota_monitor.py` / `workspace_context_monitor.py` | Antigravity / Gemini 本地数据目录 | `~/.gemini` |
| `TRIBODY_BRAIN_ROOT` | `workspace_context_monitor.py` | 会话日志 `brain/` 根目录 | `<TRIBODY_GEMINI_ROOT>/antigravity/brain` |
| `TRIBODY_PROJECTS_ROOT` | `workspace_context_monitor.py` | 扫描活跃 Git 项目的上级目录 | `<repo>/..` |
| `TRIBODY_REMOTE_DIR` | `workspace_context_monitor.py` | 可选远控状态目录（相对 `TRIBODY_PROJECTS_ROOT` 或绝对路径）；未设置时不渲染 | 未启用 |
| `TRIBODY_MONITOR_HTML` | `mcp_app_server.py` | 覆盖前端单文件 HTML 产物路径 | `<repo>/ui/monitor.html` |
| `TRIBODY_DISABLE_WARMUP` | `mcp_app_server.py` | 设为 `1` 时禁用启动后台额度预热（常用于测试） | 未设置 |

---

## Antigravity MCP App 插件安装

本仓库提供了即用型插件配置模板，位于 [examples/tribody-monitor-plugin/](examples/tribody-monitor-plugin/)：

1. 将 `examples/tribody-monitor-plugin/` 复制到你的 Antigravity 插件目录（通常为 `~/.gemini/config/plugins/tribody-monitor/`）。
2. 复制 `mcp_config.example.json` 为 `mcp_config.json`，将其中的占位符替换为你的本机真实路径：
   - `<PYTHON_BIN>`：Python 3.10+ 解释器路径（例如 `python3` 或 `/path/to/python`）
   - `<REPO_DIR>`：本仓库克隆目录的绝对路径
   - `<OPTIONAL_AGY_BIN>` / `<OPTIONAL_PROJECTS_ROOT>`：按需填写或移除不需要的可选环境变量
3. 重启或在 Antigravity 中刷新 MCP 服务后，即可通过侧边栏打开「三池监工台」。

---

## 前端开发与构建

面板源码位于 `web-src/`，使用 `@modelcontextprotocol/ext-apps` 与 `esbuild` 打包为单一零外链 HTML 文件 `ui/monitor.html`（以适配 MCP App 的严格 CSP 策略）：

```bash
cd web-src
npm install
npm run build
```

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
