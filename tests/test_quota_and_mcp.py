#!/usr/bin/env python3
"""三池额度采集与 MCP App 服务端集成测试（纯标准库 unittest）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE_DIR))

import codex_bridge  # noqa: E402
import quota_monitor  # noqa: E402
import workspace_context_monitor as workspace  # noqa: E402


def _write_codex_session_jsonl(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(item, ensure_ascii=False) for item in lines) + "\n"
    path.write_text(text, encoding="utf-8")


class WorkspaceContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.projects = self.root / "projects"
        self.brain = self.root / "brain"

    def collect(self):
        return workspace.collect_workspace_context(self.projects, self.brain, self.root)

    def test_empty_and_malformed(self):
        self.projects.mkdir()
        self.assertEqual(self.collect()["environment"]["projects"], [])
        self.assertIsNone(self.collect()["context_health"]["estimated_tokens"])
        config = self.root / "antigravity/mcp_config.json"
        config.parent.mkdir()
        config.write_text("invalid", encoding="utf-8")
        self.assertEqual(self.collect()["connectors"]["items"], [])

    def test_projects_order_rules_and_timeout(self):
        for i in range(7):
            git = self.projects / str(i) / ".git"
            git.mkdir(parents=True)
            (git / "HEAD").write_text("ref: refs/heads/dev/test\n")
            (git / "index").touch()
            os.utime(git / "index", (2000000000 + i,) * 2)
        (self.projects / "6/AGENTS.md").touch()
        (self.projects / "6/docs").mkdir()
        (self.projects / "6/docs/STATUS.md").touch()
        logs = self.projects / "demo-remote/logs"
        logs.mkdir(parents=True)
        (logs.parent / "PLAN.md").touch()
        (logs / "app.log").touch()
        with mock.patch.object(workspace.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=b" M file\n?? new\n")) as run:
            with mock.patch.dict(os.environ, {"TRIBODY_REMOTE_DIR": ""}, clear=False):
                env_disabled = self.collect()["environment"]
            self.assertEqual(
                env_disabled["remote_control"],
                {"enabled": False, "name": None, "has_plan": False, "latest_log_at": None},
            )
            with mock.patch.dict(os.environ, {"TRIBODY_REMOTE_DIR": "demo-remote"}, clear=False):
                env = self.collect()["environment"]
            self.assertEqual(run.call_count, 12)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)
            self.assertEqual(run.call_args.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual([p["name"] for p in env["projects"]], list("654321"))
        first = env["projects"][0]
        self.assertEqual(first["branch"], "dev/test")
        self.assertEqual(first["dirty_count"], 2)
        self.assertTrue(first["has_auto_rules"] and first["has_status_memory"])
        self.assertTrue(env["remote_control"]["enabled"])
        self.assertEqual(env["remote_control"]["name"], "demo-remote")
        self.assertTrue(env["remote_control"]["has_plan"] and env["remote_control"]["latest_log_at"])
        with mock.patch.object(workspace.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertIsNone(self.collect()["environment"]["projects"][0]["dirty_count"])

    def test_sessions_and_thresholds(self):
        for i in range(4):
            path = self.brain / str(i) / ".system_generated/logs/transcript.jsonl"
            _write_codex_session_jsonl(path, [{"text": "hello"}])
            os.utime(path, (10000 + i,) * 2)
        for length, level in [(4, "healthy"), (500000, "warn"), (660000, "compact_now"), (720000, "compact_now")]:
            _write_codex_session_jsonl(path, [{"content": "a" * length}, {"type": "tool_call", "toolName": "x"}])
            h = self.collect()["context_health"]
            self.assertEqual([s["conversation_id"] for s in h["recent_sessions"]], ["3", "2", "1", "0"])
            self.assertEqual((h["line_count"], h["tool_calls"]), (2, 1))
            self.assertEqual(h["level"], level)
            self.assertTrue(h["is_estimate"])
            self.assertEqual(h["compact_threshold_tokens"], 180000)
            self.assertEqual(h["transcript_bytes"], path.stat().st_size)
        self.assertGreater(h["usage_pct"], 100)

        # 验证真实 PLANNER_RESPONSE 用量与 CHECKPOINT（/compact）归零及压缩次数统计
        _write_codex_session_jsonl(path, [
            {"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 180000, "output_tokens": 1200},
            {"type": "CHECKPOINT", "input_tokens": 188000, "cache_read_tokens": 0, "output_tokens": 4000},
            {"type": "PLANNER_RESPONSE", "input_tokens": 6000, "cache_read_tokens": 22000, "output_tokens": 1000},
        ])
        h_real = self.collect()["context_health"]
        self.assertFalse(h_real["is_estimate"])
        self.assertEqual(h_real["estimated_tokens"], 29000)
        self.assertEqual(h_real["compact_count"], 1)
        self.assertEqual(h_real["level"], "healthy")

        # 已压缩过且再次超过 180K 参考线时，明确提醒请勿再压缩、直接新开会话
        _write_codex_session_jsonl(path, [
            {"type": "CHECKPOINT", "input_tokens": 188000, "cache_read_tokens": 0, "output_tokens": 4000},
            {"type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 175000, "output_tokens": 1000},
        ])
        h_reopen = self.collect()["context_health"]
        self.assertEqual(h_reopen["compact_count"], 1)
        self.assertEqual(h_reopen["level"], "compact_now")
        self.assertIn("请勿再压缩", h_reopen["advice"])
        self.assertIn("新开会话", h_reopen["advice"])

        # 验证自动跟随：切回旧会话 1（仅更新 annotations/1.pbtxt 的 last_user_view_time，不改其 transcript）立即跟随到 1
        ann_dir = self.root / "antigravity" / "annotations"
        ann_dir.mkdir(parents=True, exist_ok=True)
        (ann_dir / "3.pbtxt").write_text('title:"会话3" last_user_view_time:{seconds:1797520000 nanos:0}', encoding="utf-8")
        (ann_dir / "1.pbtxt").write_text('title:"会话1" last_user_view_time:{seconds:1797520999 nanos:500000000}', encoding="utf-8")
        h_follow = workspace.collect_context_health(brain_root=self.brain, gemini_root=self.root)
        self.assertEqual(h_follow["conversation_id"], "1")
        self.assertEqual(h_follow["recent_sessions"][0]["conversation_id"], "1")

        # 验证同毫秒并列切换（模拟 Antigravity 离开会话 1 进入会话 2 时两者写入同一毫秒 view_time）：
        # 即便旧会话 1 的 mtime 略新或 transcript 较新，也能通过状态差分排除旧会话 1，立即跟上新会话 2！
        (ann_dir / "2.pbtxt").write_text('title:"会话2" last_user_view_time:{seconds:1797521500 nanos:123000000}', encoding="utf-8")
        (ann_dir / "1.pbtxt").write_text('title:"会话1" last_user_view_time:{seconds:1797521500 nanos:123000000}', encoding="utf-8")
        os.utime(ann_dir / "2.pbtxt", (1797521500, 1797521500))
        os.utime(ann_dir / "1.pbtxt", (1797521501, 1797521501))
        h_tie = workspace.collect_context_health(brain_root=self.brain, gemini_root=self.root)
        self.assertEqual(h_tie["conversation_id"], "2")
        # 第二次心跳未再切换时，稳稳保持在 2，不乒乓跳回 1
        h_tie_stable = workspace.collect_context_health(brain_root=self.brain, gemini_root=self.root)
        self.assertEqual(h_tie_stable["conversation_id"], "2")

    def test_plugins_and_redaction(self):
        for relative in ("skills/a/SKILL.md", "plugins/p/skills/b/SKILL.md", "rules/r", "GEMINI.md"):
            path = self.root / "config" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        plugin = self.root / "config/plugins/p"
        (plugin / "plugin.json").write_text('{"name":"demo"}')
        (plugin / "mcp_config.json").write_text('{"mcpServers":{"broken":{}}}')
        config = self.root / "antigravity/mcp_config.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"mcpServers": {
            "local": {"command": sys.executable, "env": {"API_KEY": "NEVER_RETURN"}, "args": ["NEVER_RETURN"]},
            "web": {"serverUrl": "https://invalid/?token=NEVER_RETURN", "headers": {"Authorization": "NEVER_RETURN"}}
        }}))
        data = self.collect()
        self.assertNotIn("NEVER_RETURN", json.dumps(data))
        self.assertNotIn("API_KEY", json.dumps(data))
        self.assertEqual(data["context_health"]["customizations"],
                         {"skills_count": 2, "rules_count": 2, "plugins_count": 1})
        self.assertEqual({item["name"]: item["status"] for item in data["connectors"]["items"]},
                         {"local": "ready", "web": "configured", "broken": "missing_entry", "demo": "ready"})

    def test_session_meta_filtering_limit_and_graceful_fallback(self):
        agy_dir = self.root / "antigravity"
        agy_dir.mkdir(parents=True, exist_ok=True)
        db_path = agy_dir / "conversation_summaries.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                workspace_uris TEXT,
                project_id TEXT,
                parent_conversation_id TEXT,
                status TEXT,
                raw_summary BLOB
            )"""
        )

        # 17 个顶层会话（验证最多返回 15 条），其中包含项目路径与 outside-of-project 日常会话
        for i in range(17):
            cid = f"top-{i:02d}"
            path = self.brain / cid / ".system_generated/logs/transcript.jsonl"
            _write_codex_session_jsonl(path, [{"text": f"hello {i}"}, {"type": "tool_call", "toolName": "read"}])
            os.utime(path, (20000 + i * 10,) * 2)
            ws_uri = '["file:///workspace/demo-project"]' if i % 2 == 0 else ""
            pid = "proj-1" if i % 2 == 0 else "outside-of-project"
            status = "CASCADE_RUN_STATUS_RUNNING" if i == 16 else "CASCADE_RUN_STATUS_IDLE"
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cid,
                    f"中文会话标题 {i}",
                    "SECRET_PREVIEW_NEVER_READ",
                    ws_uri,
                    pid,
                    "",
                    status,
                    b"SECRET_RAW_SUMMARY_NEVER_READ",
                ),
            )

        # 一个更新时间更晚的子代理会话，必须被优先过滤掉
        sub_cid = "sub-latest"
        sub_path = self.brain / sub_cid / ".system_generated/logs/transcript.jsonl"
        _write_codex_session_jsonl(sub_path, [{"text": "subagent"}])
        os.utime(sub_path, (999999,) * 2)
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sub_cid,
                "子代理任务",
                "SECRET_SUB_PREVIEW",
                '["file:///workspace/demo-project"]',
                "proj-1",
                "top-16",
                "CASCADE_RUN_STATUS_RUNNING",
                b"SECRET_SUB_RAW",
            ),
        )
        conn.commit()
        conn.close()

        data = self.collect()
        serialized = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("SECRET_PREVIEW_NEVER_READ", serialized)
        self.assertNotIn("SECRET_RAW_SUMMARY_NEVER_READ", serialized)

        h = data["context_health"]
        recent = h["recent_sessions"]
        self.assertEqual(len(recent), 15)
        self.assertNotIn(sub_cid, [s["conversation_id"] for s in recent])
        self.assertEqual(h["conversation_id"], "top-16")
        self.assertEqual(h["title"], "中文会话标题 16")
        self.assertEqual(h["workspace"], "demo-project")
        self.assertTrue(h["is_running"])
        self.assertEqual(recent[1]["workspace"], "日常会话")
        self.assertFalse(recent[1]["is_running"])

        required_keys = {
            "conversation_id", "title", "workspace", "updated_at",
            "line_count", "tool_calls", "transcript_bytes",
            "estimated_tokens", "usage_pct", "level", "advice", "is_running",
        }
        for item in recent:
            self.assertTrue(required_keys.issubset(item.keys()))
            self.assertIsNotNone(item["estimated_tokens"])
            self.assertEqual(item["tool_calls"], 1)
            self.assertEqual(item["level"], "healthy")

        # 损坏的 DB 文件应优雅降级，不抛出异常
        db_path.write_text("not a sqlite database", encoding="utf-8")
        degraded = self.collect()["context_health"]
        self.assertEqual(len(degraded["recent_sessions"]), 15)
        self.assertEqual(degraded["conversation_id"], sub_cid)
        self.assertEqual(degraded["title"], "")

        # 缺失 DB 文件同样优雅降级
        db_path.unlink()
        missing_db = self.collect()["context_health"]
        self.assertEqual(len(missing_db["recent_sessions"]), 15)
        self.assertEqual(missing_db["title"], "")


