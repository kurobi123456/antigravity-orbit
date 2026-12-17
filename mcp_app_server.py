#!/usr/bin/env python3
"""纯 Python 标准库零依赖 MCP App 服务端（三池监工台）。

严格遵循 MCP over stdio（每行一条 JSON-RPC 2.0，UTF-8 无缓冲）：
- 所有日志仅写入 sys.stderr，绝不污染 sys.stdout；
- 暴露 `ui://codex-bridge/monitor.html` MCP App 资源；
- 暴露 `open_monitor`（挂载 aux_pane 与 global 入口）及 3 个 app-only 工具（`get_snapshot`、`inspect_task`、`cleanup_task`）。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import codex_bridge  # noqa: E402
from quota_monitor import QuotaMonitorService  # noqa: E402

UI_RESOURCE_URI = "ui://antigravity-orbit/monitor.html"
UI_MIME_TYPE = "text/html;profile=mcp-app"
DEFAULT_HTML_PATH = BASE_DIR / "ui" / "monitor.html"
SERVER_INFO = {"name": "antigravity-orbit", "version": "0.1.0"}
DEFAULT_PROTOCOL_VERSION = "2025-03-26"


def _log(msg: str) -> None:
    """安全输出服务端日志到 stderr。"""
    try:
        sys.stderr.write(f"[antigravity-orbit] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _format_pool_brief(name: str, pool: dict[str, Any]) -> str:
    """将单池额度格式化为简明中文摘要片段。"""
    if not isinstance(pool, dict) or not pool.get("available"):
        return f"{name} 暂不可用"
    eff = pool.get("effective_remaining_pct")
    win = pool.get("tightest_window") or "-"
    five = (pool.get("five_hour") or {}).get("remaining_pct")
    week = (pool.get("weekly") or {}).get("remaining_pct")
    five_s = f"{five:.1f}%" if five is not None else "-"
    week_s = f"{week:.1f}%" if week is not None else "-"
    eff_s = f"{eff:.1f}%" if eff is not None else "-"
    return f"{name} 最紧 {eff_s}({win}) [5h {five_s} / 7d {week_s}]"


def _format_snapshot_summary(snapshot: dict[str, Any]) -> str:
    """生成给模型读取的简明中文快照摘要。"""
    pools = snapshot.get("pools") or {}
    advice = snapshot.get("routing_advice") or {}
    tasks = snapshot.get("tasks") or []
    active_count = sum(1 for t in tasks if isinstance(t, dict) and t.get("status") == "active")

    parts = [
        _format_pool_brief("Gemini", pools.get("gemini") or {}),
        _format_pool_brief("Codex Plus", pools.get("codex") or {}),
        _format_pool_brief("Claude", pools.get("claude") or {}),
    ]
    return (
        "三池实时额度："
        + "；".join(parts)
        + f"。Codex Bridge 任务总数 {len(tasks)}（活跃 {active_count}）。"
        + f"路由建议（{advice.get('level', 'ok')}）：{advice.get('summary', '')}"
    )


class AntigravityOrbitMcpServer:
    """MCP App JSON-RPC 2.0 协议处理器。"""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        html_path: Path | None = None,
        service: QuotaMonitorService | None = None,
    ) -> None:
        env_state = os.environ.get("CODEX_BRIDGE_STATE_DIR", "").strip()
        self.state_dir = (
            Path(state_dir).expanduser().resolve()
            if state_dir is not None
            else (Path(env_state).expanduser().resolve() if env_state else codex_bridge.DEFAULT_STATE_DIR)
        )
        env_html = (
            os.environ.get("ORBIT_MONITOR_HTML", "").strip()
            or os.environ.get("TRIBODY_MONITOR_HTML", "").strip()
        )
        self.html_path = (
            Path(html_path).expanduser().resolve()
            if html_path is not None
            else (Path(env_html).expanduser().resolve() if env_html else DEFAULT_HTML_PATH)
        )
        self.service = service or QuotaMonitorService(self.state_dir)

    def _tools_definitions(self) -> list[dict[str, Any]]:
        """返回服务端声明的 4 个 MCP 工具定义。"""
        return [
            {
                "name": "open_monitor",
                "title": "三池监工台",
                "description": (
                    "打开原生三池额度与 Codex Bridge 隔离任务监工台，"
                    "展示 Gemini、Codex Plus 与 Claude 实时余量、缓存命中率及工作区与上下文体检。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "force_quota_refresh": {
                            "type": "boolean",
                            "description": "是否强制重新查询 agy 最新额度",
                        }
                    },
                    "additionalProperties": False,
                },
                "_meta": {
                    "ui": {"resourceUri": UI_RESOURCE_URI},
                    "com.google.antigravity/ui": {
                        "entrypoints": [
                            {"type": "aux_pane", "title": "三池监工台"},
                            {"type": "global", "title": "三池监工台"},
                        ]
                    },
                },
            },
            {
                "name": "get_snapshot",
                "title": "获取三池实时快照",
                "description": "获取三池实时余量、活跃度、隔离任务、工作区与上下文体检快照。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "force_quota_refresh": {
                            "type": "boolean",
                            "description": "是否强制重新查询 agy 最新额度",
                        }
                    },
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "get_context_health",
                "title": "获取实时上下文体检",
                "description": "毫秒级读取当前激活会话与实时 token 水位（不触发额度或 git 扫描）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "inspect_task",
                "title": "检查隔离任务详情",
                "description": "检视指定 codex-bridge 任务的 git diff 统计、未提交文件与近期提交记录。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "目标任务 ID",
                        }
                    },
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "cleanup_task",
                "title": "清理隔离任务",
                "description": "安全移除指定任务对应的 git worktree 与分支，并返回最新快照。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "目标任务 ID",
                        },
                        "force": {
                            "type": "boolean",
                            "description": "是否强制移除存在未提交改动的 worktree",
                        },
                    },
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
        ]

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """分发工具调用并确保永不抛出未捕获异常。"""
        if name in ("open_monitor", "get_snapshot"):
            force = bool(arguments.get("force_quota_refresh", False))
            snapshot = self.service.get_snapshot(force_quota_refresh=force)
            return {
                "content": [{"type": "text", "text": _format_snapshot_summary(snapshot)}],
                "structuredContent": snapshot,
            }

        if name == "get_context_health":
            payload = self.service.get_context_health()
            health = payload.get("context_health") or {}
            tok = health.get("estimated_tokens")
            tok_text = f"{tok} token" if isinstance(tok, int) else "暂无数据"
            return {
                "content": [{"type": "text", "text": f"当前会话上下文：{tok_text}"}],
                "structuredContent": payload,
            }

        if name == "inspect_task":
            raw_id = arguments.get("task_id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                err = {"ok": False, "error": "invalid_task_id", "message": "缺少有效的 task_id 参数"}
                return {
                    "content": [{"type": "text", "text": err["message"]}],
                    "structuredContent": err,
                    "isError": True,
                }
            try:
                res = codex_bridge.inspect_task_data(self.state_dir, raw_id)
            except Exception as exc:
                res = {"ok": False, "error": "inspect_failed", "message": f"检视任务失败: {exc}"}
            if res.get("ok"):
                msg = (
                    f"任务 {res.get('task_id')} 状态：{res.get('status')}，"
                    f"缓存命中率 {res.get('cache_hit_pct', 0)}%，"
                    f"新增提交 {len(res.get('commits') or [])} 条。"
                )
            else:
                msg = str(res.get("message") or "检视任务失败")
            return {
                "content": [{"type": "text", "text": msg}],
                "structuredContent": res,
                "isError": not bool(res.get("ok")),
            }

        if name == "cleanup_task":
            raw_id = arguments.get("task_id")
            force = bool(arguments.get("force", False))
            if not isinstance(raw_id, str) or not raw_id.strip():
                err = {"ok": False, "error": "invalid_task_id", "message": "缺少有效的 task_id 参数"}
                return {
                    "content": [{"type": "text", "text": err["message"]}],
                    "structuredContent": err,
                    "isError": True,
                }
            try:
                cleanup_res = codex_bridge.cleanup_task_data(self.state_dir, raw_id, force=force)
            except Exception as exc:
                cleanup_res = {"ok": False, "error": "cleanup_failed", "message": f"清理任务失败: {exc}"}
            snapshot = self.service.get_snapshot(force_quota_refresh=False)
            payload = {"cleanup": cleanup_res, "snapshot": snapshot}
            if cleanup_res.get("ok"):
                msg = f"已清理任务 {cleanup_res.get('task_id')}（worktree={cleanup_res.get('removed_worktree')}, branch={cleanup_res.get('deleted_branch')}）。"
            else:
                msg = str(cleanup_res.get("message") or "清理任务失败")
            return {
                "content": [{"type": "text", "text": msg}],
                "structuredContent": payload,
                "isError": not bool(cleanup_res.get("ok")),
            }

        raise KeyError(name)

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 JSON-RPC 消息；若为 notification（无 id）则返回 None。"""
        if "id" not in msg or msg.get("id") is None:
            # 任何通知消息（如 notifications/initialized）一律静默忽略
            return None

        req_id = msg["id"]
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        try:
            if method == "initialize":
                proto = params.get("protocolVersion")
                if not isinstance(proto, str) or not proto.strip():
                    proto = DEFAULT_PROTOCOL_VERSION
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}, "resources": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "resources/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "resources": [
                            {
                                "uri": UI_RESOURCE_URI,
                                "name": "三池监工台",
                                "mimeType": UI_MIME_TYPE,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }

            if method == "resources/read":
                uri = params.get("uri")
                if uri != UI_RESOURCE_URI:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32002, "message": f"未知资源 URI: {uri}"},
                    }
                if not self.html_path.is_file():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32002, "message": f"前端构建产物不存在: {self.html_path}"},
                    }
                html_text = self.html_path.read_text(encoding="utf-8")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": UI_RESOURCE_URI,
                                "mimeType": UI_MIME_TYPE,
                                "text": html_text,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }

            if method == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": self._tools_definitions()},
                }

            if method == "tools/call":
                tool_name = params.get("name")
                arguments = params.get("arguments")
                if arguments is None:
                    arguments = {}
                if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "无效的 tools/call 参数"},
                    }
                try:
                    result = self._call_tool(tool_name, arguments)
                except KeyError:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": f"未知工具: {tool_name}"},
                    }
                return {"jsonrpc": "2.0", "id": req_id, "result": result}

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"未实现的方法: {method}"},
            }
        except Exception as exc:
            _log(f"处理请求 {method} 异常: {exc}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"内部错误: {exc}"},
            }


