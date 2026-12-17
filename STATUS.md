# Antigravity Orbit（反重力星盘）架构与状态台账（STATUS.md）

> **定位**：Antigravity MCP App 侧边栏与独立本地 Web 双模控制台「Antigravity Orbit · 三池监工台（`antigravity-orbit`）」+ 零依赖 Codex CLI `git worktree` 隔离续缓存编排器。
> **最后更新**：2026-12-17（当前稳定基线：v0.2.0，已支持独立本地 Web 与 MCP App 双模运行）。

---

## 一、目录与部署架构

项目核心代码与构建产物均集中在仓库根目录；Antigravity 插件配置模板位于 `examples/antigravity-orbit-plugin/`（使用时再注册到用户本地 `~/.gemini/config/plugins/antigravity-orbit/`）：

| 位置 | 文件 / 目录 | 职责说明 |
| :--- | :--- | :--- |
| **仓库主体** | `codex_bridge.py` | 纯 Python 标准库 CLI（`start`/`resume`/`review`/`inspect`/`merge`/`cleanup`/`list`/`quota`/`serve`/`web`），实现 `git worktree` 隔离、`session_id` 续缓存、`--max-rounds 6` 熔断、主仓洁净与测试门禁合并，支持环境变量覆盖默认路径与模型 |
| | `quota_monitor.py` | 三池实时额度与忙闲采集引擎：Gemini & Claude（`agy usage --json`）、Codex Plus（优先 `codex app-server` JSON-RPC，降级 `~/.codex/sessions/**/*.jsonl` 尾部 `rate_limits`）；内置 45s **Stale-While-Revalidate** 异步缓存与双池并行采集 |
| | `workspace_context_monitor.py` | 上下文体检与工作区只读采集：直读 `transcript.jsonl` 最新 `PLANNER_RESPONSE` 官方实测 token + `CHECKPOINT` 压缩计数（140K 警戒 / 180K 参考线，不按字数催压）；结合 `annotations/*.pbtxt` 的 `last_user_view_time` 纳秒落盘序与状态差分防乒乓，实现切会话自动跟随 |
| | `web_server.py` | 标准库多线程 HTTP 服务，默认仅监听回环地址。校验 Host、Origin 与会话令牌，按请求向共用 HTML 注入传输模式和令牌。 |
| | `mcp_app_server.py` | 纯标准库 UTF-8 无缓冲 MCP App stdio 服务端（6 线程并发 + stdout 写锁原子输出，启动后台预热额度），提供资源 `ui://antigravity-orbit/monitor.html` 与 5 个工具：`open_monitor`（`aux_pane` + `global`）、`get_snapshot`、`get_context_health`、`inspect_task`、`cleanup_task`（后 4 个为 `app-only`） |
| | `web-src/` → `ui/monitor.html` | 官方 `@modelcontextprotocol/ext-apps` + `esbuild` 打包为唯一零外链单文件 HTML（兼容默认 CSP `default-src 'none'`）；前端 **0.5s 独立心跳**同步上下文体检与并发活跃星轨 + **15s** 全量同步额度/项目/任务，带 `contextSeq` 防慢快照回滚竞态 |
| | `tests/` | `test_codex_bridge.py` + `test_web_server.py` + `test_quota_and_mcp.py`（含真实 MCP stdio 握手、同毫秒切会话防乒乓、并发星轨与 Claude 分流、SWR 过期防死锁、去本机化环境变量覆盖测试） |
| | `state/` | 运行期本地状态目录（已由 `.gitignore` 忽略） |
| **插件模板** | `examples/antigravity-orbit-plugin/` | `plugin.json`、`mcp_config.example.json`、`assets/logo.svg` |

---

## 二、核心技术决策与防踩坑红线

1. **绝不阻塞上下文体检心跳**：
   - `mcp_app_server.py` 必须保持多线程并发分发 + `stdout` 写锁；`QuotaMonitorService` 使用 `threading.RLock()` 且异步刷新线程必须在锁外启动（避免非重入锁自死锁）；
   - 前端 `refreshContextHealth()` 严禁依赖全量 `state.loading`，并用单调递增 `contextReqSeq / appliedContextSeq` 防止慢回来的 `get_snapshot` 覆盖新切好的会话。
