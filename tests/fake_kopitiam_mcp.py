"""假的 Kopitiam MCP（桥接模式的工具名和参数），端到端测试用。

把每次 tools/call 的参数追加写进第一个命令行参数指定的日志文件。
kopitiam_read 返回一条带附件路径（Windows 形式）的消息，附件路径取自环境变量 FAKE_ATTACHMENT_WIN。
"""
import json
import os
import sys

LOG = sys.argv[1]
CALLER = {"type": "object", "description": "由系统自动填写，调用时省略。"}
TOOLS = [
    {"name": "kopitiam_whoami", "description": "看看自己是谁，以及有多少条未读。",
     "inputSchema": {"type": "object", "properties": {"caller": CALLER}}},
    {"name": "kopitiam_read", "description": "读新消息（看过就标记已读）。",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}, "caller": CALLER}}},
    {"name": "kopitiam_send", "description": "发消息。files 是附件路径列表。",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string"}, "to": {"type": "array", "items": {"type": "string"}},
         "files": {"type": "array", "items": {"type": "string"}}, "text_file": {"type": "string"},
         "caller": CALLER}, "required": ["text"]}},
]


def result(text):
    return {"content": [{"type": "text", "text": text}]}


def call(name, args):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"tool": name, "args": args}, ensure_ascii=False) + "\n")
    caller = args.get("caller") or {}
    if name == "kopitiam_whoami":
        return result(f"你是 claude@{caller.get('project_name', '?')}（iid {caller.get('iid', '无')}），未读 1 条。")
    if name == "kopitiam_read":
        att = os.environ.get("FAKE_ATTACHMENT_WIN", "")
        return result(f"[1] codex@shop-web → 你：交接说明在附件里\n  附件：{att}")
    if name == "kopitiam_send":
        return result("已发送。")
    return {"isError": True, "content": [{"type": "text", "text": f"没有这个工具：{name}"}]}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if "id" not in msg:
            continue  # 通知不回
        method, params = msg.get("method"), msg.get("params") or {}
        if method == "initialize":
            res = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                   "capabilities": {"tools": {}}, "serverInfo": {"name": "fake-kopitiam", "version": "0"}}
        elif method == "tools/list":
            res = {"tools": TOOLS}
        elif method == "tools/call":
            res = call(params.get("name"), params.get("arguments") or {})
        elif method == "ping":
            res = {}
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                         "error": {"code": -32601, "message": "not found"}}) + "\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
