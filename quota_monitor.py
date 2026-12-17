#!/usr/bin/env python3
"""三池真实额度与忙闲采集引擎（Gemini / Codex Plus / Claude）。

纯 Python 3.10+ 标准库实现，零第三方依赖：
1. collect_agy_quotas: 通过 `agy usage --json` 采集 Gemini 与 Claude 5h/7d 真实余量；
2. collect_codex_quota: 仅提取 ~/.codex/sessions/**/*.jsonl 尾部最新 `rate_limits` 结构化字段（严禁读取/返回对话正文或凭据）；
3. collect_live_activity: 只读查询 Antigravity SQLite 活跃会话数、Codex 活跃文件数与 codex-bridge 活跃任务数；
4. build_routing_advice: 基于三池真实有效余量生成健康等级与中文路由建议；
5. QuotaMonitorService: 线程安全 + 45 秒 `agy` 额度缓存，输出供 CLI 与 MCP App 使用的完整快照。
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from workspace_context_monitor import collect_context_health, collect_workspace_context

DEFAULT_AGY_BIN = (
    str(
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        / "agy"
        / "bin"
        / "agy.exe"
    )
    if os.name == "nt"
    else "agy"
)
DEFAULT_CODEX_BIN = (
    str(
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        / "Programs"
        / "OpenAI"
        / "Codex"
        / "bin"
        / "codex.EXE"
    )
    if os.name == "nt"
    else "codex"
)
DEFAULT_AGY_CACHE_TTL = 45.0
DEFAULT_CODEX_CACHE_TTL = 45.0
MAX_CODEX_SESSION_FILES = 25
MAX_CODEX_TAIL_BYTES = 512 * 1024
ANTIGRAVITY_ACTIVE_WINDOW_SEC = 1800.0
CODEX_ACTIVE_WINDOW_SEC = 180.0
_TRANSCRIPT_MODEL_TAIL_BYTES = 128 * 1024

_CODEX_ACTIVE_SCAN_LOCK = threading.Lock()
_CODEX_ACTIVE_SCAN_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}

_FRACTIONAL_SEC_RE = re.compile(r"(\.\d{6})\d+")


def _utc_now() -> datetime:
    """返回当前 UTC datetime。"""
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 字符串。"""
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_datetime_utc(value: Any) -> datetime | None:
    """将 Unix 秒数或 ISO 字符串解析为带 UTC 时区的 datetime，失败返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        # 若字符串本身为纯数字时间戳
        try:
            num = float(raw)
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except ValueError:
            pass
        normalized = raw.replace(" ", "T")
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        normalized = _FRACTIONAL_SEC_RE.sub(r"\1", normalized)
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def _to_utc_iso(value: Any) -> str | None:
    """将时间戳或 ISO 字符串标准化为 UTC ISO-8601（秒级）。"""
    dt = _parse_datetime_utc(value)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _summarize_windows(
    five_hour: dict[str, Any] | None,
    weekly: dict[str, Any] | None,
) -> tuple[float | None, str | None]:
    """计算两窗口中的最紧有效余量及对应窗口标识（'5h' 或 '7d'）。"""
    candidates: list[tuple[str, float]] = []
    if isinstance(five_hour, dict) and five_hour.get("remaining_pct") is not None:
        candidates.append(("5h", float(five_hour["remaining_pct"])))
    if isinstance(weekly, dict) and weekly.get("remaining_pct") is not None:
        candidates.append(("7d", float(weekly["remaining_pct"])))
    if not candidates:
        return None, None
    if len(candidates) == 1:
        return round(candidates[0][1], 1), candidates[0][0]
    five_pct = candidates[0][1]
    week_pct = candidates[1][1]
    if five_pct < week_pct:
        return round(five_pct, 1), "5h"
    return round(week_pct, 1), "7d"


def _empty_pool(source: str, error: str | None = None) -> dict[str, Any]:
    """构造不可用或缺失时的标准池结构。"""
    pool: dict[str, Any] = {
        "available": False,
        "source": source,
        "five_hour": None,
        "weekly": None,
        "effective_remaining_pct": None,
        "tightest_window": None,
    }
    if error:
        pool["error"] = error
    return pool


def _resolve_agy_bin(agy_bin: str | Path | None = None) -> str | None:
    """按优先级定位 agy 可执行文件：参数 -> ORBIT_AGY_BIN / TRIBODY_AGY_BIN -> PATH -> 默认安装路径。"""
    candidates: list[str] = []
    if agy_bin is not None and str(agy_bin).strip():
        candidates.append(str(agy_bin).strip())
    env_bin = os.environ.get("ORBIT_AGY_BIN", "").strip() or os.environ.get("TRIBODY_AGY_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    which_bin = shutil.which("agy")
    if which_bin:
        candidates.append(which_bin)
    candidates.append(DEFAULT_AGY_BIN)

    for item in candidates:
        p = Path(item).expanduser()
        if p.is_file():
            return str(p)
        resolved = shutil.which(item)
        if resolved:
            return resolved
    return None


def _parse_agy_group(group: dict[str, Any]) -> dict[str, Any]:
    """解析 agy groups 中单个模型组的 5h 与 weekly 窗口。"""
    five_hour: dict[str, Any] | None = None
    weekly: dict[str, Any] | None = None
    for bucket in group.get("buckets") or []:
        if not isinstance(bucket, dict):
            continue
        frac = bucket.get("remaining_fraction")
        if frac is None:
            continue
        try:
            pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 1)
        except (TypeError, ValueError):
            continue
        resets_at = _to_utc_iso(bucket.get("reset_time"))
        win = str(bucket.get("window") or "").lower()
        bid = str(bucket.get("id") or "").lower()
        entry = {"remaining_pct": pct, "resets_at": resets_at}
        if win == "5h" or "5h" in bid:
            five_hour = entry
        elif win == "weekly" or "weekly" in bid:
            weekly = entry

    eff, tightest = _summarize_windows(five_hour, weekly)
    return {
        "available": (five_hour is not None or weekly is not None),
        "source": "agy",
        "five_hour": five_hour,
        "weekly": weekly,
        "effective_remaining_pct": eff,
        "tightest_window": tightest,
    }


def collect_agy_quotas(
    agy_bin: str | Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """调用 `agy usage --json` 并解析 Gemini 与 Claude 两池真实余量。"""
    bin_path = _resolve_agy_bin(agy_bin)
    now_iso = _utc_now_iso()
    if not bin_path:
        err = "未找到 agy 可执行文件"
        return {
            "ok": False,
            "source": "agy",
            "collected_at": now_iso,
            "error": err,
            "gemini": _empty_pool("agy", err),
            "claude": _empty_pool("agy", err),
        }

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        proc = subprocess.run(
            [bin_path, "usage", "--json"],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        err = f"agy usage --json 超时（>{timeout}s）"
        return {
            "ok": False,
            "source": "agy",
            "collected_at": now_iso,
            "error": err,
            "gemini": _empty_pool("agy", err),
            "claude": _empty_pool("agy", err),
        }
    except OSError as exc:
        err = f"调用 agy 失败: {exc}"
        return {
            "ok": False,
            "source": "agy",
            "collected_at": now_iso,
            "error": err,
            "gemini": _empty_pool("agy", err),
            "claude": _empty_pool("agy", err),
        }

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        err = f"agy 返回非零退出码 {proc.returncode}" + (f": {detail}" if detail else "")
        return {
            "ok": False,
            "source": "agy",
            "collected_at": now_iso,
            "error": err,
            "gemini": _empty_pool("agy", err),
            "claude": _empty_pool("agy", err),
        }

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        err = f"agy JSON 解析失败: {exc}"
        return {
            "ok": False,
            "source": "agy",
            "collected_at": now_iso,
            "error": err,
            "gemini": _empty_pool("agy", err),
            "claude": _empty_pool("agy", err),
        }

    groups = (
        payload.get("command", {}).get("data", {}).get("groups", [])
        if isinstance(payload, dict)
        else []
    )
    gemini_pool: dict[str, Any] | None = None
    claude_pool: dict[str, Any] | None = None

    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "").lower()
        bucket_ids = [str(b.get("id") or "").lower() for b in (group.get("buckets") or []) if isinstance(b, dict)]
        if "gemini" in name or any(bid.startswith("gemini") for bid in bucket_ids):
            gemini_pool = _parse_agy_group(group)
        elif "claude" in name or "3p" in name or any(bid.startswith("3p-") for bid in bucket_ids):
            claude_pool = _parse_agy_group(group)

    if gemini_pool is None:
        gemini_pool = _empty_pool("agy", "未在 agy 输出中匹配到 Gemini 分组")
    if claude_pool is None:
        claude_pool = _empty_pool("agy", "未在 agy 输出中匹配到 Claude 分组")

    return {
        "ok": bool(gemini_pool.get("available") or claude_pool.get("available")),
        "source": "agy",
        "collected_at": now_iso,
        "gemini": gemini_pool,
        "claude": claude_pool,
    }


def _default_codex_sessions_dir() -> Path:
    """获取默认 Codex 会话目录（支持 CODEX_HOME 覆盖）。"""
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    if codex_home:
        return Path(codex_home).expanduser() / "sessions"
    return Path.home() / ".codex" / "sessions"


def _resolve_codex_bin(codex_bin: str | Path | None = None) -> str | None:
    """按优先级定位 codex 可执行文件：参数 -> ORBIT_CODEX_BIN / TRIBODY_CODEX_BIN -> PATH -> 默认安装路径。"""
    candidates: list[str] = []
    if codex_bin is not None and str(codex_bin).strip():
        candidates.append(str(codex_bin).strip())
    env_bin = os.environ.get("ORBIT_CODEX_BIN", "").strip() or os.environ.get("TRIBODY_CODEX_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    which_bin = shutil.which("codex")
    if which_bin:
        candidates.append(which_bin)
    candidates.append(DEFAULT_CODEX_BIN)

    for item in candidates:
        p = Path(item).expanduser()
        if p.is_file():
            return str(p)
        resolved = shutil.which(item)
        if resolved:
            return resolved
    return None


def _iter_lines_reversed(path: Path, chunk_size: int = 65536, max_bytes: int | None = None):
    """从文件尾部逆序逐行读取 UTF-8 文本，可限制最大回扫字节数避免扫描超大历史日志。"""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        stop_pos = max(0, file_size - max_bytes) if max_bytes is not None and max_bytes > 0 else 0
        pos = file_size
        remainder = b""
        while pos > stop_pos:
            read_len = min(chunk_size, pos - stop_pos)
            pos -= read_len
            fh.seek(pos, os.SEEK_SET)
            chunk = fh.read(read_len) + remainder
            parts = chunk.split(b"\n")
            remainder = parts[0]
            for raw in reversed(parts[1:]):
                if raw:
                    yield raw.decode("utf-8", errors="replace")
        if remainder and stop_pos == 0:
            yield remainder.decode("utf-8", errors="replace")


def _parse_codex_window(win: Any) -> dict[str, Any] | None:
    """将 Codex rate_limits 的 primary/secondary 窗口（兼容 snake_case 与 camelCase）转为剩余百分比与重置时间。"""
    if not isinstance(win, dict):
        return None
    used = win.get("used_percent")
    if used is None:
        used = win.get("usedPercent")
    if used is None:
        return None
    try:
        remaining_pct = round(max(0.0, min(100.0, 100.0 - float(used))), 1)
    except (TypeError, ValueError):
        return None
    raw_resets = win.get("resets_at") if win.get("resets_at") is not None else win.get("resetsAt")
    resets_at = _to_utc_iso(raw_resets)
    window_minutes = (
        win.get("window_minutes")
        if win.get("window_minutes") is not None
        else win.get("windowDurationMins")
    )
    parsed_minutes = int(window_minutes) if isinstance(window_minutes, (int, float)) else None
    return {
        "remaining_pct": remaining_pct,
        "resets_at": resets_at,
        "window_minutes": parsed_minutes,
    }


def _extract_rate_limits_from_obj(obj: Any) -> dict[str, Any] | None:
    """仅从 JSON 行中提取 rate_limits 对象，绝不触碰对话正文或凭据字段。"""
    if not isinstance(obj, dict):
        return None
    rl = obj.get("rate_limits")
    if isinstance(rl, dict) and ("primary" in rl or "secondary" in rl):
        return rl
    payload = obj.get("payload")
    if isinstance(payload, dict):
        rl_nested = payload.get("rate_limits")
        if isinstance(rl_nested, dict) and ("primary" in rl_nested or "secondary" in rl_nested):
            return rl_nested
    return None


def _parse_app_server_rate_limits(result: Any) -> dict[str, Any] | None:
    """从 codex app-server account/rateLimits/read 结果中提取标准池结构（不保留账号敏感字段）。"""
    if not isinstance(result, dict):
        return None
    rl = result.get("rateLimits")
    if not isinstance(rl, dict) or (rl.get("primary") is None and rl.get("secondary") is None):
        by_id = result.get("rateLimitsByLimitId")
        if isinstance(by_id, dict):
            cand = by_id.get("codex")
            if isinstance(cand, dict):
                rl = cand
            else:
                for val in by_id.values():
                    if isinstance(val, dict) and (val.get("primary") is not None or val.get("secondary") is not None):
                        rl = val
                        break
    if not isinstance(rl, dict):
        return None

    five_hour = _parse_codex_window(rl.get("primary"))
    weekly = _parse_codex_window(rl.get("secondary"))
    if five_hour is None and weekly is None:
        return None
    eff, tightest = _summarize_windows(five_hour, weekly)
    plan_type = rl.get("planType") if rl.get("planType") is not None else rl.get("plan_type")
    reached = rl.get("rateLimitReachedType") or rl.get("rate_limit_reached_type")
    return {
        "available": True,
        "source": "codex_app_server",
        "five_hour": five_hour,
        "weekly": weekly,
        "primary": five_hour,
        "secondary": weekly,
        "effective_remaining_pct": eff,
        "tightest_window": tightest,
        "plan_type": str(plan_type) if plan_type is not None else None,
        "limit_reached": bool(reached) or (result.get("ordinaryUsageAllowed") is False),
        "synced_at": _utc_now_iso(),
    }


def collect_codex_quota_live(
    codex_bin: str | Path | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """通过官方 `codex app-server` stdio JSON-RPC 实时读取 account/rateLimits/read。"""
    bin_path = _resolve_codex_bin(codex_bin)
    if not bin_path:
        pool = _empty_pool("codex_app_server", "未找到 codex 可执行文件")
        pool["plan_type"] = None
        pool["synced_at"] = None
        return pool

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen([bin_path, "app-server"], **popen_kwargs)
    except OSError as exc:
        pool = _empty_pool("codex_app_server", f"启动 codex app-server 失败: {exc}")
        pool["plan_type"] = None
        pool["synced_at"] = None
        return pool

    line_queue: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        assert proc is not None and proc.stdout is not None
        try:
            for raw in proc.stdout:
                line_queue.put(raw)
        except Exception:
            pass
        finally:
            line_queue.put(None)

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    deadline = time.monotonic() + max(1.0, float(timeout))

    def _send(obj: dict[str, Any]) -> None:
        assert proc is not None and proc.stdin is not None
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _wait_response(target_id: int) -> dict[str, Any] | None:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            try:
                line = line_queue.get(timeout=min(0.25, rem))
            except queue.Empty:
                if proc is not None and proc.poll() is not None:
                    return None
                continue
            if line is None:
                return None
            text = line.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == target_id:
                return msg

    try:
        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "antigravity-orbit", "version": "0.2.0"},
                    "capabilities": {"experimentalApi": True},
                },
            }
        )
        init_resp = _wait_response(1)
        if init_resp is None or "error" in init_resp:
            err = "codex app-server initialize 超时或失败"
            pool = _empty_pool("codex_app_server", err)
            pool["plan_type"] = None
            pool["synced_at"] = None
            return pool

        _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        _send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
        rl_resp = _wait_response(2)
        if rl_resp is None:
            pool = _empty_pool("codex_app_server", f"account/rateLimits/read 超时（>{timeout}s）")
            pool["plan_type"] = None
            pool["synced_at"] = None
            return pool
        if "error" in rl_resp:
            err_obj = rl_resp.get("error")
            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            pool = _empty_pool("codex_app_server", f"Codex 实时接口返回错误: {err_msg}")
            pool["plan_type"] = None
            pool["synced_at"] = None
            return pool

        parsed = _parse_app_server_rate_limits(rl_resp.get("result"))
        if parsed is None:
            pool = _empty_pool("codex_app_server", "Codex 实时接口未返回有效额度窗口")
            pool["plan_type"] = None
            pool["synced_at"] = None
            return pool
        return parsed
    except (OSError, ValueError) as exc:
        pool = _empty_pool("codex_app_server", f"Codex 实时接口通信异常: {exc}")
        pool["plan_type"] = None
        pool["synced_at"] = None
        return pool
    finally:
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass


def _collect_codex_quota_from_sessions(sessions_dir: str | Path | None = None) -> dict[str, Any]:
    """离线兜底：扫描最近 Codex 会话 JSONL 尾部，按真实事件时间戳选出最新有效 `rate_limits`。"""
    root = Path(sessions_dir).expanduser() if sessions_dir is not None else _default_codex_sessions_dir()
    if not root.is_dir():
        pool = _empty_pool("codex_sessions", "未找到 Codex 会话目录")
        pool["plan_type"] = None
        pool["synced_at"] = None
        return pool

    try:
        candidates: list[tuple[float, Path]] = []
        for path in root.rglob("*.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, path))
    except OSError as exc:
        pool = _empty_pool("codex_sessions", f"扫描会话目录失败: {exc}")
        pool["plan_type"] = None
        pool["synced_at"] = None
        return pool

    candidates.sort(key=lambda item: item[0], reverse=True)
    best_ts: float = -1.0
    best_pool: dict[str, Any] | None = None

    for mtime, path in candidates[:MAX_CODEX_SESSION_FILES]:
        try:
            for line in _iter_lines_reversed(path, max_bytes=MAX_CODEX_TAIL_BYTES):
                if '"rate_limits"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rl = _extract_rate_limits_from_obj(obj)
                if rl is None:
                    continue
                five_hour = _parse_codex_window(rl.get("primary"))
                weekly = _parse_codex_window(rl.get("secondary"))
                if five_hour is None and weekly is None:
                    continue
                eff, tightest = _summarize_windows(five_hour, weekly)
                event_dt = _parse_datetime_utc(obj.get("timestamp")) or _parse_datetime_utc(mtime)
                event_ts = event_dt.timestamp() if event_dt is not None else mtime
                synced_at = _to_utc_iso(event_dt.timestamp() if event_dt is not None else mtime)
                plan_type = rl.get("plan_type")
                candidate_pool = {
                    "available": True,
                    "source": "codex_sessions",
                    "five_hour": five_hour,
                    "weekly": weekly,
                    "primary": five_hour,
                    "secondary": weekly,
                    "effective_remaining_pct": eff,
                    "tightest_window": tightest,
                    "plan_type": str(plan_type) if plan_type is not None else None,
                    "synced_at": synced_at,
                }
                if event_ts > best_ts:
                    best_ts = event_ts
                    best_pool = candidate_pool
                break
        except OSError:
            continue

    if best_pool is not None:
        return best_pool

    pool = _empty_pool("codex_sessions", "最近会话中未发现 rate_limits 事件")
    pool["plan_type"] = None
    pool["synced_at"] = None
    return pool


def collect_codex_quota(
    sessions_dir: str | Path | None = None,
    *,
    codex_bin: str | Path | None = None,
    prefer_live: bool | None = None,
    live_timeout: float = 10.0,
) -> dict[str, Any]:
    """优先通过官方 `codex app-server` 获取实时额度，不可用时降级为本地会话按事件时间择新。"""
    use_live = (sessions_dir is None) if prefer_live is None else bool(prefer_live)
    live_err: str | None = None
    if use_live:
        live_pool = collect_codex_quota_live(codex_bin=codex_bin, timeout=live_timeout)
        if live_pool.get("available"):
            return live_pool
        live_err = str(live_pool.get("error") or "").strip() or None

    fallback = _collect_codex_quota_from_sessions(sessions_dir=sessions_dir)
    if live_err and not fallback.get("available"):
        fallback["error"] = f"{live_err}；离线兜底失败: {fallback.get('error', '')}".strip("； ")
    elif live_err and fallback.get("available"):
        fallback["live_fallback_reason"] = live_err
    return fallback


def _extract_workspace_label(workspace_uris: Any, project_id: Any = None) -> str:
    """从 workspace_uris 或 project_id 提取简洁的本地工作区名称。"""
    raw = str(workspace_uris or "").strip()
    first = ""
    if raw.startswith("["):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                first = next((str(x).strip() for x in items if isinstance(x, str) and str(x).strip()), "")
        except ValueError:
            first = ""
    elif raw:
        first = raw

    if first:
        cleaned = first.replace("\\", "/").rstrip("/")
        if cleaned.lower().startswith("file://"):
            from urllib.parse import unquote

            cleaned = unquote(cleaned.split("://", 1)[1]).rstrip("/")
        name = cleaned.rsplit("/", 1)[-1].strip()
        if name:
            return name

    pid = str(project_id or "").strip()
    if pid and pid != "outside-of-project":
        return pid
    return "日常会话"


@lru_cache(maxsize=128)
def _detect_session_pool_from_transcript(path_str: str, mtime_ns: int, size: int) -> str:
    """只读提取 transcript.jsonl 尾部最新模型名以区分 gemini / claude 池（绝不返回正文）。"""
    del mtime_ns, size
    path = Path(path_str)
    try:
        for line in _iter_lines_reversed(path, max_bytes=_TRANSCRIPT_MODEL_TAIL_BYTES):
            if '"model"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            model = obj.get("model")
            if isinstance(model, str) and model.strip():
                return "claude" if "claude" in model.lower() else "gemini"
    except OSError:
        pass
    return "gemini"


def _resolve_antigravity_session_runtime(
    gemini_home: Path,
    cid: str,
) -> tuple[str, float]:
    """根据 brain/<cid> 的 transcript.jsonl 返回 (pool, transcript_mtime)。"""
    if not cid:
        return "gemini", 0.0
    transcript = gemini_home / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        if not transcript.is_file():
            return "gemini", 0.0
        st = transcript.stat()
    except OSError:
        return "gemini", 0.0
    pool = _detect_session_pool_from_transcript(str(transcript), st.st_mtime_ns, st.st_size)
    return pool, st.st_mtime


def _collect_antigravity_active_tasks_in_db(
    db_path: Path,
    now_ts: float,
    *,
    gemini_home: Path | None = None,
) -> list[dict[str, Any]]:
    """只读查询单个 conversation_summaries.db 中近期运行中的会话元数据（绝不读取正文/摘要）。"""
    if not db_path.is_file():
        return []
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        cols = {
            str(row[1]).lower()
            for row in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            if len(row) > 1
        }
        if not {"status", "killed", "last_modified_time"}.issubset(cols):
            return []

        select_fields = [
            "conversation_id" if "conversation_id" in cols else "'' AS conversation_id",
            "title" if "title" in cols else "'' AS title",
            "workspace_uris" if "workspace_uris" in cols else "'' AS workspace_uris",
            "project_id" if "project_id" in cols else "'' AS project_id",
            "parent_conversation_id" if "parent_conversation_id" in cols else "'' AS parent_conversation_id",
            "agent_name" if "agent_name" in cols else "'' AS agent_name",
            "last_modified_time",
        ]
        where_active = (
            "(status = 'CASCADE_RUN_STATUS_RUNNING' OR not_fully_idle != 0) AND killed = 0"
            if "not_fully_idle" in cols
            else "status = 'CASCADE_RUN_STATUS_RUNNING' AND killed = 0"
        )
        rows = conn.execute(
            f"SELECT {', '.join(select_fields)} FROM conversation_summaries WHERE {where_active}"
        ).fetchall()

        g_home = gemini_home or db_path.parent.parent
        items: list[dict[str, Any]] = []
        for idx, row in enumerate(rows, start=1):
            cid, title, ws_uris, project_id, parent_cid, agent_name, raw_ts = row
            dt = _parse_datetime_utc(raw_ts)
            cid_str = str(cid or "").strip()
            pool_key, transcript_mtime = _resolve_antigravity_session_runtime(g_home, cid_str)
            db_ts = dt.timestamp() if dt is not None else 0.0
            fresh_ts = max(db_ts, transcript_mtime)
            if fresh_ts <= 0.0 or (now_ts - fresh_ts) > ANTIGRAVITY_ACTIVE_WINDOW_SEC:
                continue
            title_str = str(title or "").strip()
            parent_str = str(parent_cid or "").strip()
            agent_str = str(agent_name or "").strip()
            ws_label = _extract_workspace_label(ws_uris, project_id)
            short_id = cid_str[:8] if cid_str else f"run-{idx}"
            if title_str:
                display_name = title_str
            elif parent_str and agent_str:
                display_name = f"{ws_label} · {agent_str}" if ws_label != "日常会话" else f"子代理 · {agent_str}"
            elif ws_label != "日常会话":
                display_name = f"{ws_label} · {short_id}"
            else:
                display_name = f"Antigravity 会话 {short_id}"
            items.append(
                {
                    "id": f"agy:{cid_str or f'{db_path.parent.name}-{idx}'}",
                    "name": display_name,
                    "pool": pool_key,
                    "source": "antigravity",
                    "kind": "subagent" if parent_str else "session",
                    "workspace": ws_label,
                    "updated_at": _to_utc_iso(fresh_ts) or (dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""),
                    "_sort_ts": fresh_ts,
                }
            )
        return items
    except (sqlite3.Error, OSError, ValueError):
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _count_antigravity_active_in_db(db_path: Path, now_ts: float) -> int:
    """只读查询单个 conversation_summaries.db 的近期活跃运行中会话数。"""
    return len(_collect_antigravity_active_tasks_in_db(db_path, now_ts))


def _collect_recent_codex_session_files(sessions_dir: Path, now_ts: float) -> list[dict[str, Any]]:
    """收集最近 90 秒内被修改的 Codex 会话文件元数据（绝不读取对话正文）。"""
    if not sessions_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    try:
        for path in sessions_dir.rglob("*.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if (now_ts - mtime) <= CODEX_ACTIVE_WINDOW_SEC:
                stem = path.stem
                short_stem = stem[-12:] if len(stem) > 12 else stem
                items.append(
                    {
                        "id": f"codex-session:{stem}",
                        "stem": stem,
                        "name": f"Codex 会话 · {short_stem}",
                        "pool": "codex",
                        "source": "codex_session",
                        "kind": "session",
                        "updated_at": _to_utc_iso(mtime),
                        "_sort_ts": mtime,
                    }
                )
    except OSError:
        return []
    items.sort(key=lambda x: float(x.get("_sort_ts") or 0.0), reverse=True)
    return items


def _count_recent_codex_session_files(sessions_dir: Path, now_ts: float) -> int:
    """统计最近 90 秒内被修改的 Codex 会话文件数。"""
    return len(_collect_recent_codex_session_files(sessions_dir, now_ts))


def _load_bridge_tasks_safe(state_dir: Path) -> dict[str, Any]:
    """安全读取 codex-bridge/state/tasks.json，容错返回空任务表。"""
    tasks_file = state_dir / "tasks.json"
    if not tasks_file.is_file():
        return {}
    try:
        raw = json.loads(tasks_file.read_text(encoding="utf-8"))
        tasks = raw.get("tasks") if isinstance(raw, dict) else None
        return tasks if isinstance(tasks, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _collect_recent_codex_session_files_cached(
    sessions_dir: Path,
    now_ts: float,
    cache_ttl: float = 0.0,
) -> list[dict[str, Any]]:
    """支持短 TTL 缓存的 Codex 活跃会话扫描，避免 0.5s 高频心跳重复遍历目录。"""
    if cache_ttl <= 0.0:
        return _collect_recent_codex_session_files(sessions_dir, now_ts)
    key = str(sessions_dir)
    mono = time.monotonic()
    with _CODEX_ACTIVE_SCAN_LOCK:
        cached = _CODEX_ACTIVE_SCAN_CACHE.get(key)
        if cached is not None and (mono - cached[0]) < cache_ttl:
            return [dict(item) for item in cached[1]]
    fresh = _collect_recent_codex_session_files(sessions_dir, now_ts)
    with _CODEX_ACTIVE_SCAN_LOCK:
        _CODEX_ACTIVE_SCAN_CACHE[key] = (mono, [dict(item) for item in fresh])
    return fresh


def collect_live_activity(
    state_dir: str | Path,
    gemini_home: str | Path | None = None,
    codex_sessions_dir: str | Path | None = None,
    *,
    codex_scan_cache_ttl: float = 0.0,
) -> dict[str, Any]:
    """采集三池实时活跃忙闲状态、各星球在跑任务点列表及跨池传输状态。"""
    now_ts = time.time()
    if gemini_home is not None:
        g_home = Path(gemini_home).expanduser()
    else:
        env_gemini = os.getenv("ORBIT_GEMINI_ROOT", "").strip() or os.getenv("TRIBODY_GEMINI_ROOT", "").strip()
        g_home = Path(env_gemini).expanduser() if env_gemini else Path.home() / ".gemini"
    c_dir = (
        Path(codex_sessions_dir).expanduser()
        if codex_sessions_dir is not None
        else _default_codex_sessions_dir()
    )
    st_dir = Path(state_dir).expanduser()

    agy_dbs = [
        g_home / "antigravity" / "conversation_summaries.db",
        g_home / "antigravity-cli" / "conversation_summaries.db",
    ]
    agy_tasks_raw: list[dict[str, Any]] = []
    seen_agy_ids: set[str] = set()
    for db in agy_dbs:
        for item in _collect_antigravity_active_tasks_in_db(db, now_ts, gemini_home=g_home):
            if item["id"] in seen_agy_ids:
                continue
            seen_agy_ids.add(item["id"])
            agy_tasks_raw.append(item)
    agy_tasks_raw.sort(key=lambda x: float(x.get("_sort_ts") or 0.0), reverse=True)
    gemini_tasks_raw = [item for item in agy_tasks_raw if item.get("pool") != "claude"]
    claude_tasks_raw = [item for item in agy_tasks_raw if item.get("pool") == "claude"]
    antigravity_active_count = len(agy_tasks_raw)

    recent_codex_files = _collect_recent_codex_session_files_cached(
        c_dir,
        now_ts,
        cache_ttl=codex_scan_cache_ttl,
    )
    codex_sessions_active = len(recent_codex_files)

    tasks = _load_bridge_tasks_safe(st_dir)
    bridge_active_tasks: list[dict[str, Any]] = []
    bridge_session_ids: set[str] = set()
    for tid, task in tasks.items():
        if not isinstance(task, dict) or task.get("status") != "active":
            continue
        task_id = str(task.get("task_id") or tid)
        session_id = str(task.get("session_id") or "").strip()
        if session_id:
            bridge_session_ids.add(session_id)
        usage_total = task.get("usage_total") if isinstance(task.get("usage_total"), dict) else {}
        repo_name = str(task.get("repo_name") or "").strip()
        updated_raw = str(task.get("updated_at") or task.get("created_at") or "")
        updated_dt = _parse_datetime_utc(updated_raw)
        bridge_active_tasks.append(
            {
                "id": f"bridge:{task_id}",
                "task_id": task_id,
                "name": f"{task_id} · {repo_name}" if repo_name else task_id,
                "pool": "codex",
                "source": "codex_bridge",
                "kind": str(task.get("mode") or "code"),
                "mode": str(task.get("mode") or "code"),
                "branch": task.get("branch"),
                "rounds": int(task.get("rounds") or 0),
                "cache_hit_pct": _calc_cache_hit_pct(usage_total),
                "updated_at": updated_raw,
                "_sort_ts": updated_dt.timestamp() if updated_dt is not None else 0.0,
            }
        )
    bridge_active_tasks.sort(key=lambda x: float(x.get("_sort_ts") or 0.0), reverse=True)
    bridge_active = len(bridge_active_tasks)
    codex_active_count = codex_sessions_active + bridge_active

    # 合并 Codex 星球轨道任务点：优先展示 codex-bridge 任务，并对同一 session_id 的本地 jsonl 文件去重
    codex_tasks_combined: list[dict[str, Any]] = list(bridge_active_tasks)
    for item in recent_codex_files:
        stem = str(item.get("stem") or "")
        if any(sid and sid in stem for sid in bridge_session_ids):
            continue
        codex_tasks_combined.append(item)

    def _strip_internal(rows: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        for row in rows[:limit]:
            cleaned.append({k: v for k, v in row.items() if not k.startswith("_") and k != "stem"})
        return cleaned

    gemini_orbit_tasks = _strip_internal(gemini_tasks_raw)
    codex_orbit_tasks = _strip_internal(codex_tasks_combined)
    claude_orbit_tasks = _strip_internal(claude_tasks_raw)

    transfers: list[dict[str, Any]] = []
    if bridge_active > 0:
        transfers.append(
            {
                "from": "gemini",
                "to": "codex",
                "active": True,
                "kind": "dispatch",
                "count": bridge_active,
                "label": f"已派发 {bridge_active} 项隔离任务至 Codex",
                "tasks": [t["name"] for t in bridge_active_tasks[:5]],
            }
        )
    elif antigravity_active_count > 0 and codex_active_count > 0:
        transfers.append(
            {
                "from": "gemini",
                "to": "codex",
                "active": True,
                "kind": "sync",
                "count": codex_active_count,
                "label": "Gemini 与 Codex 双池协同运行中",
                "tasks": [t["name"] for t in codex_orbit_tasks[:5]],
            }
        )

    return {
        "hub_running": len(gemini_orbit_tasks) > 0,
        "executor_running": codex_active_count > 0,
        "advisor_running": len(claude_orbit_tasks) > 0,
        "antigravity_active_count": antigravity_active_count,
        "codex_active_count": codex_active_count,
        "codex_sessions_active_count": codex_sessions_active,
        "bridge_active_count": bridge_active,
        "orbit_tasks": {
            "gemini": gemini_orbit_tasks,
            "codex": codex_orbit_tasks,
            "claude": claude_orbit_tasks,
        },
        "transfers": transfers,
    }


def _pool_health_level(eff_pct: float | None) -> str:
    """根据有效余量百分比判定单池健康等级。"""
    if eff_pct is None:
        return "warn"
    if eff_pct < 15.0:
        return "critical"
    if eff_pct < 30.0:
        return "warn"
    return "ok"


def build_routing_advice(pools: dict[str, Any]) -> dict[str, Any]:
    """基于三池真实有效余量生成健康等级与简明中文路由策略建议。"""
    gemini = pools.get("gemini") or {}
    codex = pools.get("codex") or {}
    claude = pools.get("claude") or {}

    g_eff = gemini.get("effective_remaining_pct")
    x_eff = codex.get("effective_remaining_pct")
    c_eff = claude.get("effective_remaining_pct")

    levels: list[str] = []
    tips: list[str] = []

    # Gemini 检查
    if g_eff is None:
        levels.append("warn")
        tips.append("Gemini 额度暂未获取到，请检查 agy CLI 状态。")
    else:
        g_lvl = _pool_health_level(float(g_eff))
        levels.append(g_lvl)
        g_win = gemini.get("tightest_window") or "5h"
        if g_lvl == "critical":
            tips.append(
                f"Gemini（{g_win}）余量仅 {g_eff:.1f}%，请立即 /compact 压缩主会话，并将编码/审查全面分流给 Codex。"
            )
        elif g_lvl == "warn":
            tips.append(
                f"Gemini（{g_win}）余量偏紧（{g_eff:.1f}%），建议压缩主会话上下文并把多文件执行分流给 Codex。"
            )

    # Codex 检查
    if x_eff is None:
        levels.append("warn")
        tips.append("Codex Plus 额度暂未在本地会话日志中检出。")
    else:
        x_lvl = _pool_health_level(float(x_eff))
        levels.append(x_lvl)
        x_win = codex.get("tightest_window") or "7d"
        if x_lvl == "critical":
            tips.append(
                f"Codex Plus（{x_win}）余量告急（{x_eff:.1f}%），请暂停高消耗 Codex High 多轮调用，仅保留关键修复。"
            )
        elif x_lvl == "warn":
            tips.append(
                f"Codex Plus（{x_win}）余量低于 30%（{x_eff:.1f}%），建议控制 Codex High 推理强度，减少不必要重跑。"
            )

    # Claude 检查
    if c_eff is None:
        levels.append("warn")
        tips.append("Claude 额度暂未获取到。")
    else:
        c_lvl = _pool_health_level(float(c_eff))
        levels.append(c_lvl)
        c_win = claude.get("tightest_window") or "7d"
        if c_lvl == "critical":
            tips.append(
                f"Claude（{c_win}）余量极低（{c_eff:.1f}%），已触发红线保护：暂停一切审美/创意咨询。"
            )
        elif c_lvl == "warn":
            tips.append(
                f"Claude（{c_win}）余量偏紧（{c_eff:.1f}%），请暂停非必要视觉审美咨询，保留给关键设计把关。"
            )

    if "critical" in levels:
        overall = "critical"
    elif "warn" in levels:
        overall = "warn"
    else:
        overall = "ok"

    if not tips:
        summary = "三池余量充沛，可按 L1 主会话直出、L2/L3 Codex 隔离执行正常调度。"
        tips = [summary]
    else:
        summary = " ".join(tips)

    return {
        "level": overall,
        "summary": summary,
        "tips": tips,
    }


def _calc_cache_hit_pct(usage_total: dict[str, Any]) -> float:
    """计算累计 Prompt Cache 命中率百分比。"""
    inp = int(usage_total.get("input_tokens") or 0)
    cached = int(usage_total.get("cached_input_tokens") or 0)
    return round((cached / inp) * 100.0, 2) if inp > 0 else 0.0


def _detect_worktree_last_modified(worktree_path: Path, fallback_iso: str) -> str:
    """快速探测工作树的上次改动时间（对比顶层/浅层文件与 git 索引 mtime，取较新值）。"""
    best_ts: float = 0.0
    fallback_dt = _parse_datetime_utc(fallback_iso)
    if fallback_dt is not None:
        best_ts = fallback_dt.timestamp()

    if not worktree_path.is_dir():
        return fallback_iso

    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next"}
    scanned = 0
    max_scan = 200

    def _scan(directory: Path, depth: int) -> None:
        nonlocal best_ts, scanned
        if depth > 2 or scanned >= max_scan:
            return
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if scanned >= max_scan:
                        break
                    name = entry.name
                    if name in skip_dirs:
                        continue
                    scanned += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime > best_ts:
                            best_ts = st.st_mtime
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False) and depth < 2:
                        _scan(Path(entry.path), depth + 1)
        except OSError:
            return

    _scan(worktree_path, 0)
    if best_ts > 0:
        iso = _to_utc_iso(best_ts)
        if iso:
            return iso
    return fallback_iso


def _summarize_tasks(state_dir: Path) -> list[dict[str, Any]]:
    """汇总按上次改动时间倒序排列的 codex-bridge 任务列表。"""
    tasks = _load_bridge_tasks_safe(state_dir)
    rows: list[dict[str, Any]] = []
    for task_id, task in tasks.items():
        if not isinstance(task, dict):
            continue
        usage_total = task.get("usage_total") or {}
        if not isinstance(usage_total, dict):
            usage_total = {}
        input_tokens = int(usage_total.get("input_tokens") or 0)
        cached_tokens = int(usage_total.get("cached_input_tokens") or 0)
        worktree_raw = task.get("worktree") or task.get("work_dir")
        worktree_exists = False
        worktree_path: Path | None = None
        if isinstance(worktree_raw, str) and worktree_raw.strip():
            try:
                cand = Path(worktree_raw)
                if cand.exists():
                    worktree_exists = True
                    worktree_path = cand
            except OSError:
                worktree_exists = False
        updated_at = str(task.get("updated_at") or task.get("created_at") or "")
        last_modified_at = (
            _detect_worktree_last_modified(worktree_path, updated_at)
            if worktree_path is not None and task.get("status") != "cleaned"
            else updated_at
        )
        rows.append(
            {
                "task_id": task.get("task_id") or task_id,
                "status": task.get("status") or "unknown",
                "mode": task.get("mode") or "code",
                "model": task.get("model") or "",
                "branch": task.get("branch"),
                "rounds": int(task.get("rounds") or 0),
                "cache_hit_pct": _calc_cache_hit_pct(usage_total),
                "has_usage": input_tokens > 0,
                "usage_total": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": cached_tokens,
                    "output_tokens": int(usage_total.get("output_tokens") or 0),
                    "reasoning_output_tokens": int(usage_total.get("reasoning_output_tokens") or 0),
                },
                "updated_at": updated_at,
                "last_modified_at": last_modified_at,
                "worktree_exists": worktree_exists,
                "repo_name": task.get("repo_name") or "",
            }
        )
    rows.sort(key=lambda r: str(r.get("last_modified_at") or r.get("updated_at") or ""), reverse=True)
    return rows


class QuotaMonitorService:
    """线程安全的三池监控快照服务，内置 45 秒 `agy` 与 `codex` 实时额度缓存。"""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        agy_bin: str | Path | None = None,
        codex_bin: str | Path | None = None,
        gemini_home: str | Path | None = None,
        codex_sessions_dir: str | Path | None = None,
        agy_cache_ttl: float = DEFAULT_AGY_CACHE_TTL,
        codex_cache_ttl: float = DEFAULT_CODEX_CACHE_TTL,
    ) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.agy_bin = agy_bin
        self.codex_bin = codex_bin
        self.gemini_home = gemini_home
        self.codex_sessions_dir = codex_sessions_dir
        self.agy_cache_ttl = float(agy_cache_ttl)
        self.codex_cache_ttl = float(codex_cache_ttl)
        self._lock = threading.RLock()
        self._agy_cache: dict[str, Any] | None = None
        self._agy_cache_monotonic: float = 0.0
        self._agy_refreshing: bool = False
        self._codex_cache: dict[str, Any] | None = None
        self._codex_cache_monotonic: float = 0.0
        self._codex_refreshing: bool = False

    def _refresh_agy_async(self) -> None:
        """后台异步刷新 agy 额度缓存（Stale-While-Revalidate，永不阻塞前台）。"""
        with self._lock:
            if self._agy_refreshing:
                return
            self._agy_refreshing = True

        def _worker() -> None:
            try:
                fresh = collect_agy_quotas(agy_bin=self.agy_bin)
                with self._lock:
                    self._agy_cache = fresh
                    self._agy_cache_monotonic = time.monotonic()
            finally:
                with self._lock:
                    self._agy_refreshing = False

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_codex_async(self) -> None:
        """后台异步刷新 Codex 实时额度缓存（Stale-While-Revalidate，永不阻塞前台）。"""
        with self._lock:
            if self._codex_refreshing:
                return
            self._codex_refreshing = True

        def _worker() -> None:
            try:
                fresh = collect_codex_quota(
                    sessions_dir=self.codex_sessions_dir,
                    codex_bin=self.codex_bin,
                    prefer_live=True,
                )
                with self._lock:
                    self._codex_cache = fresh
                    self._codex_cache_monotonic = time.monotonic()
            finally:
                with self._lock:
                    self._codex_refreshing = False

        threading.Thread(target=_worker, daemon=True).start()

    def warm_quotas_async(self) -> None:
        """服务启动时后台预热双池额度缓存，避免首次打开面板同步等待。"""
        self._refresh_agy_async()
        if not (self.codex_sessions_dir is not None and self.codex_bin is None):
            self._refresh_codex_async()

    def _get_agy_quotas(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """读取或刷新带 45s 缓存的 agy 额度数据；过期且非强刷时立即返回旧缓存并后台异步刷新。"""
        cached: dict[str, Any] | None = None
        need_bg_refresh = False
        with self._lock:
            now = time.monotonic()
            if not force_refresh and self._agy_cache is not None:
                cached = self._agy_cache
                need_bg_refresh = (now - self._agy_cache_monotonic) >= self.agy_cache_ttl
        if cached is not None:
            if need_bg_refresh:
                self._refresh_agy_async()
            return cached
        fresh = collect_agy_quotas(agy_bin=self.agy_bin)
        with self._lock:
            self._agy_cache = fresh
            self._agy_cache_monotonic = time.monotonic()
        return fresh

    def _get_codex_quota(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """读取或刷新带 45s 缓存的 Codex 实时额度；过期且非强刷时立即返回旧缓存并后台异步刷新。"""
        if self.codex_sessions_dir is not None and self.codex_bin is None:
            return collect_codex_quota(sessions_dir=self.codex_sessions_dir)
        cached: dict[str, Any] | None = None
        need_bg_refresh = False
        with self._lock:
            now = time.monotonic()
            if not force_refresh and self._codex_cache is not None:
                cached = self._codex_cache
                need_bg_refresh = (now - self._codex_cache_monotonic) >= self.codex_cache_ttl
        if cached is not None:
            if need_bg_refresh:
                self._refresh_codex_async()
            return cached
        fresh = collect_codex_quota(
            sessions_dir=self.codex_sessions_dir,
            codex_bin=self.codex_bin,
            prefer_live=True,
        )
        with self._lock:
            self._codex_cache = fresh
            self._codex_cache_monotonic = time.monotonic()
        return fresh

    def get_context_health(self) -> dict[str, Any]:
        """获取超轻量实时上下文体检与活跃星轨任务快照（毫秒级，用于前端 0.5s 自动跟随与星轨同步）。"""
        return {
            "ok": True,
            "collected_at": _utc_now_iso(),
            "context_health": collect_context_health(gemini_root=self.gemini_home),
            "activity": collect_live_activity(
                self.state_dir,
                gemini_home=self.gemini_home,
                codex_sessions_dir=self.codex_sessions_dir,
                codex_scan_cache_ttl=2.0,
            ),
        }

    def get_snapshot(self, *, force_quota_refresh: bool = False) -> dict[str, Any]:
        """获取包含三池额度、实时忙闲、路由建议与隔离任务列表的完整快照（agy 与 codex 并行采集）。"""
        with ThreadPoolExecutor(max_workers=2) as pool:
            agy_fut = pool.submit(self._get_agy_quotas, force_refresh=force_quota_refresh)
            codex_fut = pool.submit(self._get_codex_quota, force_refresh=force_quota_refresh)
            agy_data = agy_fut.result()
            codex_pool = codex_fut.result()
        pools = {
            "gemini": agy_data["gemini"],
            "codex": codex_pool,
            "claude": agy_data["claude"],
        }
        activity = collect_live_activity(
            self.state_dir,
            gemini_home=self.gemini_home,
            codex_sessions_dir=self.codex_sessions_dir,
        )
        routing_advice = build_routing_advice(pools)
        tasks = _summarize_tasks(self.state_dir)

        return {
            "ok": True,
            "collected_at": _utc_now_iso(),
            "pools": pools,
            "activity": activity,
            "routing_advice": routing_advice,
            "tasks": tasks,
            "workspace_context": collect_workspace_context(gemini_root=self.gemini_home),
        }