2. **切会话自动跟随防慢一拍与防乒乓**：
   - Antigravity 切换会话时会给离开的旧会话与进入的新会话写入同一毫秒 `last_user_view_time`（旧会话先写、新会话晚 ~10ms 后写）；
   - `workspace_context_monitor.py` 使用 `(focus_ns, ann_mtime_ns, transcript_mtime_ns)` 排序 + `(prev_cid, prev_view_ns)` 状态差分，切走瞬间锁定新会话且后续心跳不来回横跳。
3. **Windows 子进程与 Codex CLI 兼容红线**：
   - 所有子进程必须传 `stdin=subprocess.DEVNULL`（防 PowerShell 等待 stdin 卡死）；
   - `codex exec resume` 与 `review` 不支持 `-C` / `-s`，通过 `cwd=` 与 `-c sandbox_mode="..."` 控制；`--slim`（`--ignore-user-config`）下自动补 `-c approval_policy="never"` 与 Windows `-c windows.sandbox="unelevated"`；
   - Windows PowerShell 执行 npm 命令需用 `npm.cmd`（防执行策略拦截 `npm.ps1`）。
4. **隐私与安全边界**：
   - `quota_monitor.py` 与 `workspace_context_monitor.py` 只读取结构化统计字段（`rate_limits`、`input_tokens`/`cache_read_tokens`/`output_tokens`、`last_user_view_time`、非敏感元数据列），**严禁读取或返回对话正文、摘要与凭据**。
5. **上下文治理口径**：
   - UI 统一称 `token`（不用“词元”）；180K 仅作参考线，不按字数机械催压；已压缩过（`compact_count >= 1`）再次超线时明确提醒直接新开会话接力。

---

## 三、常用开发与运维命令速查

```powershell
# 1. 修改前端 web-src/src/* 后重新打包单文件 HTML（重开侧边栏面板即生效）
Push-Location web-src; node build.mjs; Pop-Location

# 2. 运行全部单元测试
python -m unittest discover -s tests -v

# 3. 修改 Python 后端后热重启运行中的 antigravity-orbit MCP 服务（需在 Antigravity 终端内执行）
if ($env:ANTIGRAVITY_LS_ADDRESS -and $env:ANTIGRAVITY_CSRF_TOKEN) {
  Invoke-RestMethod -Method Post -Uri "http://$($env:ANTIGRAVITY_LS_ADDRESS)/exa.language_server_pb.LanguageServerService/RefreshMcpServers" `
    -Headers @{"x-codeium-csrf-token"=$env:ANTIGRAVITY_CSRF_TOKEN} `
    -ContentType "application/json" -Body '{"serverName":"antigravity-orbit_monitor"}'
}

# 4. 命令行查看三池实时额度与 Codex 任务列表
python codex_bridge.py quota
python codex_bridge.py list

# 5. 独立 Web 控制台（任选其一，默认 127.0.0.1:8765）
python codex_bridge.py serve
python web_server.py --no-open
```

---

## 四、当前状态与后续待办

- [x] 独立 Web 服务、双模前端、浏览器主题切换、CLI 入口及 HTTP 安全边界测试
- [x] 三池实时额度采集（Gemini / Codex Plus / Claude）与原生 Antigravity MCP App 侧边栏落地
- [x] 上下文体检改用 `transcript.jsonl` 官方实测 `token` + 140K/180K 参考线 + 防二次压缩提醒
- [x] 0.5s 轻量并发心跳 + 同毫秒切会话自动跟随 + Stale-While-Revalidate 异步缓存
- [x] 去本机化改造（跨平台路径探测、环境变量覆写、`ORBIT_REMOTE_DIR` 可选开关、开源文档与插件模板）
- [x] Git 初始化与 `.gitignore`、`LICENSE`、`pyproject.toml` 补齐
- [x] 并发星轨 0.5s 心跳同步、防重叠最大角间隙分配、Claude 池模型分流与插件标识统一至 `antigravity-orbit`
