#!/usr/bin/env python3
"""codex-bridge 单元测试套件（纯标准库 unittest）。"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE_DIR))

import codex_bridge  # noqa: E402


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    (path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(path, "add", "app.py")
    _git(path, "commit", "-m", "init repo")


class CommandBuilderTests(unittest.TestCase):
    def test_start_cmd_code_and_plan_with_slim(self) -> None:
        cmd_code = codex_bridge.build_start_cmd(
            prompt="实现功能",
            work_dir=Path("wt/demo"),
            out_file=Path("state/out.txt"),
            mode="code",
            model="gpt-6.3-astra",
            effort="medium",
            slim=True,
        )
        self.assertEqual(cmd_code[:2], ["codex", "exec"])
        self.assertIn("-s", cmd_code)
        self.assertEqual(cmd_code[cmd_code.index("-s") + 1], "workspace-write")
        self.assertIn("--ignore-user-config", cmd_code)
        self.assertIn("-C", cmd_code)
        self.assertEqual(cmd_code[-1], "实现功能")

        cmd_plan_noslim = codex_bridge.build_start_cmd(
            prompt="先规划",
            work_dir=Path("wt/demo"),
            out_file=Path("state/out.txt"),
            mode="plan",
            model="gpt-6.3-astra",
            effort="high",
            slim=False,
        )
        self.assertEqual(cmd_plan_noslim[cmd_plan_noslim.index("-s") + 1], "read-only")
        self.assertNotIn("--ignore-user-config", cmd_plan_noslim)

    def test_resume_cmd_no_C_no_s_uses_config_sandbox(self) -> None:
        cmd = codex_bridge.build_resume_cmd(
            session_id="01a2759c-2d94-7c00-ba87-cdc75b7dfe88",
            prompt="按规划开始写代码",
            out_file=Path("state/r2.txt"),
            mode="code",
            model="gpt-6.3-astra",
            effort="medium",
            slim=True,
        )
        self.assertEqual(cmd[:3], ["codex", "exec", "resume"])
        self.assertNotIn("-C", cmd)
        self.assertNotIn("-s", cmd)
        self.assertIn('sandbox_mode="workspace-write"', cmd)
        self.assertIn("--ignore-user-config", cmd)
        self.assertEqual(cmd[-2:], ["01a2759c-2d94-7c00-ba87-cdc75b7dfe88", "按规划开始写代码"])

    def test_review_cmd_variants(self) -> None:
        cmd_base = codex_bridge.build_review_cmd(
            out_file=Path("state/rev.txt"),
            model="gpt-6.3-astra",
            effort="high",
            slim=True,
            base="main",
            prompt="重点检查并发安全",
        )
        self.assertEqual(cmd_base[:3], ["codex", "exec", "review"])
        self.assertIn("--base", cmd_base)
        self.assertEqual(cmd_base[-1], "重点检查并发安全")

        cmd_uncommitted = codex_bridge.build_review_cmd(
            out_file=Path("state/rev.txt"),
            model="gpt-6.3-astra",
            effort="high",
            slim=False,
            uncommitted=True,
        )
        self.assertIn("--uncommitted", cmd_uncommitted)
        self.assertNotIn("--ignore-user-config", cmd_uncommitted)

        cmd_commit = codex_bridge.build_review_cmd(
            out_file=Path("state/rev.txt"),
            model="gpt-6.3-astra",
            effort="high",
            slim=True,
            commit="abc1234",
        )
        self.assertIn("--commit", cmd_commit)
        self.assertEqual(cmd_commit[cmd_commit.index("--commit") + 1], "abc1234")


class ParserAndSafetyTests(unittest.TestCase):
    def test_parse_codex_jsonl_real_schema_and_multiturn(self) -> None:
        stdout = "\n".join(
            [
                "not json warning line",
                json.dumps({"type": "thread.started", "thread_id": "01a2759c-2d94-7c00-ba87-cdc75b7dfe88"}),
                json.dumps({"type": "turn.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_0", "type": "agent_message", "text": "第一步完成", "phase": "commentary"},
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 10000, "cached_input_tokens": 8000, "output_tokens": 100, "reasoning_output_tokens": 20},
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_1", "type": "agent_message", "text": "最终答复 OK", "phase": "final_answer"},
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 12000, "cached_input_tokens": 10000, "output_tokens": 50, "reasoning_output_tokens": 10},
                    }
                ),
            ]
        )
        parsed = codex_bridge.parse_codex_jsonl(stdout)
        self.assertEqual(parsed["session_id"], "01a2759c-2d94-7c00-ba87-cdc75b7dfe88")
        self.assertEqual(parsed["last_message"], "最终答复 OK")
        self.assertEqual(parsed["turns"], 2)
        self.assertEqual(parsed["usage"]["input_tokens"], 22000)
        self.assertEqual(parsed["usage"]["cached_input_tokens"], 18000)
        self.assertEqual(parsed["usage"]["output_tokens"], 150)
        self.assertEqual(parsed["usage"]["reasoning_output_tokens"], 30)
        self.assertEqual(parsed["usage"]["cache_hit_pct"], 81.82)

    def test_sanitize_task_id_and_root_guard(self) -> None:
        with self.assertRaises(ValueError):
            codex_bridge.sanitize_task_id("../evil")
        with self.assertRaises(ValueError):
            codex_bridge.sanitize_task_id("a/b")
        with self.assertRaises(ValueError):
            codex_bridge.sanitize_task_id("a\\b")
        self.assertEqual(codex_bridge.sanitize_task_id("task_01-fix"), "task_01-fix")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wt"
            root.mkdir()
            with self.assertRaises(ValueError):
                codex_bridge.ensure_within_root(Path(tmp) / "outside", root)
            safe = codex_bridge.ensure_within_root(root / "repo-t1", root)
            self.assertEqual(safe, (root / "repo-t1").resolve())


class WorktreeAndLifecycleTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = codex_bridge.main(argv)
        raw = buf.getvalue().strip()
        return rc, json.loads(raw)

    def _fake_codex_factory(self, side_effect_fn=None):
        real_run_cmd = codex_bridge.run_cmd

        def fake_run_cmd(cmd: list[str], *, cwd=None, timeout=None):
            if cmd and cmd[0] == "codex":
                if side_effect_fn is not None:
                    side_effect_fn(cmd, Path(cwd) if cwd else None)
                is_resume = len(cmd) >= 3 and cmd[1] == "exec" and cmd[2] == "resume"
                sid = cmd[-2] if is_resume else "sess-unit-12345"
                usage = (
                    {"input_tokens": 15000, "cached_input_tokens": 13500, "output_tokens": 120, "reasoning_output_tokens": 0}
                    if is_resume
                    else {"input_tokens": 10000, "cached_input_tokens": 5000, "output_tokens": 80, "reasoning_output_tokens": 0}
                )
                stdout = "\n".join(
                    [
                        json.dumps({"type": "thread.started", "thread_id": sid}),
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "已完成"}}),
                        json.dumps({"type": "turn.completed", "usage": usage}),
                    ]
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
            return real_run_cmd(cmd, cwd=cwd, timeout=timeout)

        return fake_run_cmd

    def test_full_plan_to_code_inspect_merge_and_tribody_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "demo-repo"
            state_dir = tmp_path / "state"
            wt_root = tmp_path / "_worktrees"
            tribody_dir = tmp_path / "TriBody"
            inbox_dir = tribody_dir / "data" / "inbox"
            inbox_dir.mkdir(parents=True, exist_ok=True)
            _init_git_repo(repo)

            recorded_cmds: list[tuple[list[str], str]] = []

            def on_codex(cmd: list[str], cwd: Path | None) -> None:
                recorded_cmds.append((list(cmd), str(cwd)))
                # 在第二轮（resume code 模式）向 worktree 写入真实代码并提交
                if len(cmd) >= 3 and cmd[1] == "exec" and cmd[2] == "resume" and cwd is not None:
                    (cwd / "app.py").write_text("def add(a, b):\n    return a + b + 0\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
                    (cwd / "test_app.py").write_text(
                        "import unittest\nfrom app import add, mul\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(add(1, 2), 3)\n        self.assertEqual(mul(2, 3), 6)\n",
                        encoding="utf-8",
                    )

            with mock.patch.object(codex_bridge, "run_cmd", side_effect=self._fake_codex_factory(on_codex)):
                # 1. start --mode plan
                rc, res1 = self._run_cli(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--worktree-root",
                        str(wt_root),
                        "--tribody-dir",
                        str(tribody_dir),
                        "start",
                        "--repo",
                        str(repo),
                        "--task-id",
                        "T1",
                        "--mode",
                        "plan",
                        "--prompt",
                        "先规划乘法函数实现",
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["session_id"], "sess-unit-12345")
                self.assertEqual(res1["effort"], "high")
                self.assertTrue(Path(res1["worktree"]).is_dir())
                self.assertTrue(res1["tribody"]["emitted"])

                # 2. resume --mode code (plan -> code 同会话切换)
                rc, res2 = self._run_cli(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--tribody-dir",
                        str(tribody_dir),
                        "resume",
                        "--task-id",
                        "T1",
                        "--mode",
                        "code",
                        "--prompt",
                        "按计划实施代码",
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertEqual(res2["rounds"], 2)
                self.assertEqual(res2["session_id"], "sess-unit-12345")
                self.assertEqual(res2["mode"], "code")
                self.assertEqual(res2["effort"], "medium")
                # 验证 resume 保持了 model 与 --ignore-user-config，且工作目录通过 cwd 传入
                resume_cmd, resume_cwd = recorded_cmds[1]
                self.assertEqual(Path(resume_cwd).resolve(), Path(res1["worktree"]).resolve())
                self.assertIn("--ignore-user-config", resume_cmd)
                self.assertIn('sandbox_mode="workspace-write"', resume_cmd)

            # 验证 TriBody inbox 确实写出了合法事件 JSON（含启动前 running 脉冲与完成后 session/dispatch/task/tokens）
            inbox_files = sorted(inbox_dir.glob("codex-bridge-*.json"))
            self.assertEqual(len(inbox_files), 4)
            all_evs = [ev for f in inbox_files for ev in json.loads(f.read_text(encoding="utf-8"))]
            ev_types = {ev["type"] for ev in all_evs}
            self.assertTrue({"session", "dispatch", "task", "tokens"}.issubset(ev_types))
            self.assertTrue(any(ev.get("type") == "session" and ev.get("status") == "running" for ev in all_evs))

            # 3. inspect
            rc, insp = self._run_cli(["--state-dir", str(state_dir), "inspect", "--task-id", "T1"])
            self.assertEqual(rc, 0)
            self.assertEqual(insp["rounds"], 2)
            self.assertTrue(len(insp["git_status"]) >= 1)
            self.assertEqual(insp["cache_hit_pct"], 74.0)

            # 4. merge（未提交改动无 --auto-commit 应拦截）
            rc, err_dirty_wt = self._run_cli(["--state-dir", str(state_dir), "merge", "--task-id", "T1"])
            self.assertNotEqual(rc, 0)
            self.assertEqual(err_dirty_wt["error"], "worktree_dirty")

            # 5. merge（验证命令失败应拦截并保留 worktree）
            rc, err_verify = self._run_cli(
                [
                    "--state-dir",
                    str(state_dir),
                    "merge",
                    "--task-id",
                    "T1",
                    "--auto-commit",
                    "--verify-cmd",
                    f"{sys.executable} -c \"raise SystemExit(3)\"",
                ]
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(err_verify["error"], "verify_failed")
            self.assertTrue(Path(res1["worktree"]).is_dir())

            # 6. merge（通过单测并合并回主仓库，自动清理 worktree）
            rc, ok_merge = self._run_cli(
                [
                    "--state-dir",
                    str(state_dir),
                    "--tribody-dir",
                    str(tribody_dir),
                    "merge",
                    "--task-id",
                    "T1",
                    "--verify-cmd",
                    f"{sys.executable} -m unittest discover -s .",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(ok_merge["ok"])
            self.assertTrue(ok_merge["cleaned_worktree"])
            self.assertFalse(Path(res1["worktree"]).exists())
            self.assertTrue((repo / "test_app.py").is_file())

            # 7. list
            rc, listed = self._run_cli(["--state-dir", str(state_dir), "list"])
            self.assertEqual(rc, 0)
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["tasks"][0]["status"], "merged")
            self.assertEqual(listed["tasks"][0]["cache_hit_pct"], 74.0)

    def test_max_rounds_block_and_force_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            state_dir = tmp_path / "state"
            wt_root = tmp_path / "_worktrees"
            _init_git_repo(repo)

            with mock.patch.object(codex_bridge, "run_cmd", side_effect=self._fake_codex_factory()):
                rc, _ = self._run_cli(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--worktree-root",
                        str(wt_root),
                        "--tribody-dir",
                        str(tmp_path / "missing-tribody"),
                        "start",
                        "--repo",
                        str(repo),
                        "--task-id",
                        "T-MAX",
                        "--prompt",
                        "round 1",
                    ]
                )
                self.assertEqual(rc, 0)

                # rounds==1，设置 --max-rounds 1 应直接被拦截
                rc, blocked = self._run_cli(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--tribody-dir",
                        str(tmp_path / "missing-tribody"),
                        "resume",
                        "--task-id",
                        "T-MAX",
                        "--max-rounds",
                        "1",
                        "--prompt",
                        "should block",
                    ]
                )
                self.assertEqual(rc, 2)
                self.assertEqual(blocked["error"], "max_rounds_exceeded")

                # 加 --force 可放行
                rc, forced = self._run_cli(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--tribody-dir",
                        str(tmp_path / "missing-tribody"),
                        "resume",
                        "--task-id",
                        "T-MAX",
                        "--max-rounds",
                        "1",
                        "--force",
                        "--prompt",
                        "force proceed",
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertEqual(forced["rounds"], 2)

            # cleanup 清理测试 worktree
            rc, cleaned = self._run_cli(
                [
                    "--state-dir",
                    str(state_dir),
                    "--tribody-dir",
                    str(tmp_path / "missing-tribody"),
                    "cleanup",
                    "--task-id",
                    "T-MAX",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(cleaned["removed_worktree"])
            self.assertTrue(cleaned["deleted_branch"])

    def test_merge_conflict_abort_and_dirty_main_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            state_dir = tmp_path / "state"
            wt_root = tmp_path / "_worktrees"
            _init_git_repo(repo)

            def on_codex(cmd: list[str], cwd: Path | None) -> None:
                if cwd is not None:
                    (cwd / "app.py").write_text("def add(a, b):\n    return a + b + 100\n", encoding="utf-8")
                    _git(cwd, "add", "app.py")
                    _git(cwd, "commit", "-m", "branch edit")

            with mock.patch.object(codex_bridge, "run_cmd", side_effect=self._fake_codex_factory(on_codex)):
                rc, res = self._run_cli(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--worktree-root",
                        str(wt_root),
                        "--tribody-dir",
                        str(tmp_path / "missing-tribody"),
                        "start",
                        "--repo",
                        str(repo),
                        "--task-id",
                        "T-CONF",
                        "--prompt",
                        "modify app",
                    ]
                )
                self.assertEqual(rc, 0)

            # 主仓库制造未提交改动 -> 阻止合并
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 200\n", encoding="utf-8")
            rc, dirty_main = self._run_cli(
                [
                    "--state-dir",
                    str(state_dir),
                    "--tribody-dir",
                    str(tmp_path / "missing-tribody"),
                    "merge",
                    "--task-id",
                    "T-CONF",
                ]
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(dirty_main["error"], "main_repo_dirty")

            # 主仓库提交冲突改动 -> 触发 merge conflict 并自动 merge --abort 保护主仓
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "main conflicting edit")
            rc, conflict = self._run_cli(
                [
                    "--state-dir",
                    str(state_dir),
                    "--tribody-dir",
                    str(tmp_path / "missing-tribody"),
                    "merge",
                    "--task-id",
                    "T-CONF",
                ]
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(conflict["error"], "merge_conflict")
            self.assertTrue(Path(res["worktree"]).is_dir())
            # 验证主仓库干净、没有残留 MERGE_HEAD
            self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

            # cleanup --force 清理
            rc, cleaned = self._run_cli(
                [
                    "--state-dir",
                    str(state_dir),
                    "--tribody-dir",
                    str(tmp_path / "missing-tribody"),
                    "cleanup",
                    "--task-id",
                    "T-CONF",
                    "--force",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(cleaned["status"], "cleaned")


if __name__ == "__main__":
    unittest.main()
