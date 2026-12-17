# Antigravity Orbit（反重力星盘）

> **面向多模型 AI 编程工作流的零依赖跨池调度与实时监工面板**  
> 将 **Antigravity (Gemini / Claude)** 与 **Codex CLI** 纳入同一套安全轨道：Git Worktree 物理隔离、Prompt Cache 续命、门禁验证合并，以及支持 **Antigravity 侧边栏与独立本地 Web** 的三池额度与上下文监控。

[![Version](https://img.shields.io/badge/version-v0.2.0-3b82f6.svg)](https://github.com/kurobi123456/antigravity-orbit/releases/tag/v0.2.0)
[![Python](https://img.shields.io/badge/python-3.10%2B-10b981.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/runtime%20deps-zero%20stdlib-f59e0b.svg)](#环境要求)
[![MCP App](https://img.shields.io/badge/Antigravity-MCP%20App-8b5cf6.svg)](#安装-antigravity-mcp-app-插件)
[![License: MIT](https://img.shields.io/badge/license-MIT-64748b.svg)](LICENSE)

---

## 为什么需要 Antigravity Orbit？

当你同时使用 **Antigravity（Gemini / Claude 额度池）** 与 **Codex Plus CLI（独立外部额度池）** 协作开发同一个代码仓库时，通常会遇到四个工程痛点：

| 痛点 | Antigravity Orbit 的解法 |
|---|---|
| **双 Agent 抢写同一目录**，改完代码互相覆盖、Git 冲突一团糟 | **Git Worktree 物理隔离 + Merge Gate**：每个外部任务自动开辟独立 worktree 与 `codex/<task_id>` 分支；合并前强校验主仓洁净、跑通 `--verify-cmd`，冲突自动 `git merge --abort` 回滚保护现场。 |
| **反复冷启丢 Prompt Cache**，同一任务多轮微调白烧数倍额度 | **Prompt Cache 续命引擎**：同任务通过 `resume` 绑定原始 `session_id`、锁定首轮 `model` 与 `--ignore-user-config`（`--slim`），实时统计 `cached_input_tokens` 命中率，并以 `--max-rounds` 熔断防上下文退化。 |
| **额度黑盒 & 盲目切模型**，写到一半撞上限才发现某池告急 | **三池监工台（Tri-Pool Monitor）**：可在 Antigravity 侧边栏或本地浏览器中打开，实时采集 Gemini / Codex Plus / Claude 的 5h 与 7d 真实余量、活跃任务轨道，自动给出当前最优模型路由建议。 |
| **上下文膨胀却不自知**，半途硬压失真或超窗降智 | **零侵入上下文体检（Context Health Inspector）**：直读 Antigravity 会话官方实测 `token` 与压缩计数，自动跟随焦点会话，按 140K / 180K 参考线给出里程碑新开会话提示。 |

---

## 架构总览

```mermaid
flowchart LR
    AGY["Antigravity 主会话\n(Gemini / Claude)"]
    CLI["Antigravity Orbit CLI\n(codex_bridge.py)"]
    WT["Git Worktree 隔离工作区\n_worktrees/&lt;repo&gt;-&lt;task_id&gt;"]
    CODEX["Codex CLI\n(session_id 续缓存)"]
    MCP["MCP App 服务端\n(mcp_app_server.py)"]
    UI["Antigravity 侧边栏\n三池监工台 (ui/monitor.html)"]
    MON["只读采集引擎\nquota_monitor + workspace_context_monitor"]

    AGY -->|"start / resume / review / merge"| CLI
    CLI -->|"物理隔离分支 + 门禁验证"| WT
    WT <-->|"锁定前缀保 Prompt Cache"| CODEX
    AGY <-->|"stdio JSON-RPC"| MCP
    CLI -->|"serve / web"| WEB["本地 HTTP 服务\n(web_server.py)"]
    WEB --> BROWSER["独立浏览器控制台\n(ui/monitor.html)"]
    WEB --> MON
    MCP --> UI
    MCP --> MON
    MON -.->|"仅读结构化统计"| CODEX
    MON -.->|"仅读实测 token & 元数据"| AGY
```

---

## 核心特性

1. **零第三方运行时依赖**：核心 CLI、三池额度采集引擎、上下文体检与 MCP stdio 服务端全部基于 **Python 3.10+ 标准库**编写，克隆即跑，零环境冲突。
2. **规划 → 施工同会话续缓存（`plan` → `code`）**：支持先以只读 `plan` 模式（默认高推理强度）梳理架构大纲，用户确认后直接用 `resume --mode code` 在同一 `session_id` 内无缝编码，吃满前缀缓存。
3. **异构交叉代码审查（`review`）**：一行命令让外部模型只读审查未提交改动（`--uncommitted`）或对比基线分支（`--base main`），不同模型家族盲区互补。
4. **MCP App 侧边栏 + 独立本地 Web 双模运行**：前端通过 `@modelcontextprotocol/ext-apps` + `esbuild` 打包为单个零外链文件 `ui/monitor.html`；MCP 使用 stdio，独立控制台使用本地 HTTP。两种模式共用采集逻辑，每 0.5 秒同步上下文和星轨，每 15 秒刷新全量快照。
5. **严格的隐私与只读边界**：采集引擎**只读取结构化指标字段**（`rate_limits`、`input_tokens` / `cache_read_tokens`、`last_user_view_time`、非敏感元数据），**绝不读取或回传对话正文、摘要与任何账号凭据**。

---

## 环境要求

- **Python**：`3.10+`（运行后端、CLI 与单元测试零第三方依赖）
- **Git**：支持 `git worktree`
- **Codex CLI**：已安装并完成登录的 `codex` CLI（用于执行隔离编码与代码审查；纯使用监控面板或运行单测可不安装）
- **Antigravity CLI (`agy`)**：可选，用于采集 Gemini 与 Claude 5h/7d 真实额度窗口
- **Node.js 18+**：仅在二次开发 `web-src/` 前端源码并重新构建 `ui/monitor.html` 时需要

---

## 3 分钟快速上手

### 方式 A：直接运行（零安装）

```bash
git clone https://github.com/kurobi123456/antigravity-orbit.git
cd antigravity-orbit
python codex_bridge.py --help
```

### 方式 B：以可编辑模式安装 CLI 命令（推荐）

```bash
git clone https://github.com/kurobi123456/antigravity-orbit.git
cd antigravity-orbit
pip install -e .

# 安装后可直接使用 antigravity-orbit（同时保留 codex-bridge 兼容别名）
antigravity-orbit --help
```

> **兼容性说明**：为保证既有工作流与本地插件零破坏，核心脚本文件名保留为 `codex_bridge.py`，安装包同时注册 `antigravity-orbit` / `antigravity-orbit-mcp` 主命令及 `codex-bridge` / `tribody-monitor-mcp` 兼容别名。

---

## 常用工作流示例

### 1. 先规划、再同会话编码（最大化 Prompt Cache 命中率）

```bash
# 第 1 轮：只读规划（默认 effort=high，在隔离 worktree 内分析代码但不改动文件）
python codex_bridge.py start \
  --repo /path/to/my-app \
  --task-id auth-refactor \
  --mode plan \
  --prompt "阅读 src/auth/ 并给出拆分 token 刷新逻辑的改造方案，不要修改文件"

# 第 2 轮：确认方案后同 session_id 切换可写施工（默认 effort=medium）
python codex_bridge.py resume \
  --task-id auth-refactor \
  --mode code \
  --prompt "按刚才确认的方案实施改造并补齐单元测试"
```

### 2. 隔离开发 → 验收检视 → 测试门禁安全合并

```bash
# 1. 在独立 worktree 中启动编码任务
python codex_bridge.py start \
  --repo /path/to/my-api \
  --task-id feat-csv-export \
  --mode code \
  --prompt "实现 /api/export/csv 接口与对应单元测试"

# 2. 查看改动文件、提交记录与 Prompt Cache 命中率
python codex_bridge.py inspect --task-id feat-csv-export

# 3. 门禁验收并合入主仓库（主仓必须干净；测试通过才 --no-ff 合并；冲突自动回滚；完成后清理 worktree）
python codex_bridge.py merge \
  --task-id feat-csv-export \
  --auto-commit \
  --verify-cmd "python -m unittest discover -s tests -v"
```

### 3. 异构独立代码审查（`review`）

```bash
# 审查当前工作区未提交改动
python codex_bridge.py review \
  --repo /path/to/my-app \
  --uncommitted \
  --prompt "重点检查路径安全、子进程超时与资源泄漏"

# 对比基线分支 main 做增量审查
python codex_bridge.py review \
  --repo /path/to/my-app \
  --base main
```

### 4. 查看三池实时额度与桥接任务

```bash
# 强制刷新采集 Gemini / Codex Plus / Claude 额度、活跃度与路由建议
python codex_bridge.py quota --force

# 列出全部隔离任务状态、轮次与缓存命中率
python codex_bridge.py list
```

### 5. 独立运行本地 Web 控制台

无需启动 Antigravity。以下命令任选一条，默认自动打开 `http://127.0.0.1:8765/`，按 Ctrl+C 停止服务。

```shell
python codex_bridge.py serve
python web_server.py
python codex_bridge.py web --port 8766 --no-open
```

安装 CLI 后也可使用 `antigravity-orbit-web`。用 `--state-dir` 指向已有任务目录，用 `--html` 指定支持双模的面板文件。顶栏显示「Web 独立模式」，可切换深浅色并在浏览器中保存偏好。

默认仅监听回环地址。**谨慎使用 `--allow-remote`**，它会放宽 Host 与来源限制。任何能读取首页的人都能取得会话令牌并调用任务清理接口，请勿将端口暴露到公网。

---

## 安装 Antigravity MCP App 插件

本仓库在 [`examples/antigravity-orbit-plugin/`](examples/antigravity-orbit-plugin/) 提供了即用型插件模板：

1. 将 `examples/antigravity-orbit-plugin/` 复制到 Antigravity 插件目录（通常为 `~/.gemini/config/plugins/antigravity-orbit/`）。
2. 将目录内的 `mcp_config.example.json` 复制为 `mcp_config.json`，替换以下占位符：
   - `<PYTHON_BIN>`：本机 Python 3.10+ 可执行文件路径（如 `python3` 或 `/path/to/python`）
   - `<REPO_DIR>`：本仓库克隆后的绝对路径
   - `<OPTIONAL_AGY_BIN>` / `<OPTIONAL_PROJECTS_ROOT>`：按需填写，不需要的可直接删除对应行
3. 重启或刷新 Antigravity MCP 服务后，即可在侧边栏打开 **Antigravity Orbit · 三池监工台**。

---

## 环境变量参考

优先级：**CLI 参数 > 环境变量 > 跨平台内置默认值**（所有 `ORBIT_*` 环境变量均向下兼容旧前缀 `TRIBODY_*`）。

| 环境变量 | 适用模块 | 说明 | 默认值 |
|---|---|---|---|
| `CODEX_BRIDGE_STATE_DIR` | `codex_bridge.py` / `mcp_app_server.py` / `web_server.py` | 任务状态（`tasks.json`）与输出留痕目录 | `<repo>/state` |
| `CODEX_BRIDGE_WORKTREE_ROOT` | `codex_bridge.py` | Git Worktree 统一隔离根目录 | `<repo>/../_worktrees` |
| `CODEX_BRIDGE_TRIBODY_DIR` | `codex_bridge.py` | 可选外部遥测目录（`data/inbox` 不存在时静默跳过） | `<repo>/../TriBody-Agents` |
| `CODEX_BRIDGE_MODEL` | `codex_bridge.py` | `start` / `review` 默认 Codex 模型名 | `gpt-6.3-astra` |
| `CODEX_BRIDGE_CODEX_BIN` | `codex_bridge.py` | CLI 调用的 `codex` 可执行文件路径（次优先 `ORBIT_CODEX_BIN`） | `codex` |
| `ORBIT_AGY_BIN` | `quota_monitor.py` | `agy` CLI 可执行文件路径（兼容 `TRIBODY_AGY_BIN`） | 自动探测 `PATH` 与平台默认路径 |
| `ORBIT_CODEX_BIN` | `quota_monitor.py` / `codex_bridge.py` | `codex` 可执行文件路径（兼容 `TRIBODY_CODEX_BIN`） | 自动探测 `PATH` 与平台默认路径 |
| `CODEX_HOME` | `quota_monitor.py` | Codex 本地配置与 `sessions/` 根目录 | `~/.codex` |
| `ORBIT_GEMINI_ROOT` | `quota_monitor.py` / `workspace_context_monitor.py` | Antigravity / Gemini 本地数据目录（兼容 `TRIBODY_GEMINI_ROOT`） | `~/.gemini` |
| `ORBIT_BRAIN_ROOT` | `workspace_context_monitor.py` | 会话日志 `brain/` 根目录（兼容 `TRIBODY_BRAIN_ROOT`） | `<ORBIT_GEMINI_ROOT>/antigravity/brain` |
| `ORBIT_PROJECTS_ROOT` | `workspace_context_monitor.py` | 扫描活跃 Git 项目的上级目录（兼容 `TRIBODY_PROJECTS_ROOT`） | `<repo>/..` |
| `ORBIT_REMOTE_DIR` | `workspace_context_monitor.py` | 可选远控状态目录（相对 `ORBIT_PROJECTS_ROOT` 或绝对路径）；未设置时不渲染 | 未启用 |
| `ORBIT_MONITOR_HTML` | `mcp_app_server.py` / `web_server.py` | 覆盖前端单文件 HTML 产物路径（兼容 `TRIBODY_MONITOR_HTML`） | `<repo>/ui/monitor.html` |
| `ORBIT_DISABLE_WARMUP` | `mcp_app_server.py` / `web_server.py` | 设为 `1` 时禁用启动后台额度预热（常用于测试，MCP 另兼容 `TRIBODY_DISABLE_WARMUP`） | 未设置 |

---

## 项目目录结构

```text
antigravity-orbit/
├── codex_bridge.py                 # CLI 主入口（start/resume/review/inspect/merge/cleanup/list/quota）
├── quota_monitor.py                # 三池实时额度与忙闲采集引擎（SWR 异步缓存 + 并发采集）
├── workspace_context_monitor.py    # 工作区项目健康度、MCP 连接器与会话上下文体检
├── web_server.py                   # 独立本地 HTTP 控制台与任务 API
├── mcp_app_server.py               # 纯标准库 MCP over stdio 服务端
├── ui/
│   └── monitor.html                # 预编译单文件零外链双模面板（开箱即用）
├── web-src/                        # 前端源码（@modelcontextprotocol/ext-apps + esbuild）
├── examples/
│   └── antigravity-orbit-plugin/   # Antigravity 插件配置模板（plugin.json / mcp_config / logo）
├── tests/                          # unittest 单元测试与真实 MCP stdio 集成测试
├── state/                          # 本地运行时状态目录（由 .gitignore 忽略）
├── pyproject.toml
├── STATUS.md                       # 架构设计与工程防踩坑记录
├── LICENSE
└── README.md
```

---

## 前端开发与运行测试

### 重新构建双模前端面板（可选）

仓库已包含预编译好的 `ui/monitor.html`，普通用户无需安装 Node.js。如需修改 `web-src/src/*`：

```bash
cd web-src
npm install
npm run build
```

### 运行全量测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源，欢迎提交 Issue 与 Pull Request。