TribodyMonitorMcpServer = AntigravityOrbitMcpServer


def serve_stdio(server: AntigravityOrbitMcpServer | None = None) -> int:
    """运行基于 stdio 的并发无缓冲 UTF-8 JSON-RPC 2.0 服务循环。

    使用线程池并发处理请求并用写锁保证 stdout 每行 JSON 原子输出，
    彻底避免慢速额度刷新（agy/codex）阻塞毫秒级实时上下文体检（get_context_health）。
    """
    srv = server or AntigravityOrbitMcpServer()
    # 生产常驻模式后台预热额度缓存（不阻塞 initialize 与首屏响应）
    disable_warmup = (
        os.environ.get("ORBIT_DISABLE_WARMUP", "").strip()
        or os.environ.get("TRIBODY_DISABLE_WARMUP", "").strip()
    )
    if disable_warmup != "1":
        try:
            srv.service.warm_quotas_async()
        except Exception:
            pass

    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    write_lock = threading.Lock()

    def _write_json(obj: dict[str, Any]) -> None:
        encoded = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with write_lock:
            stdout_buf.write(encoded)
            stdout_buf.flush()

    def _dispatch(msg: dict[str, Any]) -> None:
        resp = srv.handle_message(msg)
        if resp is not None:
            _write_json(resp)

    with ThreadPoolExecutor(max_workers=6) as pool:
        while True:
            raw_line = stdin_buf.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _log(f"JSON 解析失败: {exc}")
                _write_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            if not isinstance(msg, dict):
                continue
            pool.submit(_dispatch, msg)

    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
