"""kopitiam-bridge 的单元测试：用临时目录模拟桥接目录和共享文件夹，不需要 Kopitiam。

运行：python3 -I -m unittest discover -s tests -v   （在仓库根目录）
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

# 轮询进程是故意放到后台常驻的，unittest 对此的 ResourceWarning 不用管
warnings.simplefilter("ignore", ResourceWarning)

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "plugins" / "kopitiam-bridge" / "scripts" / "bridge.py"

spec = importlib.util.spec_from_file_location("bridge", SCRIPT)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

WIN_BRIDGE = r"C:\Users\ExampleUser\.kopitiam\bridge"
WIN_PROJ = r"C:\Users\ExampleUser\Proj"


def wait_for(pred, timeout=6.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kb-test-")
        t = Path(self.tmp.name)
        self.bridge_dir = t / "win" / "bridge"
        self.proj_dir = t / "win" / "Proj"
        self.state = t / "state"
        self.outside = t / "env-only"
        for d in (self.bridge_dir, self.proj_dir, self.outside):
            d.mkdir(parents=True)
        (self.bridge_dir / "kopitiam.json").write_text(json.dumps(
            {"protocol": 1, "kopitiam_version": "test", "tool_prefix": "kopitiam_"}), encoding="utf-8")
        (self.bridge_dir / "instructions.md").write_text("用 kopitiam_read 看消息。", encoding="utf-8")
        # 假的 Claude Code 进程
        self.fake = subprocess.Popen(["sleep", "120"])
        self._env = os.environ.copy()
        os.environ["KOPITIAM_BRIDGE_MOUNTS"] = json.dumps([[WIN_BRIDGE, str(self.bridge_dir)],
                                                           [WIN_PROJ, str(self.proj_dir)]])
        os.environ["KOPITIAM_BRIDGE_STATE"] = str(self.state)
        os.environ["CLAUDE_PID"] = str(self.fake.pid)
        os.environ["CLAUDE_PROJECT_DIR"] = str(self.proj_dir)
        self.iid = bridge.current_instance()[0]

    def tearDown(self):
        self.fake.kill()
        self.fake.wait()
        # 轮询进程发现 Claude 退出后会自己收尾
        wait_for(lambda: not (self.state / self.iid).exists(), timeout=4)
        os.environ.clear()
        os.environ.update(self._env)
        self.tmp.cleanup()

    def start_session(self):
        out, code, err = bridge.hook_session_start(
            {"session_id": "sess-1", "transcript_path": str(self.proj_dir / "t.jsonl"), "cwd": str(self.proj_dir),
             "source": "startup"})
        self.assertEqual(code, 0)
        return json.loads(out)["hookSpecificOutput"]

    def session_file(self):
        return self.bridge_dir / "sessions" / f"{self.iid}.json"


class TestPaths(BridgeTestCase):
    def test_roundtrip(self):
        table = bridge.mounts()
        local = bridge.win_to_local(WIN_BRIDGE + r"\files\a b.txt", table)
        self.assertEqual(local, f"{self.bridge_dir}/files/a b.txt")
        self.assertEqual(bridge.local_to_win(local, table), WIN_BRIDGE + r"\files\a b.txt")
        self.assertEqual(bridge.win_to_local(r"c:/users/EXAMPLEUSER/Proj/x", table), f"{self.proj_dir}/x")
        self.assertEqual(bridge.win_to_local(WIN_PROJ, table), str(self.proj_dir))
        self.assertIsNone(bridge.win_to_local(r"C:\Users\ExampleUser\Project\x", table))
        self.assertIsNone(bridge.local_to_win("/nowhere/x", table))

    def test_proc_mounts_parsing(self):
        # 真实环境里的 sshfs 挂载也应该被认出来（没有挂载时这条跳过）
        real = [m for m in bridge.mounts() if not m[1].startswith(self.tmp.name)]
        for win, local in real:
            self.assertRegex(win, r"^[A-Z]:")
            self.assertTrue(local.startswith("/"))

    def test_find_bridge_version(self):
        b, _ = bridge.find_bridge()
        self.assertIsNotNone(b)
        self.assertEqual(b.win, WIN_BRIDGE)
        (self.bridge_dir / "kopitiam.json").write_text('{"protocol": 2}', encoding="utf-8")
        b, reason = bridge.find_bridge()
        self.assertIsNone(b)
        self.assertIn("2", reason)


class TestSession(BridgeTestCase):
    def test_session_start_registers(self):
        out = self.start_session()
        self.assertEqual(out["watchPaths"], [str(bridge.signal_path(self.iid))])
        self.assertIn("kopitiam_read", out["additionalContext"])
        self.assertTrue(wait_for(self.session_file().exists))
        s = json.loads(self.session_file().read_text(encoding="utf-8"))
        self.assertEqual(s["iid"], self.iid)
        self.assertEqual(s["session_id"], "sess-1")
        self.assertEqual(s["project_dir"], WIN_PROJ)
        self.assertEqual(s["project_name"], "Proj")
        self.assertTrue(s["wake_ready"])
        self.assertIsNone(s["busy"])
        self.assertTrue(wait_for(lambda: bridge.poller_running(self.iid)))

    def test_no_bridge_no_poller(self):
        (self.bridge_dir / "kopitiam.json").unlink()
        out = self.start_session()
        self.assertNotIn("additionalContext", out)
        time.sleep(1.5)
        self.assertFalse(bridge.poller_running(self.iid))

    def test_late_mount_writes_first_heartbeat_before_caller(self):
        meta = self.bridge_dir / "kopitiam.json"
        content = meta.read_text(encoding="utf-8")
        meta.unlink()
        self.start_session()
        meta.write_text(content, encoding="utf-8")
        self.assertFalse(self.session_file().exists())
        with patch.object(bridge, "ensure_poller") as poller:
            out, code, _ = bridge.hook_pre_tool({"tool_name": "mcp__computer__kopitiam_whoami",
                                                 "session_id": "sess-1"})
        self.assertEqual(code, 0)
        caller = json.loads(out)["hookSpecificOutput"]["updatedInput"]["caller"]
        self.assertEqual(caller["iid"], self.iid)
        self.assertEqual(json.loads(self.session_file().read_text())["iid"], self.iid)
        poller.assert_called_once()

        with patch.object(bridge, "ensure_poller"), patch.object(bridge, "ensure_heartbeat", side_effect=OSError):
            out, code, _ = bridge.hook_pre_tool({"tool_name": "mcp__computer__kopitiam_whoami"})
        self.assertEqual((out, code), ("", 2))

    def test_heartbeat_refreshes_and_exit_cleans_up(self):
        self.start_session()
        self.assertTrue(wait_for(self.session_file().exists))
        m1 = self.session_file().stat().st_mtime
        self.assertTrue(wait_for(lambda: self.session_file().stat().st_mtime > m1, timeout=8))
        self.fake.kill()
        self.fake.wait()
        self.assertTrue(wait_for(lambda: not self.session_file().exists(), timeout=4))
        self.assertTrue(wait_for(lambda: not (self.state / self.iid).exists(), timeout=4))

    def test_busy_and_user_prompt_events(self):
        self.start_session()
        self.assertTrue(wait_for(self.session_file().exists))
        bridge.hook_prompt({"prompt": "帮我看一下聊天室"})
        events = list((self.bridge_dir / "events").glob(f"{self.iid}-*.json"))
        self.assertEqual(len(events), 1)
        ev = json.loads(events[0].read_text(encoding="utf-8"))
        self.assertEqual(ev["type"], "user_prompt")
        self.assertTrue(wait_for(lambda: json.loads(self.session_file().read_text(encoding="utf-8"))["busy"] is True))
        # 唤醒提示不算用户发言
        bridge.hook_prompt({"prompt": "kopitiam：你有 1 条新消息，调用 kopitiam_read"})
        self.assertEqual(len(list((self.bridge_dir / "events").glob(f"{self.iid}-*.json"))), 1)
        bridge.hook_stop({})
        self.assertTrue(wait_for(lambda: json.loads(self.session_file().read_text(encoding="utf-8"))["busy"] is False))


class TestWake(BridgeTestCase):
    def write_wake(self, wid, text):
        d = self.bridge_dir / "wake" / self.iid
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{wid}.json.tmp"
        tmp.write_text(json.dumps({"protocol": 1, "id": wid, "text": text, "upto": 1, "name": "claude@Proj",
                                   "senders": ["codex@x"], "count": 1}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / f"{wid}.json")

    def test_relay_and_deliver_once(self):
        self.start_session()
        self.assertTrue(wait_for(self.session_file().exists))
        self.write_wake("1000-a", "kopitiam：你有 1 条新消息")
        self.write_wake("1001-b", "kopitiam：你有 2 条新消息")
        sig = bridge.signal_path(self.iid)
        got = wait_for(lambda: (json.loads(sig.read_text(encoding="utf-8") or "{}").get("id")))
        self.assertEqual(got, "1001-b")
        self.assertEqual(list((self.bridge_dir / "wake" / self.iid).glob("*.json")), [])
        data = {"file_path": str(sig), "event": "change"}
        out, code, err = bridge.hook_file_changed(data)
        self.assertEqual(code, 2)
        self.assertEqual(err, "kopitiam：你有 2 条新消息")
        self.assertEqual(bridge.hook_file_changed(data)[1], 0)  # 同一次只交一次
        self.assertEqual(bridge.hook_file_changed({"file_path": "/other/file", "event": "change"})[1], 0)
        taken = wait_for(lambda: set(json.loads(self.session_file().read_text(encoding="utf-8"))["wake_taken"])
                         >= {"1000-a", "1001-b"})
        self.assertTrue(taken)
        # 刚交付过唤醒：紧跟着的提交不算用户发言
        bridge.hook_prompt({"prompt": "<system-reminder>…</system-reminder>"})
        self.assertEqual(list((self.bridge_dir / "events").glob("*.json")) if (self.bridge_dir / "events").exists() else [], [])

    def test_bad_wake_file_dropped(self):
        self.start_session()
        d = self.bridge_dir / "wake" / self.iid
        d.mkdir(parents=True)
        (d / "1-x.json").write_text("{not json", encoding="utf-8")
        self.assertTrue(wait_for(lambda: not (d / "1-x.json").exists()))
        self.assertEqual(bridge.signal_path(self.iid).read_text(encoding="utf-8"), "")

    def test_failed_delivery_leaves_entire_batch_retryable(self):
        with patch.object(bridge, "ensure_poller"):
            self.start_session()
        shared, _ = bridge.find_bridge()
        self.write_wake("1000-a", "kopitiam：你有 1 条新消息")
        self.write_wake("1000-a-m1", "kopitiam：你有 1 条新消息，请再看一下")
        self.assertTrue(bridge.relay_wakes(self.iid, shared))
        data = {"file_path": str(bridge.signal_path(self.iid)), "event": "change"}
        self.assertEqual(bridge.read_json(bridge.signal_path(self.iid))["id"], "1000-a-m1")
        self.assertEqual(bridge.session_payload(self.iid, shared)["wake_taken"], [])
        with patch.object(bridge, "set_busy", side_effect=OSError):
            with self.assertRaises(OSError):
                bridge.hook_file_changed(data)
        self.assertEqual(bridge.session_payload(self.iid, shared)["wake_taken"], [])
        original_write = bridge.atomic_write

        def fail_receipt(path, text):
            if path.parent.name == "taken":
                raise OSError("write failed")
            original_write(path, text)

        with patch.object(bridge, "atomic_write", side_effect=fail_receipt):
            with self.assertRaises(OSError):
                bridge.hook_file_changed(data)
        payload = bridge.session_payload(self.iid, shared)
        self.assertEqual(payload["wake_taken"], [])
        self.assertIsNone(payload["busy"])
        self.assertEqual(bridge.hook_file_changed(data)[1], 2)
        self.assertEqual(bridge.session_payload(self.iid, shared)["wake_taken"], ["1000-a", "1000-a-m1"])
        self.assertEqual(bridge.hook_file_changed(data)[1], 0)


class TestPreTool(BridgeTestCase):
    def call(self, tool, args, **extra):
        data = {"tool_name": f"mcp__computer__kopitiam_{tool}", "tool_input": args, "session_id": "sess-1",
                "cwd": str(self.proj_dir), "transcript_path": extra.get("transcript_path")}
        out, code, _ = bridge.hook_pre_tool(data)
        self.assertEqual(code, 0)
        return json.loads(out)["hookSpecificOutput"]["updatedInput"] if out else None

    def test_caller_injected(self):
        self.start_session()
        a = self.call("whoami", {})
        self.assertEqual(a["caller"], {"v": 1, "iid": self.iid, "session_id": "sess-1",
                                       "project_dir": WIN_PROJ, "project_name": "Proj"})
        # 模型自己填的 caller 会被覆盖
        a = self.call("read", {"limit": 5, "caller": {"iid": "forged"}})
        self.assertEqual(a["caller"]["iid"], self.iid)
        self.assertEqual(a["limit"], 5)

    def test_other_tools_untouched(self):
        out, _, _ = bridge.hook_pre_tool({"tool_name": "mcp__computer__workspace_get_status", "tool_input": {}})
        self.assertEqual(out, "")

    def test_no_bridge_strips_caller(self):
        (self.bridge_dir / "kopitiam.json").unlink()
        a = self.call("whoami", {"caller": {"iid": "forged"}})
        self.assertNotIn("caller", a)
        self.assertIsNone(self.call("whoami", {}))

    def test_all_readable_attachments_are_staged(self):
        (self.proj_dir / "handoff.md").write_text("# 交接", encoding="utf-8")
        outside = self.outside / "log.txt"
        outside.write_text("日志", encoding="utf-8")
        a = self.call("send", {"text": "看附件", "to": ["codex@x"],
                               "files": ["handoff.md", str(outside), WIN_PROJ + r"\handoff.md"]})
        for path, content in zip(a["files"], ["# 交接", "日志", "# 交接"], strict=True):
            self.assertTrue(path.startswith(WIN_BRIDGE + r"\outbox" + "\\"))
            self.assertEqual(Path(bridge.win_to_local(path)).read_text(encoding="utf-8"), content)

    def test_unmapped_windows_attachment_blocks_send(self):
        out, code, _ = bridge.hook_pre_tool({"tool_name": "mcp__computer__kopitiam_send",
                                             "tool_input": {"text": "附件", "files": [r"D:\unshared\missing.txt"]}})
        self.assertEqual((out, code), ("", 2))

    def test_long_text_spilled(self):
        text = "长" * 2000  # 6000 字节
        a = self.call("send", {"text": text, "to": ["codex@x"]})
        self.assertEqual(a["text"], "")
        self.assertTrue(a["text_file"].startswith(WIN_BRIDGE + r"\outbox" + "\\"))
        self.assertEqual(Path(bridge.win_to_local(a["text_file"])).read_text(encoding="utf-8"), text)
        self.assertLess(len(json.dumps(a, ensure_ascii=False).encode("utf-8")), 4000)
        short = self.call("send", {"text": "短", "to": ["codex@x"]})
        self.assertEqual(short["text"], "短")
        self.assertNotIn("text_file", short)
        short = self.call("send", {"text": "短", "text_file": r"D:\ignore.txt"})
        self.assertNotIn("text_file", short)

    def test_export_copies_transcript(self):
        t = self.outside / "abc.jsonl"
        t.write_text('{"type":"user"}\n', encoding="utf-8")
        a = self.call("export_context", {"mode": "clean", "session_file": r"D:\ignore.jsonl"}, transcript_path=str(t))
        local = bridge.win_to_local(a["session_file"])
        self.assertEqual(local, f"{self.bridge_dir}/transcripts/{self.iid}/sess-1.jsonl")
        self.assertEqual(Path(local).read_text(encoding="utf-8"), '{"type":"user"}\n')


class TestPostTool(BridgeTestCase):
    def test_paths_rewritten(self):
        f = self.bridge_dir / "files"
        f.mkdir()
        (f / "000001_0_my report.md").write_text("x", encoding="utf-8")
        text = (f"[1] codex@x：报告好了\n  附件：{WIN_BRIDGE}\\files\\000001_0_my report.md （2 KB）\n"
                f"  旧附件：{WIN_BRIDGE}\\files\\gone.txt，已删除\n"
                f"  项目：{WIN_PROJ}。 不相干：C:\\Users\\ExampleUser\\Project\\x")
        resp = [{"type": "text", "text": text}]
        out, _, _ = bridge.hook_post_tool({"tool_name": "mcp__computer__kopitiam_read", "tool_response": resp})
        new = json.loads(out)["hookSpecificOutput"]["updatedMCPToolOutput"][0]["text"]
        self.assertIn(f"{self.bridge_dir}/files/000001_0_my report.md （2 KB）", new)
        self.assertIn(f"{self.bridge_dir}/files/gone.txt，已删除", new)
        self.assertIn(f"项目：{self.proj_dir}。", new)
        self.assertIn(r"C:\Users\ExampleUser\Project\x", new)

    def test_unchanged_output_no_rewrite(self):
        out, _, _ = bridge.hook_post_tool({"tool_name": "mcp__computer__kopitiam_who",
                                           "tool_response": [{"type": "text", "text": "claude@Proj（在线）"}]})
        self.assertEqual(out, "")


class TestHookEntry(BridgeTestCase):
    def test_bad_input_never_breaks(self):
        r = subprocess.run([sys.executable, "-I", str(SCRIPT), "hook", "pre-tool"], input="not json",
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        r = subprocess.run([sys.executable, "-I", str(SCRIPT), "hook", "unknown"], input="{}",
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
