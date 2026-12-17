#!/usr/bin/env python3
"""轻量跨 Agent 桥接器（Antigravity <-> Codex CLI）。

纯 Python 3.10+ 标准库实现，零第三方依赖。
解决四大工程痛点：
1. Prompt Cache 续命：锁定同一 model 与 --ignore-user-config，通过 session_id 复用会话并统计缓存命中率；
2. Git Worktree 物理隔离：统一在 _worktrees/<repo>-<task_id> 下开辟独立分支与工作树；
3. 清晰协作交接：结构化 JSON 输出 + 输出留痕 + 轮次熔断护栏；
4. 绝对不冲突：合并前校验主仓干净、执行验证命令、冲突自动中止回滚，并零侵入投递 TriBody 遥测箱。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 默认路径与常量配置（支持通过环境变量覆盖）
APP_VERSION = "0.2.0"
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_STATE_DIR = BASE_DIR / "state"
DEFAULT_WORKTREE_ROOT = BASE_DIR.parent / "_worktrees"
DEFAULT_TRIBODY_DIR = BASE_DIR.parent / "TriBody-Agents"

DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_TIMEOUT = 600
DEFAULT_MAX_ROUNDS = 6


def resolve_default_state_dir() -> Path:
    """解析默认状态目录（优先 CODEX_BRIDGE_STATE_DIR）。"""
    env_val = os.getenv("CODEX_BRIDGE_STATE_DIR", "").strip()
    return Path(env_val).expanduser() if env_val else DEFAULT_STATE_DIR


def resolve_default_worktree_root() -> Path:
    """解析默认 worktree 根目录（优先 CODEX_BRIDGE_WORKTREE_ROOT）。"""
    env_val = os.getenv("CODEX_BRIDGE_WORKTREE_ROOT", "").strip()
    return Path(env_val).expanduser() if env_val else DEFAULT_WORKTREE_ROOT


def resolve_default_tribody_dir() -> Path:
    """解析可选 TriBody 遥测目录（优先 CODEX_BRIDGE_TRIBODY_DIR）。"""
    env_val = os.getenv("CODEX_BRIDGE_TRIBODY_DIR", "").strip()
    return Path(env_val).expanduser() if env_val else DEFAULT_TRIBODY_DIR


def resolve_default_model() -> str:
    """解析默认 Codex 模型名（优先 CODEX_BRIDGE_MODEL）。"""
    return os.getenv("CODEX_BRIDGE_MODEL", "").strip() or DEFAULT_MODEL


def resolve_codex_bin() -> str:
    """解析 codex 可执行文件（优先 CODEX_BRIDGE_CODEX_BIN / ORBIT_CODEX_BIN / TRIBODY_CODEX_BIN，默认 'codex'）。"""
    return (
        os.getenv("CODEX_BRIDGE_CODEX_BIN", "").strip()
        or os.getenv("ORBIT_CODEX_BIN", "").strip()
        or os.getenv("TRIBODY_CODEX_BIN", "").strip()
        or "codex"
    )

TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def configure_console_utf8() -> None:
    """强制将标准输出与标准错误流设为 UTF-8，避免 Windows 中文乱码。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def utc_now_iso() -> str:
    """返回 UTC ISO-8601 时间戳（精确到秒）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_str() -> str:
    """返回 UTC 当日日期 YYYY-MM-DD。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _subprocess_env() -> dict[str, str]:
    """构造带 UTF-8 环境变量的子进程环境。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | str | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """统一子进程调用：禁止 shell=True，强制 stdin=DEVNULL 与 UTF-8 编码。"""
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=timeout,
        env=_subprocess_env(),
    )


def _replace_with_retry(src: Path, dst: Path) -> None:
    """原子替换目标文件，针对 Windows 文件占用做指数退避重试。"""
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.015 * (1.5**attempt) + random.uniform(0, 0.01))


def atomic_write_json(path: Path, payload: Any) -> None:
    """以临时文件 + os.replace 方式原子写入 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        _replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    """原子写入纯文本文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        _replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def sanitize_task_id(task_id: str | None) -> str:
    """校验或自动生成安全的 task_id，防止路径穿越。"""
    if task_id is None or not task_id.strip():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        return f"cb-{stamp}-{uuid.uuid4().hex[:4]}"
    cleaned = task_id.strip()
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned or not TASK_ID_RE.match(cleaned):
        raise ValueError(
            f"非法的 task_id: {task_id!r}（仅允许字母、数字、点、下划线与连字符，长度 1~64）"
        )
    return cleaned


def sanitize_repo_name(name: str) -> str:
    """清理仓库目录名，使其适合作为 worktree 目录前缀。"""
    cleaned = SAFE_NAME_RE.sub("-", name.strip()).strip("-.")
    return cleaned or "repo"


def ensure_within_root(target: Path, root: Path) -> Path:
    """校验目标路径严格位于指定根目录之下，防止路径越界。"""
    resolved_target = target.resolve()
    resolved_root = root.resolve()
    if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
        raise ValueError(f"路径越界被拒绝: {resolved_target} 必须位于 {resolved_root} 之下")
    return resolved_target


def load_state(state_dir: Path) -> dict[str, Any]:
    """读取 tasks.json 状态文件，不存在时返回空结构。"""
    tasks_file = state_dir / "tasks.json"
    if not tasks_file.exists():
        return {"schema_version": 1, "tasks": {}}
    raw = json.loads(tasks_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), dict):
        return {"schema_version": 1, "tasks": {}}
    return raw


def save_state(state_dir: Path, state: dict[str, Any]) -> Path:
    """原子保存 tasks.json 状态文件。"""
    tasks_file = state_dir / "tasks.json"
    atomic_write_json(tasks_file, state)
    return tasks_file


def read_prompt(prompt: str | None, prompt_file: str | None, *, required: bool = True) -> str:
    """从参数或文件读取提示词，统一校验非空。"""
    if prompt is not None and prompt_file is not None:
        raise ValueError("--prompt 与 --prompt-file 不能同时指定")
    if prompt_file is not None:
        p = Path(prompt_file).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"提示词文件不存在: {p}")
        text = p.read_text(encoding="utf-8").strip()
    elif prompt is not None:
        text = prompt.strip()
    else:
        text = ""
    if required and not text:
        raise ValueError("必须提供非空的 --prompt 或 --prompt-file")
    return text


def default_effort_for_mode(mode: str, explicit_effort: str | None) -> str:
    """根据模式决定默认推理强度：code 默认 medium，plan 默认 high。"""
    if explicit_effort:
        return explicit_effort
    return "high" if mode == "plan" else "medium"


def sandbox_for_mode(mode: str) -> str:
    """根据模式映射 Codex CLI 沙箱策略。"""
    return "workspace-write" if mode == "code" else "read-only"


def build_start_cmd(
    *,
    prompt: str,
    work_dir: Path,
    out_file: Path,
    mode: str,
    model: str,
    effort: str,
    slim: bool,
) -> list[str]:
    """构造 `codex exec` 命令参数列表。"""
    cmd = [
        resolve_codex_bin(),
        "exec",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{effort}"',
        "-c",
        'approval_policy="never"',
        "-s",
        sandbox_for_mode(mode),
    ]
    if slim:
        cmd.append("--ignore-user-config")
        if os.name == "nt":
            cmd.extend(["-c", 'windows.sandbox="unelevated"'])
    cmd.extend(
        [
            "--skip-git-repo-check",
            "--json",
            "-o",
            str(out_file),
            "-C",
            str(work_dir),
            prompt,
        ]
    )
    return cmd


def build_resume_cmd(
    *,
    session_id: str,
    prompt: str,
    out_file: Path,
    mode: str,
    model: str,
    effort: str,
    slim: bool,
) -> list[str]:
    """构造 `codex exec resume` 命令参数列表（工作目录必须由 cwd 传入）。"""
    sandbox = sandbox_for_mode(mode)
    cmd = [
        resolve_codex_bin(),
        "exec",
        "resume",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{effort}"',
        "-c",
        f'sandbox_mode="{sandbox}"',
        "-c",
        'approval_policy="never"',
    ]
    if slim:
        cmd.append("--ignore-user-config")
        if os.name == "nt":
            cmd.extend(["-c", 'windows.sandbox="unelevated"'])
    cmd.extend(
        [
            "--skip-git-repo-check",
            "--json",
            "-o",
            str(out_file),
            session_id,
            prompt,
        ]
    )
    return cmd


def build_review_cmd(
    *,
    out_file: Path,
    model: str,
    effort: str,
    slim: bool,
    base: str | None = None,
    uncommitted: bool = False,
    commit: str | None = None,
    prompt: str | None = None,
) -> list[str]:
    """构造 `codex exec review` 命令参数列表（工作目录必须由 cwd 传入）。"""
    cmd = [
        resolve_codex_bin(),
        "exec",
        "review",
    ]
    if base:
        cmd.extend(["--base", base])
    elif uncommitted:
        cmd.append("--uncommitted")
    elif commit:
        cmd.extend(["--commit", commit])

    cmd.extend(
        [
            "-m",
            model,
            "-c",
            f'model_reasoning_effort="{effort}"',
        ]
    )
    if slim:
        cmd.append("--ignore-user-config")
        if os.name == "nt":
            cmd.extend(["-c", 'windows.sandbox="unelevated"'])
    cmd.extend(
        [
            "--skip-git-repo-check",
            "--json",
            "-o",
            str(out_file),
        ]
    )
    if prompt:
        cmd.append(prompt)
    return cmd


def parse_codex_jsonl(stdout: str) -> dict[str, Any]:
    """解析 `codex exec --json` 的 JSONL 输出，提取 session_id、最后回复与 token 统计。

    兼容 codex-cli 0.177.4 真实事件格式：
    - {"type":"thread.started","thread_id":"..."}
    - {"type":"item.completed","item":{"type":"agent_message","text":"..."}}
    - {"type":"turn.completed","usage":{"input_tokens":...,"cached_input_tokens":...,"output_tokens":...}}
    """
    session_id: str | None = None
    last_message: str = ""
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    reasoning_output_tokens = 0
    turns = 0
    errors: list[str] = []
    event_count = 0

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        event_count += 1

        # 提取 thread_id / session_id
        for key in ("thread_id", "session_id"):
            val = ev.get(key)
            if isinstance(val, str) and val.strip():
                session_id = val.strip()
                break

        ev_type = str(ev.get("type", ""))
        if ev_type == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict):
                item_type = str(item.get("type", ""))
                if item_type in ("agent_message", "message") and isinstance(item.get("text"), str):
                    last_message = item["text"]
        elif ev_type in ("message", "agent_message") and isinstance(ev.get("text"), str):
            last_message = ev["text"]
        elif ev_type == "turn.completed":
            turns += 1
            usage = ev.get("usage")
            if isinstance(usage, dict):
                input_tokens += int(usage.get("input_tokens") or 0)
                cached_val = usage.get("cached_input_tokens")
                if cached_val is None:
                    cached_val = usage.get("cache_read_input_tokens")
                cached_input_tokens += int(cached_val or 0)
                output_tokens += int(usage.get("output_tokens") or 0)
                reasoning_output_tokens += int(usage.get("reasoning_output_tokens") or 0)
        elif ev_type in ("error", "turn.failed"):
            msg = ev.get("message") or ev.get("error") or ev
            errors.append(str(msg))

    cache_hit_pct = round((cached_input_tokens / input_tokens) * 100.0, 2) if input_tokens > 0 else 0.0
    return {
        "session_id": session_id,
        "last_message": last_message,
        "turns": turns,
        "event_count": event_count,
        "usage": {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "output_tokens": output_tokens,
            "reasoning_output_tokens": reasoning_output_tokens,
            "cache_hit_pct": cache_hit_pct,
        },
        "errors": errors,
    }


def _git_output(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    """在指定目录执行 git 命令。"""
    return run_cmd(["git", "-C", str(repo), *args])


def detect_git_repo(path: Path) -> Path | None:
    """判断路径是否位于 Git 仓库内，是则返回顶层根目录，否则返回 None。"""
    res = _git_output(path, ["rev-parse", "--show-toplevel"])
    if res.returncode != 0:
        return None
    top = res.stdout.strip()
    return Path(top).resolve() if top else None


def resolve_git_base(repo_root: Path, explicit_base: str | None) -> tuple[str, str]:
    """解析基线分支名与基线 commit SHA，并校验仓库至少已有一次提交。"""
    head_check = _git_output(repo_root, ["rev-parse", "--verify", "HEAD"])
    if head_check.returncode != 0:
        raise RuntimeError(
            f"Git 仓库 {repo_root} 尚无任何提交（HEAD 为空），无法创建 worktree。请先提交一次或使用 --no-worktree。"
        )
    if explicit_base:
        base_ref = explicit_base.strip()
        sha_res = _git_output(repo_root, ["rev-parse", "--verify", base_ref])
        if sha_res.returncode != 0:
            raise RuntimeError(f"基线引用不存在: {base_ref} ({sha_res.stderr.strip()})")
        return base_ref, sha_res.stdout.strip()

    branch_res = _git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch_name = branch_res.stdout.strip() if branch_res.returncode == 0 else "HEAD"
    if not branch_name or branch_name == "HEAD":
        sha = head_check.stdout.strip()
        return sha, sha
    return branch_name, head_check.stdout.strip()


def _today_bridge_executor_tokens(state: dict[str, Any], today_str: str) -> int:
    """汇总 state 中今日所有 Codex 轮次消耗的总 token，用于上报 TriBody。"""
    total = 0
    for task in state.get("tasks", {}).values():
        for item in task.get("rounds_history", []):
            at = str(item.get("at", ""))
            if at.startswith(today_str):
                total += int(item.get("input_tokens") or 0) + int(item.get("output_tokens") or 0)
    return total


def emit_tribody_events(
    tribody_dir: Path | None,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """零侵入投递事件到 TriBody-Agents/data/inbox/*.json；目录不存在或异常时静默降级。"""
    if tribody_dir is None or not events:
        return {"emitted": False, "reason": "skipped"}
    try:
        inbox_dir = Path(tribody_dir).expanduser().resolve() / "data" / "inbox"
        if not inbox_dir.is_dir():
            return {"emitted": False, "reason": "inbox_not_found"}
        filename = f"codex-bridge-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.json"
        dest = inbox_dir / filename
        atomic_write_json(dest, events)
        return {"emitted": True, "file": str(dest), "count": len(events)}
    except Exception as exc:
        return {"emitted": False, "reason": f"degraded: {exc}"}


def _read_tribody_today_other_tokens(tribody_dir: Path | None, today_str: str) -> tuple[int, int]:
    """只读方式读取 TriBody 现有当日 hub/advisor token 计数，避免 tokens 事件覆盖其它角色。"""
    if tribody_dir is None:
        return 0, 0
    try:
        tokens_path = Path(tribody_dir).expanduser().resolve() / "data" / "tokens.json"
        if not tokens_path.is_file():
            return 0, 0
        raw = json.loads(tokens_path.read_text(encoding="utf-8"))
        for row in raw.get("series", []):
            if row.get("date") == today_str:
                return int(row.get("hub") or 0), int(row.get("advisor") or 0)
    except Exception:
        pass
    return 0, 0


def _split_verify_command(cmd_str: str) -> list[str]:
    """安全切分验证命令字符串以便在 shell=False 下运行，兼容 Windows 路径。"""
    parts = shlex.split(cmd_str, posix=(os.name != "nt"))
    cleaned: list[str] = []
    for p in parts:
        if len(p) >= 2 and ((p[0] == '"' and p[-1] == '"') or (p[0] == "'" and p[-1] == "'")):
            cleaned.append(p[1:-1])
        else:
            cleaned.append(p)
    if not cleaned:
        raise ValueError("空的验证命令")
    if cleaned[0].lower() in ("python", "python3") and shutil.which(cleaned[0]) is None:
        cleaned[0] = sys.executable
    return cleaned


def _calc_cache_hit_pct(usage_total: dict[str, int]) -> float:
    """计算累计缓存命中率（百分比）。"""
    inp = int(usage_total.get("input_tokens") or 0)
    cached = int(usage_total.get("cached_input_tokens") or 0)
    return round((cached / inp) * 100.0, 2) if inp > 0 else 0.0


def _short_summary(text: str, limit: int = 120) -> str:
    """将多行文本压缩为简短摘要。"""
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 3] + "..."


def cmd_start(args: argparse.Namespace) -> int:
    """处理 start 子命令：创建隔离 worktree（如适用）并启动首轮 Codex 会话。"""
    state_dir = Path(args.state_dir).expanduser().resolve()
    worktree_root = Path(args.worktree_root).expanduser().resolve()
    tribody_dir = Path(args.tribody_dir).expanduser().resolve() if args.tribody_dir else None
    repo_input = Path(args.repo).expanduser().resolve()
    if not repo_input.exists():
        print(json.dumps({"ok": False, "error": f"目标目录不存在: {repo_input}"}, ensure_ascii=False))
        return 1

    task_id = sanitize_task_id(args.task_id)
    prompt = read_prompt(args.prompt, args.prompt_file, required=True)
    mode = args.mode
    effort = default_effort_for_mode(mode, args.effort)
    slim = bool(args.slim)

    state = load_state(state_dir)
    if task_id in state["tasks"] and state["tasks"][task_id].get("status") != "cleaned":
        print(
            json.dumps(
                {"ok": False, "error": "task_exists", "message": f"任务 {task_id} 已存在且未清理"},
                ensure_ascii=False,
            )
        )
        return 1

    git_root = detect_git_repo(repo_input)
    is_git = git_root is not None
    repo_root = git_root if git_root is not None else repo_input
    repo_name = sanitize_repo_name(repo_root.name)

    use_worktree = is_git and (not args.no_worktree)
    base_ref: str | None = None
    base_commit: str | None = None
    branch_name: str | None = None
    worktree_path: Path | None = None
    work_dir: Path = repo_root

    if is_git:
        base_ref, base_commit = resolve_git_base(repo_root, args.base)
    if use_worktree:
        branch_name = f"codex/{task_id}"
        candidate = worktree_root / f"{repo_name}-{task_id}"
        worktree_path = ensure_within_root(candidate, worktree_root)
        if worktree_path.exists():
            print(
                json.dumps(
                    {"ok": False, "error": "worktree_exists", "message": f"Worktree 目录已存在: {worktree_path}"},
                    ensure_ascii=False,
                )
            )
            return 1
        work_dir = worktree_path

    out_file = state_dir / "outputs" / f"{task_id}-r1.txt"
    cmd = build_start_cmd(
        prompt=prompt,
        work_dir=work_dir,
        out_file=out_file,
        mode=mode,
        model=args.model,
        effort=effort,
        slim=slim,
    )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "task_id": task_id,
                    "mode": mode,
                    "model": args.model,
                    "effort": effort,
                    "slim": slim,
                    "is_git": is_git,
                    "use_worktree": use_worktree,
                    "base": base_ref,
                    "branch": branch_name,
                    "worktree": str(worktree_path) if worktree_path else None,
                    "cwd": str(work_dir),
                    "command": cmd,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if use_worktree and worktree_path is not None and branch_name is not None and base_ref is not None:
        worktree_root.mkdir(parents=True, exist_ok=True)
        wt_res = _git_output(repo_root, ["worktree", "add", "-b", branch_name, str(worktree_path), base_ref])
        if wt_res.returncode != 0:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "worktree_create_failed",
                        "message": wt_res.stderr.strip() or wt_res.stdout.strip(),
                    },
                    ensure_ascii=False,
                )
            )
            return 1

    out_file.parent.mkdir(parents=True, exist_ok=True)
    # 启动前即向 TriBody 投递运行中脉冲，让 3D 星盘实时亮起
    emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{task_id}",
                "role": "executor",
                "label": f"Codex {mode} · {task_id}",
                "status": "running",
                "task_id": task_id,
            },
            {
                "type": "dispatch",
                "source": "hub",
                "target": "executor",
                "kind": "dispatch",
                "status": "active",
                "summary": f"[{task_id}] start({mode}): {_short_summary(prompt, 80)}",
                "task_id": task_id,
            },
        ],
    )
    timed_out = False
    try:
        proc = run_cmd(cmd, cwd=work_dir, timeout=args.timeout)
        rc = proc.returncode
        stdout = proc.stdout
        stderr = proc.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = f"命令执行超时（{args.timeout}s）"

    parsed = parse_codex_jsonl(stdout)
    last_msg = parsed["last_message"]
    if not last_msg and out_file.is_file():
        last_msg = out_file.read_text(encoding="utf-8", errors="replace").strip()

    now = utc_now_iso()
    usage = parsed["usage"]
    round_entry = {
        "round": 1,
        "action": "start",
        "mode": mode,
        "effort": effort,
        "at": now,
        "returncode": rc,
        "input_tokens": usage["input_tokens"],
        "cached_input_tokens": usage["cached_input_tokens"],
        "output_tokens": usage["output_tokens"],
        "reasoning_output_tokens": usage["reasoning_output_tokens"],
        "cache_hit_pct": usage["cache_hit_pct"],
        "summary": _short_summary(last_msg or prompt),
    }

    task_status = "active" if (rc == 0 and parsed["session_id"]) else "failed"
    task_record = {
        "task_id": task_id,
        "status": task_status,
        "mode": mode,
        "model": args.model,
        "effort": effort,
        "slim": slim,
        "repo": str(repo_root),
        "repo_name": repo_name,
        "is_git": is_git,
        "base": base_ref,
        "base_commit": base_commit,
        "branch": branch_name,
        "worktree": str(worktree_path) if worktree_path else None,
        "work_dir": str(work_dir),
        "session_id": parsed["session_id"],
        "rounds": 1,
        "usage_total": {
            "input_tokens": usage["input_tokens"],
            "cached_input_tokens": usage["cached_input_tokens"],
            "output_tokens": usage["output_tokens"],
            "reasoning_output_tokens": usage["reasoning_output_tokens"],
        },
        "rounds_history": [round_entry],
        "last_message": last_msg,
        "created_at": now,
        "updated_at": now,
    }
    state["tasks"][task_id] = task_record
    save_state(state_dir, state)

    today = utc_today_str()
    hub_tok, adv_tok = _read_tribody_today_other_tokens(tribody_dir, today)
    exec_tok = _today_bridge_executor_tokens(state, today)
    tribody_res = emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{task_id}",
                "role": "executor",
                "label": f"Codex {mode} · {task_id}",
                "status": "idle" if rc == 0 else "done",
                "task_id": task_id,
            },
            {
                "type": "dispatch",
                "source": "hub",
                "target": "executor",
                "kind": "dispatch",
                "status": "done" if rc == 0 else "failed",
                "summary": f"[{task_id}] start({mode}): {_short_summary(prompt, 80)}",
                "task_id": task_id,
            },
            {
                "type": "task",
                "title": f"[{task_id}] {_short_summary(prompt, 60)}",
                "owner": "executor",
                "project": repo_name,
                "status": "review" if (rc == 0 and mode == "plan") else ("in_progress" if rc == 0 else "blocked"),
                "stage": "plan" if mode == "plan" else "execute",
                "progress": 35 if rc == 0 else 10,
                "notes": f"branch={branch_name or 'none'}, session={parsed['session_id'] or 'none'}",
            },
            {
                "type": "tokens",
                "date": today,
                "hub": hub_tok,
                "executor": exec_tok,
                "advisor": adv_tok,
            },
        ],
    )

    result = {
        "ok": rc == 0 and not timed_out,
        "returncode": rc,
        "timed_out": timed_out,
        "task_id": task_id,
        "session_id": parsed["session_id"],
        "mode": mode,
        "model": args.model,
        "effort": effort,
        "slim": slim,
        "branch": branch_name,
        "worktree": str(worktree_path) if worktree_path else None,
        "rounds": 1,
        "usage": usage,
        "last_message": last_msg,
        "errors": parsed["errors"],
        "stderr": stderr.strip() if rc != 0 else "",
        "tribody": tribody_res,
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else (rc if rc != 0 else 1)


def cmd_resume(args: argparse.Namespace) -> int:
    """处理 resume 子命令：在同一 session_id 与工作目录下续接多轮并监控缓存命中。"""
    state_dir = Path(args.state_dir).expanduser().resolve()
    tribody_dir = Path(args.tribody_dir).expanduser().resolve() if args.tribody_dir else None
    task_id = sanitize_task_id(args.task_id)
    prompt = read_prompt(args.prompt, args.prompt_file, required=True)

    state = load_state(state_dir)
    task = state["tasks"].get(task_id)
    if not task:
        print(json.dumps({"ok": False, "error": "task_not_found", "message": f"未找到任务: {task_id}"}, ensure_ascii=False))
        return 1

    session_id = task.get("session_id")
    if not session_id:
        print(
            json.dumps(
                {"ok": False, "error": "missing_session_id", "message": f"任务 {task_id} 缺少 session_id，无法 resume"},
                ensure_ascii=False,
            )
        )
        return 1

    current_rounds = int(task.get("rounds") or 0)
    if current_rounds >= args.max_rounds and not args.force:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "max_rounds_exceeded",
                    "message": (
                        f"任务 {task_id} 已达轮次上限 ({current_rounds}/{args.max_rounds})。"
                        "为防止上下文膨胀与缓存退化，已拦截；如确需继续请加 --force 或新开任务。"
                    ),
                    "task_id": task_id,
                    "rounds": current_rounds,
                    "max_rounds": args.max_rounds,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 2

    work_dir = Path(task["work_dir"]).resolve()
    if not work_dir.exists():
        print(
            json.dumps(
                {"ok": False, "error": "work_dir_missing", "message": f"工作目录不存在: {work_dir}"},
                ensure_ascii=False,
            )
        )
        return 1

    prev_mode = str(task.get("mode", "code"))
    mode = args.mode or prev_mode
    if args.effort:
        effort = args.effort
    elif mode != prev_mode:
        effort = default_effort_for_mode(mode, None)
    else:
        effort = str(task.get("effort") or default_effort_for_mode(mode, None))

    # 强制保持与首轮一致的模型与 --slim 策略以守住 Prompt Cache
    model = str(task.get("model") or resolve_default_model())
    slim = bool(task.get("slim", True))
    next_round = current_rounds + 1
    out_file = state_dir / "outputs" / f"{task_id}-r{next_round}.txt"

    cmd = build_resume_cmd(
        session_id=session_id,
        prompt=prompt,
        out_file=out_file,
        mode=mode,
        model=model,
        effort=effort,
        slim=slim,
    )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "task_id": task_id,
                    "session_id": session_id,
                    "round_next": next_round,
                    "mode": mode,
                    "model": model,
                    "effort": effort,
                    "slim": slim,
                    "cwd": str(work_dir),
                    "command": cmd,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    out_file.parent.mkdir(parents=True, exist_ok=True)
    # 启动前即向 TriBody 投递运行中脉冲，让 3D 星盘实时亮起
    emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{task_id}",
                "role": "executor",
                "label": f"Codex {mode} · {task_id} (r{next_round})",
                "status": "running",
                "task_id": task_id,
            },
            {
                "type": "dispatch",
                "source": "hub",
                "target": "executor",
                "kind": "dispatch",
                "status": "active",
                "summary": f"[{task_id}] resume r{next_round}({mode}): {_short_summary(prompt, 70)}",
                "task_id": task_id,
            },
        ],
    )
    timed_out = False
    try:
        proc = run_cmd(cmd, cwd=work_dir, timeout=args.timeout)
        rc = proc.returncode
        stdout = proc.stdout
        stderr = proc.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = f"命令执行超时（{args.timeout}s）"

    parsed = parse_codex_jsonl(stdout)
    last_msg = parsed["last_message"]
    if not last_msg and out_file.is_file():
        last_msg = out_file.read_text(encoding="utf-8", errors="replace").strip()

    now = utc_now_iso()
    usage = parsed["usage"]
    usage_total = task.setdefault(
        "usage_total",
        {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0},
    )
    usage_total["input_tokens"] = int(usage_total.get("input_tokens") or 0) + usage["input_tokens"]
    usage_total["cached_input_tokens"] = int(usage_total.get("cached_input_tokens") or 0) + usage["cached_input_tokens"]
    usage_total["output_tokens"] = int(usage_total.get("output_tokens") or 0) + usage["output_tokens"]
    usage_total["reasoning_output_tokens"] = int(usage_total.get("reasoning_output_tokens") or 0) + usage["reasoning_output_tokens"]

    round_entry = {
        "round": next_round,
        "action": "resume",
        "mode": mode,
        "effort": effort,
        "at": now,
        "returncode": rc,
        "input_tokens": usage["input_tokens"],
        "cached_input_tokens": usage["cached_input_tokens"],
        "output_tokens": usage["output_tokens"],
        "reasoning_output_tokens": usage["reasoning_output_tokens"],
        "cache_hit_pct": usage["cache_hit_pct"],
        "summary": _short_summary(last_msg or prompt),
    }

    task["rounds"] = next_round
    task["mode"] = mode
    task["effort"] = effort
    task["status"] = "active" if rc == 0 else "failed"
    if parsed["session_id"]:
        task["session_id"] = parsed["session_id"]
    task["last_message"] = last_msg
    task["updated_at"] = now
    task.setdefault("rounds_history", []).append(round_entry)
    save_state(state_dir, state)

    today = utc_today_str()
    hub_tok, adv_tok = _read_tribody_today_other_tokens(tribody_dir, today)
    exec_tok = _today_bridge_executor_tokens(state, today)
    tribody_res = emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{task_id}",
                "role": "executor",
                "label": f"Codex {mode} · {task_id} (R{next_round})",
                "status": "idle" if rc == 0 else "done",
                "task_id": task_id,
            },
            {
                "type": "dispatch",
                "source": "hub",
                "target": "executor",
                "kind": "dispatch",
                "status": "done" if rc == 0 else "failed",
                "summary": f"[{task_id}] resume R{next_round}({mode}): {_short_summary(prompt, 80)}",
                "task_id": task_id,
            },
            {
                "type": "tokens",
                "date": today,
                "hub": hub_tok,
                "executor": exec_tok,
                "advisor": adv_tok,
            },
        ],
    )

    result = {
        "ok": rc == 0 and not timed_out,
        "returncode": rc,
        "timed_out": timed_out,
        "task_id": task_id,
        "session_id": task["session_id"],
        "mode": mode,
        "model": model,
        "effort": effort,
        "slim": slim,
        "rounds": next_round,
        "usage": usage,
        "usage_total": {**usage_total, "cache_hit_pct": _calc_cache_hit_pct(usage_total)},
        "last_message": last_msg,
        "errors": parsed["errors"],
        "stderr": stderr.strip() if rc != 0 else "",
        "tribody": tribody_res,
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else (rc if rc != 0 else 1)


def cmd_review(args: argparse.Namespace) -> int:
    """处理 review 子命令：调用 Codex 执行只读代码审查。"""
    state_dir = Path(args.state_dir).expanduser().resolve()
    tribody_dir = Path(args.tribody_dir).expanduser().resolve() if args.tribody_dir else None
    repo_path = Path(args.repo).expanduser().resolve()
    if not repo_path.exists():
        print(json.dumps({"ok": False, "error": f"目标仓库不存在: {repo_path}"}, ensure_ascii=False))
        return 1

    targets_selected = sum(bool(x) for x in (args.base, args.uncommitted, args.commit))
    if targets_selected > 1:
        print(
            json.dumps(
                {"ok": False, "error": "invalid_args", "message": "--base、--uncommitted、--commit 只能三选一"},
                ensure_ascii=False,
            )
        )
        return 1

    prompt = read_prompt(args.prompt, args.prompt_file, required=False) if (args.prompt or args.prompt_file) else None
    uncommitted = bool(args.uncommitted)
    if targets_selected == 0 and not prompt:
        uncommitted = True

    review_id = f"review-{uuid.uuid4().hex[:6]}"
    out_file = state_dir / "outputs" / f"{review_id}.txt"
    cmd = build_review_cmd(
        out_file=out_file,
        model=args.model,
        effort=args.effort,
        slim=bool(args.slim),
        base=args.base,
        uncommitted=uncommitted,
        commit=args.commit,
        prompt=prompt,
    )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "cwd": str(repo_path),
                    "model": args.model,
                    "effort": args.effort,
                    "slim": bool(args.slim),
                    "command": cmd,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    out_file.parent.mkdir(parents=True, exist_ok=True)
    # 审查启动前向 TriBody 投递活跃脉冲
    emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{review_id}",
                "role": "executor",
                "label": f"Codex review · {repo_path.name}",
                "status": "running",
            },
            {
                "type": "dispatch",
                "source": "hub",
                "target": "executor",
                "kind": "consult",
                "status": "active",
                "summary": f"Codex review ({repo_path.name}) running",
            },
        ],
    )
    timed_out = False
    try:
        proc = run_cmd(cmd, cwd=repo_path, timeout=args.timeout)
        rc = proc.returncode
        stdout = proc.stdout
        stderr = proc.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = f"命令执行超时（{args.timeout}s）"

    parsed = parse_codex_jsonl(stdout)
    last_msg = parsed["last_message"]
    if not last_msg and out_file.is_file():
        last_msg = out_file.read_text(encoding="utf-8", errors="replace").strip()

    tribody_res = emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{review_id}",
                "role": "executor",
                "label": f"Codex review · {repo_path.name}",
                "status": "done",
            },
            {
                "type": "dispatch",
                "source": "executor",
                "target": "hub",
                "kind": "receipt",
                "status": "done" if rc == 0 else "failed",
                "summary": f"Codex review ({repo_path.name}): {_short_summary(last_msg or 'done', 80)}",
            },
        ],
    )

    result = {
        "ok": rc == 0 and not timed_out,
        "returncode": rc,
        "timed_out": timed_out,
        "session_id": parsed["session_id"],
        "model": args.model,
        "effort": args.effort,
        "slim": bool(args.slim),
        "usage": parsed["usage"],
        "last_message": last_msg,
        "errors": parsed["errors"],
        "stderr": stderr.strip() if rc != 0 else "",
        "tribody": tribody_res,
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else (rc if rc != 0 else 1)


def inspect_task_data(state_dir: Path, task_id: str) -> dict[str, Any]:
    """收集单个任务的 worktree 状态、diff 统计、新增提交与缓存命中率，供 CLI 与 MCP 复用。"""
    cleaned_id = sanitize_task_id(task_id)
    state = load_state(state_dir)
    task = state["tasks"].get(cleaned_id)
    if not task:
        return {"ok": False, "error": "task_not_found", "message": f"未找到任务: {cleaned_id}"}

    work_dir = Path(task["work_dir"]).resolve()
    git_status = ""
    diff_stat = ""
    commits: list[str] = []
    if task.get("is_git") and work_dir.exists():
        st = _git_output(work_dir, ["status", "--short"])
        git_status = st.stdout.rstrip()
        base_ref = task.get("base_commit") or task.get("base") or "HEAD"
        df = _git_output(work_dir, ["diff", "--stat", f"{base_ref}...HEAD"])
        diff_stat = df.stdout.rstrip()
        lg = _git_output(work_dir, ["log", "--oneline", f"{base_ref}..HEAD"])
        commits = [line for line in lg.stdout.splitlines() if line.strip()]

    usage_total = task.get("usage_total", {})
    return {
        "ok": True,
        "task_id": cleaned_id,
        "status": task.get("status"),
        "mode": task.get("mode"),
        "model": task.get("model"),
        "session_id": task.get("session_id"),
        "branch": task.get("branch"),
        "base": task.get("base"),
        "worktree": task.get("worktree"),
        "worktree_exists": work_dir.exists(),
        "rounds": task.get("rounds", 0),
        "cache_hit_pct": _calc_cache_hit_pct(usage_total),
        "usage_total": usage_total,
        "git_status": git_status.splitlines() if git_status else [],
        "diff_stat": diff_stat,
        "commits": commits,
        "rounds_history": task.get("rounds_history", []),
    }


def cmd_inspect(args: argparse.Namespace) -> int:
    """处理 inspect 子命令：查看 worktree 改动状态、diff 统计、新增提交与缓存命中率。"""
    state_dir = Path(args.state_dir).expanduser().resolve()
    out = inspect_task_data(state_dir, args.task_id)
    print(json.dumps(out, indent=2 if out.get("ok") else None, ensure_ascii=False))
    return 0 if out.get("ok") else 1


def cmd_merge(args: argparse.Namespace) -> int:
    """处理 merge 子命令：主仓洁净校验 -> 验证命令门禁 -> 合并（冲突自动中止）-> 清理与回执。"""
    state_dir = Path(args.state_dir).expanduser().resolve()
    tribody_dir = Path(args.tribody_dir).expanduser().resolve() if args.tribody_dir else None
    task_id = sanitize_task_id(args.task_id)

    state = load_state(state_dir)
    task = state["tasks"].get(task_id)
    if not task:
        print(json.dumps({"ok": False, "error": "task_not_found", "message": f"未找到任务: {task_id}"}, ensure_ascii=False))
        return 1

    if not task.get("is_git") or not task.get("worktree") or not task.get("branch"):
        print(
            json.dumps(
                {"ok": False, "error": "no_worktree_branch", "message": f"任务 {task_id} 未使用隔离 worktree 分支，无法执行 git 合并"},
                ensure_ascii=False,
            )
        )
        return 1

    repo_root = Path(task["repo"]).resolve()
    worktree_path = Path(task["worktree"]).resolve()
    branch = str(task["branch"])

    if not worktree_path.exists():
        print(json.dumps({"ok": False, "error": "worktree_missing", "message": f"Worktree 不存在: {worktree_path}"}, ensure_ascii=False))
        return 1

    # 1. 检查主仓库必须干净
    main_st = _git_output(repo_root, ["status", "--porcelain"])
    if main_st.returncode != 0:
        print(json.dumps({"ok": False, "error": "git_status_failed", "message": main_st.stderr.strip()}, ensure_ascii=False))
        return 1
    if main_st.stdout.strip():
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "main_repo_dirty",
                    "message": "主仓库存在未提交改动，已阻止合并以防误覆盖，请先清理或提交主仓库工作区。",
                    "dirty_files": main_st.stdout.splitlines(),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 1

    # 2. 检查 worktree 是否有未提交改动
    wt_st = _git_output(worktree_path, ["status", "--porcelain"])
    if wt_st.returncode != 0:
        print(json.dumps({"ok": False, "error": "worktree_status_failed", "message": wt_st.stderr.strip()}, ensure_ascii=False))
        return 1
    if wt_st.stdout.strip():
        if not args.auto_commit:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "worktree_dirty",
                        "message": "Worktree 存在未提交改动，请先在 worktree 内提交，或追加 --auto-commit 自动提交后再合并。",
                        "dirty_files": wt_st.stdout.splitlines(),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 1
        add_res = _git_output(worktree_path, ["add", "-A"])
        if add_res.returncode != 0:
            print(json.dumps({"ok": False, "error": "auto_commit_failed", "message": add_res.stderr.strip()}, ensure_ascii=False))
            return 1
        commit_msg = args.commit_message or f"codex({task_id}): auto-commit worktree changes"
        cm_res = _git_output(worktree_path, ["commit", "-m", commit_msg])
        if cm_res.returncode != 0:
            print(json.dumps({"ok": False, "error": "auto_commit_failed", "message": cm_res.stderr.strip() or cm_res.stdout.strip()}, ensure_ascii=False))
            return 1

    # 3. 在 worktree 内运行全部验证命令
    verify_results: list[dict[str, Any]] = []
    for raw_cmd in args.verify_cmd or []:
        parts = _split_verify_command(raw_cmd)
        vproc = run_cmd(parts, cwd=worktree_path, timeout=DEFAULT_TIMEOUT)
        item = {
            "command": raw_cmd,
            "returncode": vproc.returncode,
            "stdout": vproc.stdout.strip(),
            "stderr": vproc.stderr.strip(),
        }
        verify_results.append(item)
        if vproc.returncode != 0:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "verify_failed",
                        "message": f"验证命令失败（退出码 {vproc.returncode}），已阻止合并并保留 worktree。",
                        "failed_command": item,
                        "verify_results": verify_results,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 1

    # 4. 执行合并，冲突时自动回滚保护主仓库
    if args.strategy == "squash":
        merge_res = _git_output(repo_root, ["merge", "--squash", branch])
        if merge_res.returncode != 0:
            _git_output(repo_root, ["reset", "--merge"])
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "merge_conflict",
                        "message": "Squash 合并发生冲突，已自动回滚主仓库现场并保留 worktree。",
                        "detail": merge_res.stderr.strip() or merge_res.stdout.strip(),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 1
        staged = _git_output(repo_root, ["diff", "--cached", "--quiet"])
        if staged.returncode != 0:
            cm = _git_output(repo_root, ["commit", "-m", f"codex({task_id}): squash merge {branch}"])
            if cm.returncode != 0:
                _git_output(repo_root, ["reset", "--merge"])
                print(json.dumps({"ok": False, "error": "squash_commit_failed", "message": cm.stderr.strip()}, ensure_ascii=False))
                return 1
    else:
        merge_res = _git_output(repo_root, ["merge", "--no-ff", branch, "-m", f"Merge {branch} ({task_id})"])
        if merge_res.returncode != 0:
            _git_output(repo_root, ["merge", "--abort"])
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "merge_conflict",
                        "message": "Git 合并发生冲突，已自动执行 git merge --abort 保护主仓库现场并保留 worktree。",
                        "detail": merge_res.stderr.strip() or merge_res.stdout.strip(),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 1

    # 5. 合并成功后按需清理 worktree 与分支（使用 --force 以清理 verify-cmd 产生的 __pycache__ 等未跟踪产物）
    cleaned_worktree = False
    if not args.keep_worktree:
        rm_res = _git_output(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
        if rm_res.returncode == 0:
            _git_output(repo_root, ["worktree", "prune"])
            _git_output(repo_root, ["branch", "-D", branch])
            cleaned_worktree = True

    now = utc_now_iso()
    task["status"] = "merged"
    task["updated_at"] = now
    task["merged_at"] = now
    task["merge_strategy"] = args.strategy
    save_state(state_dir, state)

    tribody_res = emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{task_id}",
                "role": "executor",
                "label": f"Codex merged · {task_id}",
                "status": "done",
                "task_id": task_id,
            },
            {
                "type": "dispatch",
                "source": "executor",
                "target": "hub",
                "kind": "receipt",
                "status": "done",
                "summary": f"[{task_id}] verified & merged ({args.strategy})",
                "task_id": task_id,
            },
            {
                "type": "task",
                "title": f"[{task_id}] 已验收合并 ({args.strategy})",
                "owner": "executor",
                "project": task.get("repo_name", "default"),
                "status": "done",
                "stage": "done",
                "progress": 100,
                "receipt_verified": True,
                "notes": f"verify_cmds={len(verify_results)}, cleaned={cleaned_worktree}",
            },
        ],
    )

    print(
        json.dumps(
            {
                "ok": True,
                "task_id": task_id,
                "strategy": args.strategy,
                "branch": branch,
                "cleaned_worktree": cleaned_worktree,
                "verify_results": verify_results,
                "tribody": tribody_res,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cleanup_task_data(
    state_dir: Path,
    task_id: str,
    *,
    force: bool = False,
    tribody_dir: Path | None = None,
) -> dict[str, Any]:
    """安全移除任务对应的 worktree 与分支并更新状态，供 CLI 与 MCP 复用。"""
    cleaned_id = sanitize_task_id(task_id)
    state = load_state(state_dir)
    task = state["tasks"].get(cleaned_id)
    if not task:
        return {"ok": False, "error": "task_not_found", "message": f"未找到任务: {cleaned_id}"}

    removed_worktree = False
    deleted_branch = False
    if task.get("is_git"):
        repo_root = Path(task["repo"]).resolve()
        wt = Path(task["worktree"]).resolve() if task.get("worktree") else None
        branch = task.get("branch")

        if wt is not None and wt.exists():
            rm_args = ["worktree", "remove"]
            if force:
                rm_args.append("--force")
            rm_args.append(str(wt))
            rm_res = _git_output(repo_root, rm_args)
            if rm_res.returncode != 0:
                return {
                    "ok": False,
                    "error": "worktree_remove_failed",
                    "message": rm_res.stderr.strip() or rm_res.stdout.strip(),
                }
            removed_worktree = True
        _git_output(repo_root, ["worktree", "prune"])

        if branch:
            br_check = _git_output(repo_root, ["rev-parse", "--verify", f"refs/heads/{branch}"])
            if br_check.returncode == 0:
                br_res = _git_output(repo_root, ["branch", "-D", branch])
                if br_res.returncode != 0:
                    return {
                        "ok": False,
                        "error": "branch_delete_failed",
                        "message": br_res.stderr.strip() or br_res.stdout.strip(),
                    }
                deleted_branch = True

    task["status"] = "cleaned"
    task["updated_at"] = utc_now_iso()
    save_state(state_dir, state)

    tribody_res = emit_tribody_events(
        tribody_dir,
        [
            {
                "type": "session",
                "session_id": f"CB-{cleaned_id}",
                "role": "executor",
                "label": f"Codex cleaned · {cleaned_id}",
                "status": "done",
                "task_id": cleaned_id,
            }
        ],
    )

    return {
        "ok": True,
        "task_id": cleaned_id,
        "status": "cleaned",
        "removed_worktree": removed_worktree,
        "deleted_branch": deleted_branch,
        "tribody": tribody_res,
    }


def cmd_cleanup(args: argparse.Namespace) -> int:
    """处理 cleanup 子命令：安全移除 worktree 与对应分支，并标记任务为 cleaned。"""
    state_dir = Path(args.state_dir).expanduser().resolve()
    tribody_dir = Path(args.tribody_dir).expanduser().resolve() if args.tribody_dir else None
    out = cleanup_task_data(state_dir, args.task_id, force=bool(args.force), tribody_dir=tribody_dir)
    print(json.dumps(out, indent=2 if out.get("ok") else None, ensure_ascii=False))
    return 0 if out.get("ok") else 1


def cmd_quota(args: argparse.Namespace) -> int:
    """处理 quota 子命令：采集并输出三池实时额度、忙闲、路由建议与任务快照。"""
    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))
    from quota_monitor import QuotaMonitorService

    state_dir = Path(args.state_dir).expanduser().resolve()
    service = QuotaMonitorService(state_dir)
    snapshot = service.get_snapshot(force_quota_refresh=bool(args.force))
    print(json.dumps(snapshot, indent=2, ensure_ascii=False))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """处理 list 子命令：汇总列出全部桥接任务状态与缓存命中率。"""
    state_dir = Path(args.state_dir).expanduser().resolve()
    state = load_state(state_dir)
    rows: list[dict[str, Any]] = []
    for task in state.get("tasks", {}).values():
        usage_total = task.get("usage_total", {})
        rows.append(
            {
                "task_id": task.get("task_id"),
                "status": task.get("status"),
                "mode": task.get("mode"),
                "rounds": task.get("rounds", 0),
                "session_id": task.get("session_id"),
                "branch": task.get("branch"),
                "cache_hit_pct": _calc_cache_hit_pct(usage_total),
                "updated_at": task.get("updated_at"),
            }
        )
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    print(json.dumps({"ok": True, "count": len(rows), "tasks": rows}, indent=2, ensure_ascii=False))
    return 0


def add_web_arguments(parser: argparse.ArgumentParser) -> None:
    """桥接命令与独立入口共用的 Web 参数。"""
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-remote", action="store_true", help="允许非回环访问，仅限可信网络")
    parser.add_argument("--open", action=argparse.BooleanOptionalAction, default=True, help="自动打开浏览器")
    parser.add_argument("--html", help="覆盖监工台 HTML 文件路径")
    parser.add_argument("--quiet", action="store_true", help="隐藏启动提示")


def build_parser() -> argparse.ArgumentParser:
    """构建命令行解析器，支持将公共路径覆盖参数放在主命令或子命令后。"""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--state-dir",
        default=argparse.SUPPRESS,
        help=f"状态存储目录覆盖路径（环境变量 CODEX_BRIDGE_STATE_DIR，默认: {DEFAULT_STATE_DIR}）",
    )
    common.add_argument(
        "--worktree-root",
        default=argparse.SUPPRESS,
        help=f"Worktree 统一隔离根目录（环境变量 CODEX_BRIDGE_WORKTREE_ROOT，默认: {DEFAULT_WORKTREE_ROOT}）",
    )
    common.add_argument(
        "--tribody-dir",
        default=argparse.SUPPRESS,
        help=f"可选遥测根目录，用于自动投递 data/inbox 事件（环境变量 CODEX_BRIDGE_TRIBODY_DIR，默认: {DEFAULT_TRIBODY_DIR}）",
    )

    parser = argparse.ArgumentParser(
        prog="codex_bridge.py",
        description="轻量跨 Agent 桥接器（Antigravity <-> Codex CLI，纯标准库零依赖）",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="cmd", required=True, title="子命令")

    # start
    p_start = sub.add_parser("start", parents=[common], help="开启隔离 worktree 与首轮 Codex 会话")
    p_start.add_argument("--repo", default=".", help="目标项目或 Git 仓库路径（默认当前目录）")
    p_start.add_argument("--task-id", default=None, help="自定义任务 ID（省略则自动生成）")
    p_start.add_argument("--prompt", default=None, help="任务提示词文本")
    p_start.add_argument("--prompt-file", default=None, help="从文件读取任务提示词（UTF-8）")
    p_start.add_argument("--mode", choices=("code", "plan"), default="code", help="执行模式：code(可写) 或 plan(只读规划)，默认 code")
    default_model = resolve_default_model()
    p_start.add_argument("--model", default=default_model, help=f"Codex 模型名称（默认: {default_model}）")
    p_start.add_argument("--effort", default=None, help="推理强度（默认 code=medium, plan=high）")
    p_start.add_argument(
        "--slim",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否开启 --ignore-user-config 轻装启动以保鉴权并甩掉重型 MCP（默认开启）",
    )
    p_start.add_argument("--no-worktree", action="store_true", help="跳过创建 git worktree，直接在目标目录运行")
    p_start.add_argument("--base", default=None, help="Worktree 基线分支或引用（默认当前分支或 HEAD）")
    p_start.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"执行超时秒数（默认: {DEFAULT_TIMEOUT}）")
    p_start.add_argument("--dry-run", action="store_true", help="仅输出构造好的命令与路径，不实际创建 worktree 或调用 Codex")

    # resume
    p_resume = sub.add_parser("resume", parents=[common], help="在同一 session_id 与工作目录下续接多轮并保缓存")
    p_resume.add_argument("--task-id", required=True, help="已有任务 ID")
    p_resume.add_argument("--prompt", default=None, help="本轮追加提示词")
    p_resume.add_argument("--prompt-file", default=None, help="从文件读取追加提示词（UTF-8）")
    p_resume.add_argument("--mode", choices=("code", "plan"), default=None, help="切换执行模式（例如由 plan 转为 code）")
    p_resume.add_argument("--effort", default=None, help="覆盖推理强度（默认沿用上轮或按新模式默认）")
    p_resume.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS, help=f"最大复用轮次拦截阈值（默认: {DEFAULT_MAX_ROUNDS}）")
    p_resume.add_argument("--force", action="store_true", help="突破 --max-rounds 轮次上限强行继续")
    p_resume.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"执行超时秒数（默认: {DEFAULT_TIMEOUT}）")
    p_resume.add_argument("--dry-run", action="store_true", help="仅输出构造好的 resume 命令与 cwd，不实际调用 Codex")

    # review
    p_review = sub.add_parser("review", parents=[common], help="执行独立只读代码审查（codex exec review）")
    p_review.add_argument("--repo", default=".", help="待审查 Git 仓库路径（默认当前目录）")
    p_review.add_argument("--base", default=None, help="与指定基线分支对比审查")
    p_review.add_argument("--uncommitted", action="store_true", help="审查当前未提交改动（含暂存/未暂存/未跟踪）")
    p_review.add_argument("--commit", default=None, help="审查指定提交 SHA")
    p_review.add_argument("--prompt", default=None, help="附加审查要求")
    p_review.add_argument("--prompt-file", default=None, help="从文件读取审查要求")
    p_review.add_argument("--model", default=default_model, help=f"Codex 模型名称（默认: {default_model}）")
    p_review.add_argument("--effort", default="high", help="审查推理强度（默认: high）")
    p_review.add_argument(
        "--slim",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否开启 --ignore-user-config（默认开启）",
    )
    p_review.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"执行超时秒数（默认: {DEFAULT_TIMEOUT}）")
    p_review.add_argument("--dry-run", action="store_true", help="仅输出构造好的 review 命令，不实际调用 Codex")

    # inspect
    p_inspect = sub.add_parser("inspect", parents=[common], help="检视任务 worktree 改动、提交、轮次与缓存命中率")
    p_inspect.add_argument("--task-id", required=True, help="目标任务 ID")

    # merge
    p_merge = sub.add_parser("merge", parents=[common], help="验证通过后安全合并 worktree 分支回主仓库")
    p_merge.add_argument("--task-id", required=True, help="目标任务 ID")
    p_merge.add_argument("--strategy", choices=("merge", "squash"), default="merge", help="合并策略：merge(--no-ff) 或 squash，默认 merge")
    p_merge.add_argument("--verify-cmd", action="append", default=[], help="合并前必须在 worktree 内通过的验证命令（可多次指定）")
    p_merge.add_argument("--auto-commit", action="store_true", help="若 worktree 有未提交改动则自动暂存并提交后再验证合并")
    p_merge.add_argument("--commit-message", default=None, help="配合 --auto-commit 使用的提交信息")
    p_merge.add_argument("--keep-worktree", action="store_true", help="合并成功后保留 worktree 与分支不自动删除")

    # cleanup
    p_cleanup = sub.add_parser("cleanup", parents=[common], help="安全移除任务对应的 worktree 与分支")
    p_cleanup.add_argument("--task-id", required=True, help="目标任务 ID")
    p_cleanup.add_argument("--force", action="store_true", help="强制移除存在未提交改动的 worktree")

    # list
    sub.add_parser("list", parents=[common], help="列出所有桥接任务状态与缓存命中率汇总")

    # quota
    p_quota = sub.add_parser("quota", parents=[common], help="采集三池（Gemini/Codex/Claude）真实额度、忙闲与路由建议")
    p_quota.add_argument("--force", action="store_true", help="跳过 45 秒缓存，强制实时查询 agy 最新额度")

    p_serve = sub.add_parser("serve", aliases=["web"], parents=[common], help="启动独立 Web 控制台")
    add_web_arguments(p_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口。"""
    configure_console_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "state_dir"):
        args.state_dir = str(resolve_default_state_dir())
    if not hasattr(args, "worktree_root"):
        args.worktree_root = str(resolve_default_worktree_root())
    if not hasattr(args, "tribody_dir"):
        args.tribody_dir = str(resolve_default_tribody_dir())
    try:
        if args.cmd == "start":
            return cmd_start(args)
        if args.cmd == "resume":
            return cmd_resume(args)
        if args.cmd == "review":
            return cmd_review(args)
        if args.cmd == "inspect":
            return cmd_inspect(args)
        if args.cmd == "merge":
            return cmd_merge(args)
        if args.cmd == "cleanup":
            return cmd_cleanup(args)
        if args.cmd == "list":
            return cmd_list(args)
        if args.cmd == "quota":
            return cmd_quota(args)
        if args.cmd in {"serve", "web"}:
            import web_server

            try:
                return web_server.run_server(
                    host=args.host, port=args.port, state_dir=args.state_dir, html_path=args.html,
                    open_browser=args.open, allow_remote=args.allow_remote, quiet=args.quiet,
                )
            except (ValueError, OSError) as exc:
                print(f"Web 控制台启动失败：{exc}", file=sys.stderr)
                return 1
        parser.print_help()
        return 1
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": "bridge_error", "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
