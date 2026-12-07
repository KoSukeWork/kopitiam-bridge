"""端到端测试：起一个真实的 Claude Code（headless，stream-json），只加载 kopitiam-bridge 插件，
用 fake_kopitiam_mcp.py 冒充 Kopitiam，模拟的桥接目录放在临时目录里。会花一点点额度（默认 haiku）。

运行：python3 -I tests/e2e_claude.py [--model haiku] [--keep]
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "kopitiam-bridge"
FAKE = ROOT / "tests" / "fake_kopitiam_mcp.py"
WIN_BRIDGE = r"C:\Users\ExampleUser\.kopitiam\bridge"
WIN_PROJ = r"C:\Users\ExampleUser\E2E"

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""), flush=True)


def wait_session(sessions, pred, timeout=4.0):
    """异步 hook + 轮询进程最多晚 1 秒写心跳：等一会儿再判断。"""
    end, s = time.time() + timeout, {}
    while time.time() < end:
        try:
            s = json.loads(sessions[0].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            s = {}
        if pred(s):
            return s
        time.sleep(0.2)
    return s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="kb-e2e-"))
    bridge_dir, proj, state = tmp / "bridge", tmp / "E2E", tmp / "state"
    for d in (bridge_dir / "files", proj, state):
        d.mkdir(parents=True)
    (bridge_dir / "kopitiam.json").write_text(json.dumps({"protocol": 1, "tool_prefix": "kopitiam_"}), encoding="utf-8")
    (bridge_dir / "instructions.md").write_text(
        "本会话接入了 kopitiam 聊天室。收到「kopitiam：你有 N 条新消息」的提示时，照提示做。", encoding="utf-8")
    att_local = bridge_dir / "files" / "000001_0_handoff note.md"
    att_local.write_text("# 交接", encoding="utf-8")
    calls_log = tmp / "calls.jsonl"
    mcp_cfg = tmp / "mcp.json"
    mcp_cfg.write_text(json.dumps({"mcpServers": {"computer": {
        "type": "stdio", "command": sys.executable, "args": ["-I", str(FAKE), str(calls_log)]}}}), encoding="utf-8")

    env = os.environ.copy()
    env.pop("CLAUDE_PID", None)  # 让子会话用它自己的
    env["KOPITIAM_BRIDGE_MOUNTS"] = json.dumps([[WIN_BRIDGE, str(bridge_dir)], [WIN_PROJ, str(proj)]])
    env["KOPITIAM_BRIDGE_STATE"] = str(state)
    env["FAKE_ATTACHMENT_WIN"] = WIN_BRIDGE + r"\files\000001_0_handoff note.md"

    cmd = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--model", a.model, "--plugin-dir", str(PLUGIN), "--mcp-config", str(mcp_cfg), "--strict-mcp-config",
           "--allowedTools", "mcp__computer"]
    proc = subprocess.Popen(cmd, cwd=proj, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8")
    out_q: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [out_q.put(l) for l in proc.stdout], daemon=True).start()
    err_lines: list[str] = []
    threading.Thread(target=lambda: [err_lines.append(l) for l in proc.stderr], daemon=True).start()

    def send(text):
        proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
        proc.stdin.flush()

    def until_result(timeout):
        texts, end = [], time.time() + timeout
        while time.time() < end:
            try:
                line = out_q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "assistant":
                for c in ev.get("message", {}).get("content", []):
                    if c.get("type") == "text":
                        texts.append(c["text"])
            if ev.get("type") == "result":
                return ev, "\n".join(texts)
        return None, "\n".join(texts)

    try:
        # 1. 调用工具：caller 注入 + 结果路径改写
        send("依次调用 kopitiam_whoami 和 kopitiam_read 两个工具（不传任何参数），"
             "然后把 kopitiam_read 返回的原文一字不改地输出，不要加别的话。")
        res, text = until_result(180)
        check("第一轮完成", res is not None and not res.get("is_error"), (res or {}).get("subtype", "超时"))
        sessions = list((bridge_dir / "sessions").glob("*.json"))
        check("心跳文件已登记", len(sessions) == 1, str([p.name for p in sessions]))
        iid = sessions[0].stem if sessions else None
        calls = [json.loads(l) for l in calls_log.read_text(encoding="utf-8").splitlines()] if calls_log.exists() else []
        whoami = [c for c in calls if c["tool"] == "kopitiam_whoami"]
        check("whoami 收到 caller", bool(whoami) and whoami[0]["args"].get("caller", {}).get("iid") == iid,
              json.dumps(whoami[0]["args"], ensure_ascii=False) if whoami else "没调用")
        if whoami:
            c = whoami[0]["args"]["caller"]
            check("caller.project_dir 是 Windows 路径", c.get("project_dir") == WIN_PROJ, str(c.get("project_dir")))
        check("结果里的 Windows 路径改成了环境路径", str(att_local) in text and "C:\\Users" not in text, text[:300])

        s = wait_session(sessions, lambda s: s.get("busy") is False) if sessions else {}
        check("一轮结束后 busy 为 false", s.get("busy") is False, str(s.get("busy")))
        check("wake_ready 为 true", s.get("wake_ready") is True)

        # 2. 用户发言事件
        ev = list((bridge_dir / "events").glob("*.json")) if (bridge_dir / "events").exists() else []
        check("用户输入写了 user_prompt 事件", len(ev) >= 1, str(len(ev)))

        # 3. 唤醒：会话闲着，写一个唤醒文件，它应该自己开始一轮
        if iid:
            wd = bridge_dir / "wake" / iid
            wd.mkdir(parents=True, exist_ok=True)
            tmpf = wd / ".9000-wake.json.tmp"
            tmpf.write_text(json.dumps({"protocol": 1, "id": "9000-wake", "count": 1, "upto": 1,
                                        "text": "kopitiam：你有 1 条新消息。这是测试：请只回复 WOKE-OK 这几个字母。",
                                        "name": "claude@E2E", "senders": ["codex@shop-web"]},
                                       ensure_ascii=False), encoding="utf-8")
            os.replace(tmpf, wd / "9000-wake.json")
            res2, text2 = until_result(120)
            check("空闲会话被唤醒并开始新的一轮", res2 is not None and "WOKE-OK" in text2, text2[:200] or "超时")
            s = wait_session(sessions, lambda s: "9000-wake" in s.get("wake_taken", []))
            check("wake_taken 记下了这次唤醒", "9000-wake" in s.get("wake_taken", []), str(s.get("wake_taken")))
            s = wait_session(sessions, lambda s: s.get("busy") is False)
            check("唤醒那一轮结束后 busy 为 false", s.get("busy") is False, str(s.get("busy")))
            ev2 = list((bridge_dir / "events").glob("*.json"))
            check("唤醒不算用户发言", len(ev2) == len(ev), f"{len(ev)} -> {len(ev2)}")

        # 4. 退出后撤销登记
        proc.stdin.close()
        proc.wait(timeout=60)
        gone = False
        for _ in range(40):
            if not any((bridge_dir / "sessions").glob("*.json")):
                gone = True
                break
            time.sleep(0.25)
        check("会话结束后心跳文件被删除", gone)
    finally:
        if proc.poll() is None:
            proc.kill()
        log = state / "bridge.log"
        if log.exists():
            print("---- bridge.log ----\n" + log.read_text(encoding="utf-8")[-3000:])
        if err_lines:
            print("---- claude stderr ----\n" + "".join(err_lines)[-2000:])
        if a.keep:
            print(f"保留临时目录：{tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
