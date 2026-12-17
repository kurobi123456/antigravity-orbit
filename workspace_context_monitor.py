"""原生监工台的只读工作区采集。仅返回元数据和计数。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote


def _iso(stamp):
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _children(root):
    try:
        return list(root.iterdir())
    except (OSError, ValueError):
        return []


def _local(path):
    try:
        info = path.lstat()
        return not (stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (OSError, ValueError):
        return False


def _directories(root):
    return [p for p in _children(root) if _local(p) and p.is_dir()]


def _mtime(path):
    try:
        return path.stat().st_mtime_ns
    except (OSError, ValueError):
        return 0


def _read(path, limit=1024 * 1024):
    try:
        if _local(path) and path.is_file():
            with path.open("rb") as stream:
                data = stream.read(limit + 1)
            if len(data) <= limit:
                return data.decode("utf-8-sig")
    except (OSError, ValueError):
        pass
    return ""


def _git_dir(project):
    git = project / ".git"
    if git.is_file():
        pointer = _read(git, 4096).strip()
        if pointer.startswith("gitdir: "):
            target = pointer[8:]
            if not target.replace("\\", "/").startswith("//") and "\0" not in target:
                return project / target
        return None
    return git


def _dirty(project):
    # 禁止可选索引写入、远程补取、文件监视钩子及子模块递归。
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "HOME", "USERPROFILE") if k in os.environ}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "status", "--porcelain",
             "--ignore-submodules=all", "--", ".", ":(exclude).env", ":(exclude).env.*",
             ":(exclude)secrets", ":(exclude)secrets.*"],
            cwd=project, env=env, timeout=1.5, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode == 0:
            return len(result.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _project(pair):
    project, git = pair
    head = _read(git / "HEAD", 4096).strip()
    branch = None
    if re.fullmatch(r"ref: refs/heads/[^\s]+", head):
        branch = head[16:]
    elif re.fullmatch("[a-fA-F0-9]{40,64}", head):
        branch = head[:10]
    return {
        "name": project.name, "path": str(project), "branch": branch,
        "dirty_count": _dirty(project) if branch else None,
        "has_auto_rules": any((project / f).exists() for f in ("AGENTS.md", "GEMINI.md", ".agents/rules")),
        "has_status_memory": any((project / f).is_file() for f in ("STATUS.md", "docs/STATUS.md", "PLAN.md")),
    }


def _environment(root):
    repos = [(p, git) for p in _directories(root) if _local(p / ".git") and (git := _git_dir(p))]
    repos.sort(key=lambda pair: max(_mtime(pair[0]), _mtime(pair[1] / "index")), reverse=True)
    projects = []
    if repos:
        with ThreadPoolExecutor(max_workers=6) as pool:
            projects = list(pool.map(_project, repos[:6]))
    remote_dir_raw = os.getenv("ORBIT_REMOTE_DIR", "").strip() or os.getenv("TRIBODY_REMOTE_DIR", "").strip()
    if not remote_dir_raw:
        remote_control = {
            "enabled": False,
            "name": None,
            "has_plan": False,
            "latest_log_at": None,
        }
    else:
        candidate = Path(remote_dir_raw).expanduser()
        robot = candidate if candidate.is_absolute() else (root / candidate)
        latest = max((_mtime(p) for p in _children(robot / "logs") if p.is_file()
                      and not p.name.startswith(".")), default=0)
        remote_control = {
            "enabled": True,
            "name": robot.name,
            "has_plan": (robot / "PLAN.md").is_file(),
            "latest_log_at": _iso(latest / 1e9) if latest else None,
        }
    return {"projects": projects, "remote_control": remote_control}


WARN_THRESHOLD_TOKENS = 140000
COMPACT_THRESHOLD_TOKENS = 180000

_TOOL = re.compile(rb'"(?:tool_?calls?|tool_?use|function_?call|tool_?name|tool_?invocations?)"\s*:|'
                   rb'"(?:type|kind|role)"\s*:\s*"(?:tool_?calls?|tool_?use|function_?call|tool_?invocation)"', re.I)
_TEXT = re.compile(rb'"(?:text|content|message|output|result|arguments|code|thought|response|input|summary)"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', re.I)
_USAGE_HINT = re.compile(rb'"(?:PLANNER_RESPONSE|CHECKPOINT|input_tokens|cache_read_tokens)"')
_VIEW_TIME_RE = re.compile(r'last_user_view_time\s*:\s*\{\s*seconds\s*:\s*(\d+)(?:\s+nanos\s*:\s*(\d+))?\s*\}')
_ISO_FRAC_RE = re.compile(r'(\.\d{6})\d+')


def _parse_iso_ns(value):
    if not isinstance(value, str):
        return 0
    raw = value.strip()
    if not raw or raw.startswith("0001-01-01"):
        return 0
    normalized = raw.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    normalized = _ISO_FRAC_RE.sub(r"\1", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    return int(ts * 1_000_000_000) if ts > 0 else 0


@lru_cache(maxsize=256)
def _parse_annotation_view_ns(path, modified_ns, size):
    # 只提取 last_user_view_time 时间戳，绝不缓存标题或正文。
    if size <= 0 or size > 65536:
        return 0
    text = _read(path, 65536)
    if not text:
        return 0
    match = _VIEW_TIME_RE.search(text)
    if not match:
        return 0
    try:
        sec = int(match.group(1))
        nanos = int(match.group(2) or 0)
        return sec * 1_000_000_000 + nanos if sec > 0 else 0
    except ValueError:
        return 0


def _load_annotation_views(gemini):
    if not gemini:
        return {}
    ann_dir = Path(gemini) / "antigravity" / "annotations"
    if not (_local(ann_dir) and ann_dir.is_dir()):
        return {}
    views = {}
    for path in _children(ann_dir):
        if path.suffix != ".pbtxt" or not _local(path):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        view_ns = _parse_annotation_view_ns(path, st.st_mtime_ns, st.st_size)
        if view_ns > 0:
            views[path.stem] = (view_ns, st.st_mtime_ns)
    return views


_FOCUS_LOCK = threading.Lock()
_LAST_FOCUSED_BY_BRAIN: dict[str, tuple[str, int]] = {}
_CUSTOM_CACHE_LOCK = threading.Lock()
_CUSTOM_CACHE: dict[str, tuple[float, dict[str, int]]] = {}
_CUSTOM_CACHE_TTL = 30.0


def _get_customizations(config, plugins):
    key = str(config)
    now = time.monotonic()
    with _CUSTOM_CACHE_LOCK:
        cached = _CUSTOM_CACHE.get(key)
        if cached and (now - cached[0]) < _CUSTOM_CACHE_TTL:
            return dict(cached[1])
    result = {
        "skills_count": sum(_count_files(p / "skills", "SKILL.md") for p in [config, *plugins]),
        "rules_count": int((config / "GEMINI.md").is_file()) + _count_files(config / "rules"),
        "plugins_count": len(plugins),
    }
    with _CUSTOM_CACHE_LOCK:
        _CUSTOM_CACHE[key] = (now, result)
    return dict(result)


def _nonneg_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return int(value)
    return None


def _line_text_units(line):
    units = 0
    for match in _TEXT.finditer(line):
        raw = match[1]
        if raw.isascii() and b"\\u" not in raw:
            units += len(raw)
        else:
            try:
                value = json.loads(b'"' + raw + b'"')
                units += len(value) + 3 * (len(value) - len(value.encode("ascii", "ignore")))
            except ValueError:
                units += len(raw)
    return units


@lru_cache(maxsize=32)
def _counts(path, modified_ns, size):
    # 缓存键含文件版本，缓存中不保留会话文本。
    # 优先读取 transcript.jsonl 中最新一条 PLANNER_RESPONSE 的官方真实 token 统计；
    # 遇到 CHECKPOINT（/compact 压缩点）则累加压缩次数并重置此前累计，仅在无官方字段时回退到字符估算。
    lines = calls = units = compacts = 0
    actual_tokens = None
    with path.open("rb") as stream:
        for line in stream:
            lines += 1
            calls += bool(_TOOL.search(line))
            if _USAGE_HINT.search(line):
                try:
                    obj = json.loads(line)
                except ValueError:
                    obj = None
                if isinstance(obj, dict):
                    step_type = str(obj.get("type") or "").upper()
                    if step_type == "CHECKPOINT":
                        compacts += 1
                        actual_tokens = None
                        units = 0
                        continue
                    if step_type == "PLANNER_RESPONSE":
                        inp = _nonneg_int(obj.get("input_tokens"))
                        cache = _nonneg_int(obj.get("cache_read_tokens"))
                        out = _nonneg_int(obj.get("output_tokens"))
                        if inp is not None or cache is not None:
                            actual_tokens = (inp or 0) + (cache or 0) + (out or 0)
                            continue
            if actual_tokens is None:
                units += _line_text_units(line)
    if actual_tokens is not None:
        return lines, calls, actual_tokens, False, compacts
    return lines, calls, 18000 + (units + 3) // 4, True, compacts


def _workspace_name(workspace_uris, project_id):
    raw = (workspace_uris or "").strip() if isinstance(workspace_uris, str) else ""
    first = ""
    if raw.startswith("["):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                first = next((x.strip() for x in items if isinstance(x, str) and x.strip()), "")
        except ValueError:
            first = ""
    elif raw:
        first = raw.split(",")[0].strip()
    if first:
        cleaned = unquote(first)
        if cleaned.startswith("file:///"):
            cleaned = cleaned[8:]
        elif cleaned.startswith("file://"):
            cleaned = cleaned[7:]
        cleaned = cleaned.replace("\\", "/").rstrip("/")
        name = Path(cleaned).name or cleaned.rsplit("/", 1)[-1]
        if name:
            return name
    pid = project_id.strip() if isinstance(project_id, str) else ""
    if not pid or pid == "outside-of-project":
        return "日常会话"
    return pid


def _load_session_meta(gemini):
    if not gemini:
        return {}
    db = Path(gemini) / "antigravity" / "conversation_summaries.db"
    try:
        if not (_local(db) and db.is_file()):
            return {}
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=0.2)
    except (sqlite3.Error, OSError, ValueError):
        return {}
    try:
        # 只读取非敏感元数据列，严禁读取 raw_summary、preview 或对话正文。
        cols = {
            str(r[1]).lower()
            for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            if len(r) > 1
        }
        has_input_time = "last_user_input_time" in cols
        input_col = "last_user_input_time" if has_input_time else "'' AS last_user_input_time"
        rows = conn.execute(
            f"SELECT conversation_id, title, workspace_uris, project_id, parent_conversation_id, status, {input_col} "
            "FROM conversation_summaries"
        ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return {}
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    meta = {}
    for cid, title, workspace_uris, project_id, parent_id, status, last_input in rows:
        if not isinstance(cid, str) or not cid.strip():
            continue
        meta[cid.strip()] = {
            "title": title.strip() if isinstance(title, str) else "",
            "project_id": project_id.strip() if isinstance(project_id, str) else "",
            "workspace": _workspace_name(workspace_uris, project_id),
            "is_subagent": bool(parent_id.strip()) if isinstance(parent_id, str) else bool(parent_id),
            "is_running": status == "CASCADE_RUN_STATUS_RUNNING",
            "last_user_input_ns": _parse_iso_ns(last_input),
        }
    return meta


def _session_record(ns, size, path, info):
    record = {
        "conversation_id": path.parents[2].name,
        "title": info.get("title", ""),
        "workspace": info.get("workspace", "日常会话"),
        "updated_at": _iso(ns / 1e9),
        "line_count": 0,
        "tool_calls": 0,
        "compact_count": 0,
        "transcript_bytes": size,
        "estimated_tokens": None,
        "is_estimate": True,
        "usage_pct": None,
        "level": "unknown",
        "advice": "暂无可读取的活跃会话。",
        "is_running": bool(info.get("is_running", False)),
    }
    try:
        lines, calls, tokens, is_estimate, compacts = _counts(path, ns, size)
    except OSError:
        return record
    if tokens >= COMPACT_THRESHOLD_TOKENS:
        if compacts >= 1:
            level = "compact_now"
            advice = f"水位已过 180K 且已压缩 {compacts} 次，请勿再压缩以防失真；当前代码落盘后请直接新开会话接力。"
        else:
            level = "compact_now"
            advice = "水位已过 180K 参考线，切勿半途按字数硬压；待里程碑落盘后，跨大阶段请直接新开会话（不压缩）。"
    elif tokens >= WARN_THRESHOLD_TOKENS:
        level = "warn"
        advice = "水位偏高（140K+），不建议按字数半途压缩；待当前代码落盘收口后，跨大阶段请直接新开会话。"
    else:
        level = "healthy"
        advice = "水位健康，按里程碑推进即可（跨大阶段直接新开会话，不按字数压）。"
    record.update(
        line_count=lines,
        tool_calls=calls,
        compact_count=compacts,
        estimated_tokens=tokens,
        is_estimate=is_estimate,
        usage_pct=round(tokens / (COMPACT_THRESHOLD_TOKENS / 100), 2),
        level=level,
        advice=advice,
    )
    return record


def _health(brain, gemini=None):
    meta = _load_session_meta(gemini)
    views = _load_annotation_views(gemini)
    files = [p / ".system_generated/logs/transcript.jsonl" for p in _directories(brain)]
    brain_key = str(brain)
    with _FOCUS_LOCK:
        prev_cid, prev_view_ns = _LAST_FOCUSED_BY_BRAIN.get(brain_key, ("", 0))

    sessions = []
    for path in files:
        try:
            if _local(path) and path.is_file():
                info = path.stat()
                cid = path.parents[2].name
                view_ns, ann_mtime_ns = views.get(cid, (0, 0))
                input_ns = int(meta.get(cid, {}).get("last_user_input_ns") or 0)
                # 自动跟随排序：
                # 1. 主键 focus_ns = max(last_user_view_time, last_user_input_time)（均无时退回 transcript mtime）
                # 2. 次键 ann_mtime_ns（离开旧会话先写、进入新会话后写，后落盘者优先）
                # 3. 末键 transcript_mtime_ns
                focus_ns = max(view_ns, input_ns)
                primary_ns = focus_ns if focus_ns > 0 else info.st_mtime_ns
                sort_key = (primary_ns, ann_mtime_ns, info.st_mtime_ns)
                sessions.append((sort_key, primary_ns, view_ns, ann_mtime_ns, info.st_mtime_ns, info.st_size, path))
        except OSError:
            continue
    sessions.sort(key=lambda item: item[0], reverse=True)
    top_sessions = [item for item in sessions if not meta.get(item[6].parents[2].name, {}).get("is_subagent")]
    selected = top_sessions if top_sessions else sessions

    # 状态差分防“慢一拍”与防乒乓：
    # Antigravity 切会话时常给离开的旧会话与进入的新会话写入同一毫秒 last_user_view_time。
    # - 若检测到新一轮切换（top_view != prev_view_ns）且榜首同批次并列包含 prev_cid，则排除离开的 prev_cid 选中新会话；
    # - 若仍处于同一批次（top_view == prev_view_ns），则稳稳保持已选中的 prev_cid，避免下次心跳跳回旧会话。
    chosen_view_ns = 0
    if selected:
        chosen_view_ns = selected[0][2]
    if len(selected) >= 2 and prev_cid:
        top_view = selected[0][2]
        if top_view > 0:
            tied_indices = [
                idx for idx, item in enumerate(selected[:6])
                if item[2] > 0 and abs(top_view - item[2]) <= 50_000_000 and item[1] == item[2]
            ]
            if len(tied_indices) >= 2:
                if prev_view_ns > 0 and abs(top_view - prev_view_ns) <= 50_000_000:
                    for idx in tied_indices:
                        if selected[idx][6].parents[2].name == prev_cid:
                            if idx != 0:
                                chosen = selected.pop(idx)
                                selected.insert(0, chosen)
                            break
                elif selected[tied_indices[0]][6].parents[2].name == prev_cid:
                    for idx in tied_indices[1:]:
                        if selected[idx][6].parents[2].name != prev_cid:
                            chosen = selected.pop(idx)
                            selected.insert(0, chosen)
                            break
            chosen_view_ns = selected[0][2]

    recent = [_session_record(ns, size, path, meta.get(path.parents[2].name, {})) for _, _, _, _, ns, size, path in selected[:15]]
    health = dict(recent_sessions=recent, conversation_id=None, updated_at=None,
                  line_count=0, tool_calls=0, compact_count=0, transcript_bytes=0, estimated_tokens=None,
                  is_estimate=True, compact_threshold_tokens=COMPACT_THRESHOLD_TOKENS, usage_pct=None,
                  level="unknown", advice="暂无可读取的活跃会话。")
    if recent:
        health.update(recent[0])
        if recent[0].get("conversation_id"):
            with _FOCUS_LOCK:
                _LAST_FOCUSED_BY_BRAIN[brain_key] = (recent[0]["conversation_id"], chosen_view_ns)
    return health


def _count_files(root, filename=None):
    if not _local(root):
        return 0
    count = 0
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if _local(Path(base) / d)]
        count += files.count(filename) if filename else len(files)
    return count


def _config(path):
    try:
        data = json.loads(_read(path))
        return data if isinstance(data, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _label(value):
    # 只允许短标识符，拒绝地址、参数、凭据样式的长串。
    if (isinstance(value, str) and re.fullmatch(r"[\w .@/-]{1,64}", value)
            and not re.search(r"(?i)sk-|gh[pousr]_|AIza|[a-z0-9]{28}", value)):
        return value
    return "未命名连接器"


def _servers(path, source):
    config = _config(path)
    servers = config.get("mcpServers", config.get("servers"))
    if not isinstance(servers, dict):
        return
    for name, spec in servers.items():
        spec = spec if isinstance(spec, dict) else {}
        http = any(isinstance(spec.get(k), str) and spec[k].startswith(("https://", "http://"))
                   for k in ("url", "serverUrl", "httpUrl"))
        command = spec.get("command")
        status, detail = "missing_entry", "缺少启动入口"
        if http:
            status, detail = "configured", "已配置地址，未探测网络"
        elif isinstance(command, str) and command.strip():
            status, detail = "configured", "已配置启动命令"
            if Path(command).is_absolute() and not command.replace("\\", "/").startswith("//"):
                if _local(Path(command)) and Path(command).is_file():
                    status, detail = "ready", "本地启动文件存在"
                else:
                    status, detail = "missing_entry", "找不到本地启动文件"
        if spec.get("disabled") or spec.get("enabled") is False:
            status, detail = "configured", "已停用"
        yield dict(name=_label(name), source=source, transport="http" if http else "stdio",
                   status=status, detail=detail)


def collect_context_health(brain_root=None, gemini_root=None):
    """超轻量实时上下文体检（不扫描 git 仓库与 MCP 连接器，自定义项计数带 30s 缓存，耗时 <10ms）。"""
    gemini = Path(
        gemini_root
        or os.getenv("ORBIT_GEMINI_ROOT")
        or os.getenv("TRIBODY_GEMINI_ROOT")
        or Path.home() / ".gemini"
    )
    brain = Path(
        brain_root
        or os.getenv("ORBIT_BRAIN_ROOT")
        or os.getenv("TRIBODY_BRAIN_ROOT")
        or gemini / "antigravity/brain"
    )
    config = gemini / "config"
    plugins = _directories(config / "plugins")
    health = _health(brain, gemini)
    health["customizations"] = _get_customizations(config, plugins)
    return health


def collect_workspace_context(projects_root=None, brain_root=None, gemini_root=None):
    """参数优先于 ORBIT_*（兼容 TRIBODY_*）环境变量。"""
    projects = Path(
        projects_root
        or os.getenv("ORBIT_PROJECTS_ROOT")
        or os.getenv("TRIBODY_PROJECTS_ROOT")
        or Path(__file__).resolve().parent.parent
    )
    gemini = Path(
        gemini_root
        or os.getenv("ORBIT_GEMINI_ROOT")
        or os.getenv("TRIBODY_GEMINI_ROOT")
        or Path.home() / ".gemini"
    )
    brain = Path(
        brain_root
        or os.getenv("ORBIT_BRAIN_ROOT")
        or os.getenv("TRIBODY_BRAIN_ROOT")
        or gemini / "antigravity/brain"
    )
    config = gemini / "config"
    plugins = _directories(config / "plugins")
    health = _health(brain, gemini)
    health["customizations"] = {
        "skills_count": sum(_count_files(p / "skills", "SKILL.md") for p in [config, *plugins]),
        "rules_count": int((config / "GEMINI.md").is_file()) + _count_files(config / "rules"),
        "plugins_count": len(plugins),
    }
    items = list(_servers(gemini / "antigravity/mcp_config.json", "mcp_config"))
    for plugin in plugins:
        manifest = _config(plugin / "plugin.json")
        items.append(dict(name=_label(manifest.get("name", plugin.name)), source="plugin",
                          transport="plugin", status="ready" if manifest else "missing_entry",
                          detail="插件清单可用" if manifest else "插件清单缺失或无效"))
        items.extend(_servers(plugin / "mcp_config.json", "plugin"))
    return {"environment": _environment(projects), "context_health": health, "connectors": {"items": items}}