class QuotaMonitorUnitTests(unittest.TestCase):
    def test_collect_codex_quota_nested_and_privacy_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sessions_dir = Path(tmp) / "sessions"
            secret_text = "SECRET_USER_PROMPT_SHOULD_NEVER_LEAK"
            old_file = sessions_dir / "2026" / "12" / "13" / "old.jsonl"
            new_file = sessions_dir / "2026" / "12" / "14" / "new.jsonl"

            _write_codex_session_jsonl(
                old_file,
                [
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-13T10:00:00Z",
                        "payload": {
                            "rate_limits": {
                                "primary": {"used_percent": 50.0, "window_minutes": 300, "resets_at": 1797200000},
                                "secondary": {"used_percent": 90.0, "window_minutes": 10080, "resets_at": 1797600000},
                                "plan_type": "plus",
                            }
                        },
                    }
                ],
            )
            _write_codex_session_jsonl(
                new_file,
                [
                    {"type": "user_message", "text": secret_text},
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-14T17:36:01.801Z",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "primary": {"used_percent": 1.0, "window_minutes": 300, "resets_at": 1797285623},
                                "secondary": {"used_percent": 73.0, "window_minutes": 10080, "resets_at": 1797653419},
                                "plan_type": "plus",
                            },
                        },
                    },
                ],
            )
            now = time.time()
            os.utime(old_file, (now - 100, now - 100))
            os.utime(new_file, (now, now))

            res = quota_monitor.collect_codex_quota(sessions_dir=sessions_dir)
            self.assertTrue(res["available"])
            self.assertEqual(res["five_hour"]["remaining_pct"], 99.0)
            self.assertEqual(res["five_hour"]["window_minutes"], 300)
            self.assertEqual(res["five_hour"]["resets_at"], "2026-12-14T22:00:23Z")
            self.assertEqual(res["weekly"]["remaining_pct"], 27.0)
            self.assertEqual(res["weekly"]["window_minutes"], 10080)
            self.assertEqual(res["weekly"]["resets_at"], "2026-12-19T04:10:19Z")
            self.assertEqual(res["effective_remaining_pct"], 27.0)
            self.assertEqual(res["tightest_window"], "7d")
            self.assertEqual(res["plan_type"], "plus")
            self.assertEqual(res["synced_at"], "2026-12-14T17:36:01Z")
            self.assertNotIn(secret_text, json.dumps(res, ensure_ascii=False))

    def test_collect_codex_quota_top_level_and_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-dir"
            res_missing = quota_monitor.collect_codex_quota(sessions_dir=missing)
            self.assertFalse(res_missing["available"])

            sdir = Path(tmp) / "sessions"
            top_file = sdir / "top.jsonl"
            _write_codex_session_jsonl(
                top_file,
                [
                    {
                        "timestamp": "2026-12-14T18:00:00Z",
                        "rate_limits": {
                            "primary": {"used_percent": 82.5, "window_minutes": 300, "resets_at": 1797285623},
                            "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": 1797653419},
                            "plan_type": "pro",
                        },
                    }
                ],
            )
            res = quota_monitor.collect_codex_quota(sessions_dir=sdir)
            self.assertTrue(res["available"])
            self.assertEqual(res["five_hour"]["remaining_pct"], 17.5)
            self.assertEqual(res["weekly"]["remaining_pct"], 80.0)
            self.assertEqual(res["effective_remaining_pct"], 17.5)
            self.assertEqual(res["tightest_window"], "5h")
            self.assertEqual(res["plan_type"], "pro")

    def test_collect_codex_quota_prefers_event_timestamp_over_touched_old_file_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "sessions"
            old_file = sdir / "2026" / "10" / "30" / "old.jsonl"
            new_file = sdir / "2026" / "12" / "17" / "new.jsonl"
            empty_bucket_file = sdir / "2026" / "12" / "17" / "premium_empty.jsonl"
            _write_codex_session_jsonl(
                old_file,
                [
                    {
                        "timestamp": "2026-11-27T20:19:26Z",
                        "rate_limits": {
                            "primary": {"used_percent": 52.0, "window_minutes": 300, "resets_at": 1795823739},
                            "secondary": {"used_percent": 8.0, "window_minutes": 10080, "resets_at": 1796410539},
                            "plan_type": "plus",
                        },
                    }
                ],
            )
            _write_codex_session_jsonl(
                new_file,
                [
                    {
                        "timestamp": "2026-12-17T10:25:51Z",
                        "rate_limits": {
                            "primary": {"used_percent": 31.0, "window_minutes": 300, "resets_at": 1797518666},
                            "secondary": {"used_percent": 61.0, "window_minutes": 10080, "resets_at": 1797967067},
                            "plan_type": "plus",
                        },
                    }
                ],
            )
            _write_codex_session_jsonl(
                empty_bucket_file,
                [
                    {
                        "timestamp": "2026-12-17T11:33:46Z",
                        "rate_limits": {
                            "limit_id": "premium",
                            "primary": None,
                            "secondary": None,
                            "plan_type": "plus",
                        },
                    }
                ],
            )
            # 模拟后台迁移将 10 月旧文件 mtime 刷得比 12 月新文件还晚
            now = time.time()
            os.utime(new_file, (now - 60, now - 60))
            os.utime(old_file, (now, now))
            os.utime(empty_bucket_file, (now + 5, now + 5))

            res = quota_monitor.collect_codex_quota(sessions_dir=sdir)
            self.assertTrue(res["available"])
            self.assertEqual(res["five_hour"]["remaining_pct"], 69.0)
            self.assertEqual(res["weekly"]["remaining_pct"], 39.0)
            self.assertEqual(res["synced_at"], "2026-12-17T10:25:51Z")

    def test_collect_codex_quota_live_app_server_and_fallback(self) -> None:
        rpc_result = {
            "ordinaryUsageAllowed": False,
            "accountId": "secret-account-id-should-not-leak",
            "rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1797518666},
                "secondary": {"usedPercent": 72, "windowDurationMins": 10080, "resetsAt": 1797967067},
                "planType": "plus",
                "rateLimitReachedType": "rate_limit_reached",
            },
        }
        parsed = quota_monitor._parse_app_server_rate_limits(rpc_result)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["source"], "codex_app_server")
        self.assertEqual(parsed["five_hour"]["remaining_pct"], 0.0)
        self.assertEqual(parsed["weekly"]["remaining_pct"], 28.0)
        self.assertEqual(parsed["effective_remaining_pct"], 0.0)
        self.assertEqual(parsed["tightest_window"], "5h")
        self.assertTrue(parsed["limit_reached"])
        self.assertNotIn("secret-account-id", json.dumps(parsed, ensure_ascii=False))

        # 实时接口不可用时自动降级到本地 sessions 兜底
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "sessions"
            _write_codex_session_jsonl(
                sdir / "latest.jsonl",
                [
                    {
                        "timestamp": "2026-12-17T10:25:51Z",
                        "rate_limits": {
                            "primary": {"used_percent": 25.0, "window_minutes": 300, "resets_at": 1797518666},
                            "secondary": {"used_percent": 40.0, "window_minutes": 10080, "resets_at": 1797967067},
                            "plan_type": "plus",
                        },
                    }
                ],
            )
            fake_err = quota_monitor._empty_pool("codex_app_server", "offline")
            with mock.patch("quota_monitor.collect_codex_quota_live", return_value=fake_err):
                res = quota_monitor.collect_codex_quota(sessions_dir=sdir, prefer_live=True)
            self.assertTrue(res["available"])
            self.assertEqual(res["source"], "codex_sessions")
            self.assertEqual(res["five_hour"]["remaining_pct"], 75.0)
            self.assertEqual(res["live_fallback_reason"], "offline")

    def test_collect_agy_quotas_parses_real_schema(self) -> None:
        fake_payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.5417,
                                    "reset_time": "2026-12-20T18:30:37Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.3637,
                                    "reset_time": "2026-12-14T20:49:59Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.88},
                                {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.95},
                            ],
                        },
                    ]
                },
            },
        }
        fake_proc = subprocess.CompletedProcess(
            args=["agy", "usage", "--json"],
            returncode=0,
            stdout=json.dumps(fake_payload),
            stderr="",
        )
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "agy.exe"
            fake_exe.write_text("", encoding="utf-8")
            with mock.patch("quota_monitor.subprocess.run", return_value=fake_proc):
                res = quota_monitor.collect_agy_quotas(agy_bin=fake_exe)

        self.assertTrue(res["ok"])
        self.assertEqual(res["gemini"]["five_hour"]["remaining_pct"], 36.4)
        self.assertEqual(res["gemini"]["weekly"]["remaining_pct"], 54.2)
        self.assertEqual(res["gemini"]["effective_remaining_pct"], 36.4)
        self.assertEqual(res["gemini"]["tightest_window"], "5h")
        self.assertEqual(res["claude"]["five_hour"]["remaining_pct"], 95.0)
        self.assertEqual(res["claude"]["weekly"]["remaining_pct"], 88.0)
        self.assertEqual(res["claude"]["effective_remaining_pct"], 88.0)
        self.assertEqual(res["claude"]["tightest_window"], "7d")

    def test_build_routing_advice_levels(self) -> None:
        ok_advice = quota_monitor.build_routing_advice(
            {
                "gemini": {"effective_remaining_pct": 80.0, "tightest_window": "5h"},
                "codex": {"effective_remaining_pct": 60.0, "tightest_window": "7d"},
                "claude": {"effective_remaining_pct": 90.0, "tightest_window": "7d"},
            }
        )
        self.assertEqual(ok_advice["level"], "ok")

        warn_advice = quota_monitor.build_routing_advice(
            {
                "gemini": {"effective_remaining_pct": 45.0, "tightest_window": "5h"},
                "codex": {"effective_remaining_pct": 27.0, "tightest_window": "7d"},
                "claude": {"effective_remaining_pct": 100.0, "tightest_window": "7d"},
            }
        )
        self.assertEqual(warn_advice["level"], "warn")
        self.assertIn("Codex Plus", warn_advice["summary"])

        crit_advice = quota_monitor.build_routing_advice(
            {
                "gemini": {"effective_remaining_pct": 12.0, "tightest_window": "5h"},
                "codex": {"effective_remaining_pct": 55.0, "tightest_window": "7d"},
                "claude": {"effective_remaining_pct": 10.0, "tightest_window": "7d"},
            }
        )
        self.assertEqual(crit_advice["level"], "critical")
        self.assertIn("/compact", crit_advice["summary"])
        self.assertIn("Claude", crit_advice["summary"])

    def test_live_activity_and_service_cache_and_cli_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir()
            (state_dir / "tasks.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "tasks": {
                            "demo-t1": {
                                "task_id": "demo-t1",
                                "status": "active",
                                "mode": "code",
                                "model": "gpt-6.3-astra",
                                "branch": "codex/demo-t1",
                                "rounds": 2,
                                "usage_total": {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 50},
                                "updated_at": "2026-12-14T18:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            gemini_home = root / ".gemini"
            agy_dir = gemini_home / "antigravity"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE conversation_summaries (status TEXT, killed INTEGER, last_modified_time TEXT)")
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.1234567+00:00")
            conn.execute("INSERT INTO conversation_summaries VALUES ('CASCADE_RUN_STATUS_RUNNING', 0, ?)", (now_str,))
            conn.execute("INSERT INTO conversation_summaries VALUES ('CASCADE_RUN_STATUS_RUNNING', 1, ?)", (now_str,))
            conn.execute("INSERT INTO conversation_summaries VALUES ('CASCADE_RUN_STATUS_IDLE', 0, ?)", (now_str,))
            conn.commit()
            conn.close()

            codex_sessions = root / ".codex" / "sessions"
            active_jsonl = codex_sessions / "active.jsonl"
            _write_codex_session_jsonl(
                active_jsonl,
                [
                    {
                        "timestamp": "2026-12-14T18:00:00Z",
                        "rate_limits": {
                            "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": 1797285623},
                            "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": 1797653419},
                            "plan_type": "plus",
                        },
                    }
                ],
            )

            activity = quota_monitor.collect_live_activity(
                state_dir,
                gemini_home=gemini_home,
                codex_sessions_dir=codex_sessions,
            )
            self.assertTrue(activity["hub_running"])
            self.assertTrue(activity["executor_running"])
            self.assertEqual(activity["antigravity_active_count"], 1)
            self.assertEqual(activity["codex_active_count"], 2)

            mock_agy = {
                "ok": True,
                "source": "agy",
                "collected_at": "2026-12-14T18:00:00Z",
                "gemini": {
                    "available": True,
                    "source": "agy",
                    "five_hour": {"remaining_pct": 60.0, "resets_at": None},
                    "weekly": {"remaining_pct": 70.0, "resets_at": None},
                    "effective_remaining_pct": 60.0,
                    "tightest_window": "5h",
                },
                "claude": {
                    "available": True,
                    "source": "agy",
                    "five_hour": {"remaining_pct": 100.0, "resets_at": None},
                    "weekly": {"remaining_pct": 100.0, "resets_at": None},
                    "effective_remaining_pct": 100.0,
                    "tightest_window": "7d",
                },
            }
            with mock.patch("quota_monitor.collect_agy_quotas", return_value=mock_agy) as agy_mock:
                svc = quota_monitor.QuotaMonitorService(
                    state_dir,
                    gemini_home=gemini_home,
                    codex_sessions_dir=codex_sessions,
                    agy_cache_ttl=45.0,
                )
                snap1 = svc.get_snapshot(force_quota_refresh=False)
                snap2 = svc.get_snapshot(force_quota_refresh=False)
                self.assertEqual(agy_mock.call_count, 1)
                # 模拟 TTL 过期：应立刻返回旧缓存并在后台异步刷新，绝不死锁或阻塞
                svc._agy_cache_monotonic -= 999.0
                snap_swr = svc.get_snapshot(force_quota_refresh=False)
                self.assertTrue(snap_swr["ok"])
                time.sleep(0.05)
                self.assertGreaterEqual(agy_mock.call_count, 2)
                snap3 = svc.get_snapshot(force_quota_refresh=True)
                self.assertGreaterEqual(agy_mock.call_count, 3)
                self.assertEqual(snap1["tasks"][0]["cache_hit_pct"], 90.0)
                self.assertEqual(snap3["pools"]["codex"]["effective_remaining_pct"], 80.0)

            with mock.patch("quota_monitor.QuotaMonitorService.get_snapshot", return_value=snap1):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = codex_bridge.main(["--state-dir", str(state_dir), "quota", "--force"])
                self.assertEqual(rc, 0)
                parsed = json.loads(buf.getvalue())
                self.assertTrue(parsed["ok"])
                self.assertIn("pools", parsed)

    def test_orbit_tasks_transfers_and_task_last_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir()
            worktree_dir = root / "wt-demo"
            worktree_dir.mkdir()
            edited_file = worktree_dir / "main.py"
            edited_file.write_text("print('hi')\n", encoding="utf-8")
            future_ts = datetime(2026, 12, 17, 12, 34, 56, tzinfo=timezone.utc).timestamp()
            os.utime(edited_file, (future_ts, future_ts))

            (state_dir / "tasks.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "tasks": {
                            "api-refactor": {
                                "task_id": "api-refactor",
                                "status": "active",
                                "mode": "code",
                                "model": "gpt-6.3-astra",
                                "session_id": "sess-dedup-001",
                                "repo_name": "demo-repo",
                                "worktree": str(worktree_dir),
                                "branch": "codex/api-refactor",
                                "rounds": 3,
                                "usage_total": {
                                    "input_tokens": 2000,
                                    "cached_input_tokens": 1820,
                                    "output_tokens": 120,
                                },
                                "updated_at": "2026-12-17T10:00:00Z",
                            },
                            "idle-plan": {
                                "task_id": "idle-plan",
                                "status": "merged",
                                "mode": "plan",
                                "model": "gpt-6.3-astra",
                                "rounds": 1,
                                "usage_total": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0},
                                "updated_at": "2026-12-16T08:00:00Z",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            gemini_home = root / ".gemini"
            agy_dir = gemini_home / "antigravity"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT,
                    preview TEXT,
                    workspace_uris TEXT,
                    project_id TEXT,
                    parent_conversation_id TEXT,
                    status TEXT,
                    killed INTEGER,
                    last_modified_time TEXT
                )"""
            )
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "conv-11112222",
                    "架构梳理与接口联调",
                    "SECRET_PREVIEW_MUST_NOT_LEAK",
                    '["file:///workspace/demo-project"]',
                    "proj-cb",
                    "",
                    "CASCADE_RUN_STATUS_RUNNING",
                    0,
                    now_str,
                ),
            )
            conn.commit()
            conn.close()

            codex_sessions = root / ".codex" / "sessions"
            # 同 session_id 的 jsonl 应与 bridge 任务去重；另一个独立会话保留
            _write_codex_session_jsonl(codex_sessions / "rollout-sess-dedup-001.jsonl", [{"type": "event_msg"}])
            _write_codex_session_jsonl(codex_sessions / "rollout-standalone-999.jsonl", [{"type": "event_msg"}])

            activity = quota_monitor.collect_live_activity(
                state_dir,
                gemini_home=gemini_home,
                codex_sessions_dir=codex_sessions,
            )
            self.assertNotIn("SECRET_PREVIEW_MUST_NOT_LEAK", json.dumps(activity, ensure_ascii=False))
            self.assertEqual(len(activity["orbit_tasks"]["gemini"]), 1)
            self.assertEqual(activity["orbit_tasks"]["gemini"][0]["name"], "架构梳理与接口联调")
            self.assertEqual(activity["orbit_tasks"]["gemini"][0]["workspace"], "demo-project")

            codex_dots = activity["orbit_tasks"]["codex"]
            # 1 个 bridge active 任务 + 1 个独立会话（重复的 sess-dedup-001 已去重）
            self.assertEqual(len(codex_dots), 2)
            self.assertEqual(codex_dots[0]["task_id"], "api-refactor")
            self.assertEqual(codex_dots[0]["cache_hit_pct"], 91.0)
            self.assertEqual(codex_dots[1]["source"], "codex_session")

            transfers = activity["transfers"]
            self.assertEqual(len(transfers), 1)
            self.assertEqual(transfers[0]["from"], "gemini")
            self.assertEqual(transfers[0]["to"], "codex")
            self.assertEqual(transfers[0]["count"], 1)

            tasks = quota_monitor._summarize_tasks(state_dir)
            by_id = {t["task_id"]: t for t in tasks}
            self.assertTrue(by_id["api-refactor"]["has_usage"])
            self.assertEqual(by_id["api-refactor"]["cache_hit_pct"], 91.0)
            self.assertEqual(by_id["api-refactor"]["last_modified_at"], "2026-12-17T12:34:56Z")
            self.assertFalse(by_id["idle-plan"]["has_usage"])
            self.assertEqual(by_id["idle-plan"]["last_modified_at"], "2026-12-16T08:00:00Z")

    def test_concurrent_antigravity_projects_claude_routing_and_heartbeat_activity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir()
            gemini_home = root / ".gemini"
            agy_dir = gemini_home / "antigravity"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT,
                    workspace_uris TEXT,
                    project_id TEXT,
                    parent_conversation_id TEXT,
                    agent_name TEXT,
                    status TEXT,
                    not_fully_idle INTEGER,
                    killed INTEGER,
                    last_modified_time TEXT
                )"""
            )
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
            old_db_str = "2026-12-17 00:00:00+00:00"
            # 1) Gemini 并发项目 A（DB 时间较旧，但 transcript 刚写入，不应被 5 分钟窗口误杀）
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("conv-proj-a", "项目 A 开发", '["file:///workspace/proj-a"]', "pa", "", "", "CASCADE_RUN_STATUS_RUNNING", 1, 0, old_db_str),
            )
            # 2) Gemini 并发项目 B（主会话等待子代理，not_fully_idle=1）
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("conv-proj-b", "项目 B 联调", '["file:///workspace/proj-b"]', "pb", "", "", "CASCADE_RUN_STATUS_IDLE", 1, 0, now_str),
            )
            # 3) 项目 B 下的无标题子代理（应使用 agent_name 拼接显示名）
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("conv-sub-b", "", '["file:///workspace/proj-b"]', "pb", "conv-proj-b", "browser", "CASCADE_RUN_STATUS_RUNNING", 1, 0, now_str),
            )
            # 4) Claude 模型会话（应分流到 claude 轨道并点亮 advisor_running）
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("conv-claude-c", "视觉审美走查", '["file:///workspace/proj-c"]', "pc", "", "", "CASCADE_RUN_STATUS_RUNNING", 1, 0, now_str),
            )
            conn.commit()
            conn.close()

            brain = agy_dir / "brain"
            _write_codex_session_jsonl(
                brain / "conv-proj-a" / ".system_generated/logs/transcript.jsonl",
                [{"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 1000}],
            )
            _write_codex_session_jsonl(
                brain / "conv-claude-c" / ".system_generated/logs/transcript.jsonl",
                [{"type": "PLANNER_RESPONSE", "model": "claude-sonnet-4-6", "input_tokens": 800}],
            )

            svc = quota_monitor.QuotaMonitorService(
                state_dir,
                gemini_home=gemini_home,
                codex_sessions_dir=root / "no-codex",
            )
            hb = svc.get_context_health()
            self.assertTrue(hb["ok"])
            self.assertIn("activity", hb)
            act = hb["activity"]
            self.assertTrue(act["hub_running"])
            self.assertTrue(act["advisor_running"])
            self.assertEqual(act["antigravity_active_count"], 4)
            gemini_names = [t["name"] for t in act["orbit_tasks"]["gemini"]]
            self.assertEqual(len(gemini_names), 3)
            self.assertIn("项目 A 开发", gemini_names)
            self.assertIn("项目 B 联调", gemini_names)
            self.assertIn("proj-b · browser", gemini_names)
            claude_tasks = act["orbit_tasks"]["claude"]
            self.assertEqual(len(claude_tasks), 1)
            self.assertEqual(claude_tasks[0]["name"], "视觉审美走查")
            self.assertEqual(claude_tasks[0]["pool"], "claude")

    def test_dehosted_defaults_and_env_overrides(self) -> None:
        if os.name == "nt":
            expected_base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            self.assertEqual(
                quota_monitor.DEFAULT_AGY_BIN,
                str(expected_base / "agy" / "bin" / "agy.exe"),
            )
            self.assertEqual(
                quota_monitor.DEFAULT_CODEX_BIN,
                str(expected_base / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.EXE"),
            )
        else:
            self.assertEqual(quota_monitor.DEFAULT_AGY_BIN, "agy")
            self.assertEqual(quota_monitor.DEFAULT_CODEX_BIN, "codex")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "custom-state"
            state_dir.mkdir(parents=True)
            (state_dir / "tasks.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "tasks": {
                            "env-t1": {
                                "task_id": "env-t1",
                                "status": "active",
                                "mode": "code",
                                "model": "gpt-6.3-astra",
                                "rounds": 1,
                                "usage_total": {"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 10},
                                "updated_at": "2026-12-17T10:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            gemini_home = root / "custom-gemini"
            agy_dir = gemini_home / "antigravity"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE conversation_summaries (status TEXT, killed INTEGER, last_modified_time TEXT)")
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
            conn.execute("INSERT INTO conversation_summaries VALUES ('CASCADE_RUN_STATUS_RUNNING', 0, ?)", (now_str,))
            conn.commit()
            conn.close()

            with mock.patch.dict(
                os.environ,
                {
                    "TRIBODY_GEMINI_ROOT": str(gemini_home),
                    "CODEX_BRIDGE_STATE_DIR": str(state_dir),
                },
                clear=False,
            ):
                activity = quota_monitor.collect_live_activity(
                    state_dir,
                    codex_sessions_dir=root / "no-sessions",
                )
                self.assertEqual(activity["antigravity_active_count"], 1)

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = codex_bridge.main(["list"])
                self.assertEqual(rc, 0)
                listed = json.loads(buf.getvalue())
                self.assertEqual(listed["count"], 1)
                self.assertEqual(listed["tasks"][0]["task_id"], "env-t1")


class McpStdioIntegrationTests(unittest.TestCase):
    def _rpc(self, proc: subprocess.Popen[bytes], payload: dict) -> dict:
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        assert proc.stdin is not None
        assert proc.stdout is not None
        proc.stdin.write(line)
        proc.stdin.flush()
        resp_raw = proc.stdout.readline()
        self.assertTrue(resp_raw, "MCP 服务端未返回响应")
        return json.loads(resp_raw.decode("utf-8"))

    def test_real_mcp_stdio_handshake_tools_resources_and_calls(self) -> None:
        server_script = BRIDGE_DIR / "mcp_app_server.py"
        html_file = BRIDGE_DIR / "ui" / "monitor.html"
        self.assertTrue(server_script.is_file(), "mcp_app_server.py 缺失")
        self.assertTrue(html_file.is_file(), "ui/monitor.html 缺失")

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True)
            (state_dir / "tasks.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "tasks": {
                            "mcp-demo": {
                                "task_id": "mcp-demo",
                                "status": "active",
                                "mode": "plan",
                                "model": "gpt-6.3-astra",
                                "is_git": False,
                                "work_dir": tmp,
                                "rounds": 1,
                                "usage_total": {"input_tokens": 200, "cached_input_tokens": 150, "output_tokens": 20},
                                "updated_at": "2026-12-14T18:30:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["CODEX_BRIDGE_STATE_DIR"] = str(state_dir)
            env["ORBIT_PROJECTS_ROOT"] = str(state_dir / "missing")
            env["ORBIT_BRAIN_ROOT"] = str(state_dir / "brain")
            env["ORBIT_GEMINI_ROOT"] = str(state_dir / "gemini")
            env["ORBIT_DISABLE_WARMUP"] = "1"
            config = state_dir / "gemini/antigravity/mcp_config.json"
            config.parent.mkdir(parents=True)
            config.write_text('{"mcpServers":{"demo":{"env":{"TOKEN":"PRIVATE_FIXTURE"}}}}')

            proc = subprocess.Popen(
                [sys.executable, "-u", str(server_script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                # 1. initialize
                init_resp = self._rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "unittest", "version": "1.0"},
                        },
                    },
                )
                self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
                self.assertIn("tools", init_resp["result"]["capabilities"])
                self.assertIn("resources", init_resp["result"]["capabilities"])
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "antigravity-orbit")

                # 2. notifications/initialized (无 id，必须静默忽略)
                assert proc.stdin is not None
                proc.stdin.write(
                    (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8")
                )
                proc.stdin.flush()

                # 3. ping (id=2 应紧随其后，证明 notification 没有多余回包)
                ping_resp = self._rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
                self.assertEqual(ping_resp["id"], 2)
                self.assertEqual(ping_resp["result"], {})

                # 4. tools/list
                tools_resp = self._rpc(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
                self.assertEqual(
                    set(tools.keys()),
                    {"open_monitor", "get_snapshot", "get_context_health", "inspect_task", "cleanup_task"},
                )
                open_meta = tools["open_monitor"]["_meta"]
                self.assertEqual(open_meta["ui"]["resourceUri"], "ui://antigravity-orbit/monitor.html")
                entrypoints = open_meta["com.google.antigravity/ui"]["entrypoints"]
                self.assertEqual(
                    entrypoints,
                    [
                        {"type": "aux_pane", "title": "三池监工台"},
                        {"type": "global", "title": "三池监工台"},
                    ],
                )
                for app_tool in ("get_snapshot", "get_context_health", "inspect_task", "cleanup_task"):
                    self.assertEqual(tools[app_tool]["_meta"]["ui"]["visibility"], ["app"])

                # 5. resources/list
                res_list = self._rpc(proc, {"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
                resources = res_list["result"]["resources"]
                self.assertEqual(len(resources), 1)
                self.assertEqual(resources[0]["uri"], "ui://antigravity-orbit/monitor.html")
                self.assertEqual(resources[0]["mimeType"], "text/html;profile=mcp-app")
                self.assertEqual(resources[0]["_meta"]["ui"]["prefersBorder"], False)

                # 6. resources/read
                res_read = self._rpc(
                    proc,
                    {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "ui://antigravity-orbit/monitor.html"}},
                )
                content0 = res_read["result"]["contents"][0]
                self.assertEqual(content0["mimeType"], "text/html;profile=mcp-app")
                html = content0["text"]
                self.assertIn("三池监工台", html)
                self.assertIn('id="inspector"', html)
                self.assertIn('id="orbit-tooltip"', html)
                self.assertIn("Prompt Cache", html)
                self.assertIn("task-metrics", html)
                self.assertNotRegex(html, r"<script[^>]+src=")
                self.assertNotRegex(html, r"<link[^>]+href=")

                # 7. tools/call open_monitor
                open_call = self._rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "open_monitor", "arguments": {}},
                    },
                )
                self.assertIn("content", open_call["result"])
                sc_open = open_call["result"]["structuredContent"]
                self.assertNotIn("PRIVATE_FIXTURE", json.dumps(open_call))
                context = sc_open["workspace_context"]
                self.assertEqual(context["environment"]["projects"], [])
                self.assertEqual(context["connectors"]["items"][0]["status"], "missing_entry")
                self.assertIn("gemini", sc_open["pools"])
                self.assertIn("codex", sc_open["pools"])
                self.assertIn("claude", sc_open["pools"])
                self.assertIn("routing_advice", sc_open)

                # 8. tools/call get_snapshot (命中 45s 缓存，应毫秒级返回)
                snap_call = self._rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "get_snapshot", "arguments": {"force_quota_refresh": False}},
                    },
                )
                self.assertTrue(snap_call["result"]["structuredContent"]["ok"])
                self.assertEqual(snap_call["result"]["structuredContent"]["workspace_context"], context)
                self.assertNotIn("PRIVATE_FIXTURE", json.dumps(snap_call))

                # 8.5 tools/call get_context_health (超轻量实时上下文体检)
                ctx_resp = self._rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 75,
                        "method": "tools/call",
                        "params": {"name": "get_context_health", "arguments": {}},
                    },
                )
                self.assertTrue(ctx_resp["result"]["structuredContent"]["ok"])
                self.assertIn("context_health", ctx_resp["result"]["structuredContent"])
                self.assertIn("activity", ctx_resp["result"]["structuredContent"])
                self.assertIn("orbit_tasks", ctx_resp["result"]["structuredContent"]["activity"])

                # 9. tools/call inspect_task
                inspect_call = self._rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {"name": "inspect_task", "arguments": {"task_id": "mcp-demo"}},
                    },
                )
                self.assertFalse(inspect_call["result"].get("isError", False))
                self.assertEqual(inspect_call["result"]["structuredContent"]["cache_hit_pct"], 75.0)

                inspect_missing = self._rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {"name": "inspect_task", "arguments": {"task_id": "missing-id"}},
                    },
                )
                self.assertTrue(inspect_missing["result"]["isError"])

                # 10. tools/call cleanup_task
                cleanup_call = self._rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": "cleanup_task", "arguments": {"task_id": "mcp-demo", "force": False}},
                    },
                )
                self.assertFalse(cleanup_call["result"].get("isError", False))
                self.assertTrue(cleanup_call["result"]["structuredContent"]["cleanup"]["ok"])
                self.assertEqual(cleanup_call["result"]["structuredContent"]["snapshot"]["tasks"][0]["status"], "cleaned")

                proc.stdin.close()
                rc = proc.wait(timeout=10)
                stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                self.assertEqual(rc, 0, f"stderr: {stderr_out}")
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
