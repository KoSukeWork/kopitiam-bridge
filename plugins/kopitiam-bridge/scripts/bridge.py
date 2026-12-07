#!/usr/bin/env python3
"""kopitiam-bridge：Claude Code 一侧的桥接实现（协议 v1，见仓库根目录的 PROTOCOL.md）。

由 hooks 调用：
    bridge.py hook <session-start|cwd-changed|pre-tool|post-tool|prompt|stop|file-changed>
        从 stdin 读 hook 输入 JSON，按 Claude Code hooks 的约定输出。
    bridge.py poller <iid> <pid> <starttime>
        轮询进程：每个 Claude Code 进程一个，由 SessionStart 启动。
    bridge.py status
        自检：打印挂载、桥接目录、当前会话和轮询进程的状态。

只用 Python 标准库。hook 里出任何意外都不能打断 Claude Code：记日志，退出码 0，不输出。

测试用环境变量：
    KOPITIAM_BRIDGE_MOUNTS  额外的路径映射，JSON：[["C:\\\\Windows\\\\路径", "/本地/路径"], ...]
    KOPITIAM_BRIDGE_STATE   本地状态目录（默认 ~/.local/state/kopitiam-bridge）
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

PROTOCOL = 1
DEFAULT_PREFIX = "kopitiam_"
SERVER = "computer"
WAKE_PREFIX = "kopitiam：你有 "

SPILL_BYTES = 3500          # Cage 对本机插件参数的上限是 4000 字节，留出余量
POLL_EVERY = 1.0            # 查 wake/ 的间隔（秒）
HEARTBEAT_EVERY = 5.0       # 心跳刷新间隔（秒）
RESCAN_EVERY = 10.0         # 重新找桥接目录的间隔（秒）
CLEANUP_EVERY = 600.0       # 清理 outbox/、transcripts/ 的间隔（秒）
OUTBOX_TTL = 24 * 3600      # outbox/、transcripts/ 里的东西留一天
RECEIVED_TTL = 30 * 86400   # 本地收到的附件和导出副本保留 30 天
TAKEN_KEEP = 20             # sessions 文件里 wake_taken 最多列几个
INSTRUCTIONS_MAX = 8 * 1024
LOG_MAX = 256 * 1024

NAME_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}\.json$")
WIN_ABS = re.compile(r"^[A-Za-z]:[\\/]")
# 结果里的路径到这些字符为止（路径里不会有）
HARD_STOP = re.compile(r"[\r\n\t\"'<>|`*?]")
TRAIL_PUNCT = ".,;:!?)]}，。；：！？）】」』、"


# ---------------------------------------------------------------- 基础设施

def state_root() -> Path:
    env = os.environ.get("KOPITIAM_BRIDGE_STATE")
    if env:
        return Path(env)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "kopitiam-bridge"


def log(msg: str) -> None:
    try:
        root = state_root()
        root.mkdir(parents=True, exist_ok=True)
        p = root / "bridge.log"
        if p.exists() and p.stat().st_size > LOG_MAX:
            os.replace(p, root / "bridge.log.1")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} [{os.getpid()}] {msg}\n")
    except OSError:
        pass


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_json(p: Path, retries: int = 1):
    """读 JSON；不存在返回 None；读到半截就等 200 ms 再试（协议 §2.6）。"""
    for i in range(retries + 1):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if i < retries:
                time.sleep(0.2)
                continue
            return None
        except (ValueError, OSError):
            if i < retries:
                time.sleep(0.2)
                continue
            return None
    return None


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def atomic_write(p: Path, text: str) -> None:
    """先写 .<名字>.<随机>.tmp 再改名（协议 §2.3）。
    sshfs 上改名覆盖可能不支持：失败就先删再改名（协议 §2.6 的容错就是为这个）。"""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    try:
        os.replace(tmp, p)
    except OSError:
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
        try:
            os.rename(tmp, p)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def safe_id(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(s))[:64] or "_"


# ---------------------------------------------------------------- 路径映射

def _unescape_mount(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def mounts() -> list[tuple[str, str]]:
    """[(Windows 根路径, 本地挂载点)]，按 Windows 路径从长到短排，便于最长前缀匹配。"""
    out: list[tuple[str, str]] = []
    extra = os.environ.get("KOPITIAM_BRIDGE_MOUNTS")
    if extra:
        try:
            for win, local in json.loads(extra):
                out.append((str(win).replace("/", "\\").rstrip("\\"), str(local).rstrip("/") or "/"))
        except (ValueError, TypeError):
            log("KOPITIAM_BRIDGE_MOUNTS 不是合法 JSON，忽略")
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3 or parts[2] != "fuse.sshfs":
                    continue
                src, mnt = _unescape_mount(parts[0]), _unescape_mount(parts[1])
                m = re.match(r"^[^:]*:([A-Za-z]):([/\\].*)?$", src)
                if not m:
                    continue
                rest = (m.group(2) or "").replace("/", "\\").rstrip("\\")
                out.append((f"{m.group(1).upper()}:{rest}", mnt.rstrip("/") or "/"))
    except OSError:
        pass
    out.sort(key=lambda t: len(t[0]), reverse=True)
    return out


def win_to_local(p: str, table: list[tuple[str, str]] | None = None) -> str | None:
    if not WIN_ABS.match(p or ""):
        return None
    q = p.replace("/", "\\")
    for win, local in table if table is not None else mounts():
        if q.lower() == win.lower():
            return local
        if q.lower().startswith(win.lower() + "\\"):
            rest = q[len(win) + 1:].replace("\\", "/")
            return f"{local}/{rest}" if local != "/" else f"/{rest}"
    return None


def local_to_win(p: str, table: list[tuple[str, str]] | None = None) -> str | None:
    if not p or not p.startswith("/"):
        return None
    q = os.path.normpath(p)
    for win, local in table if table is not None else mounts():
        if q == local:
            return win if len(win) > 2 else win + "\\"
        prefix = local if local.endswith("/") else local + "/"
        if q.startswith(prefix):
            return win + "\\" + q[len(prefix):].replace("/", "\\")
    return None


# ---------------------------------------------------------------- 桥接目录

class Bridge:
    def __init__(self, local: str, win: str, meta: dict):
        self.local = Path(local)
        self.win = win
        self.meta = meta
        self.prefix = str(meta.get("tool_prefix") or DEFAULT_PREFIX)

    def win_of(self, p: Path) -> str:
        rel = os.path.relpath(p, self.local)
        if not self.win:
            return f"bridge:{rel}"
        return self.win + "\\" + rel.replace("/", "\\")

    def instructions(self) -> str:
        try:
            text = (self.local / "instructions.md").read_text(encoding="utf-8")
        except OSError:
            return ""
        return text[:INSTRUCTIONS_MAX]


def _bridge_candidates(table):
    for win, local in table:
        wl = win.lower()
        if wl.endswith("\\.kopitiam\\bridge"):
            yield win, local
        elif wl.endswith("\\.kopitiam"):
            yield win + "\\bridge", local + "/bridge"
    for win, local in table:  # KOPITIAM_BRIDGE_DIR 改过位置：根目录里有 kopitiam.json 的挂载
        yield win, local


def find_bridge(table=None) -> tuple[Bridge | None, str]:
    """返回 (桥接目录, 找不到时的原因)。"""
    local = state_root() / "relay"
    meta_p = local / "kopitiam.json"
    try:
        if time.time() - meta_p.stat().st_mtime < 20:
            meta = read_json(meta_p, retries=0)
            if isinstance(meta, dict) and meta.get("protocol") == PROTOCOL:
                return Bridge(str(local), "", meta), ""
    except OSError:
        pass
    table = mounts() if table is None else table
    seen = set()
    reason = "没有找到共享的桥接目录"
    for win, local in _bridge_candidates(table):
        if local in seen:
            continue
        seen.add(local)
        meta_p = Path(local) / "kopitiam.json"
        if not meta_p.is_file():
            continue
        meta = read_json(meta_p)
        if not isinstance(meta, dict):
            reason = f"{meta_p} 读不出来"
            continue
        if meta.get("protocol") != PROTOCOL:
            reason = f"桥接协议版本 {meta.get('protocol')!r} 不受支持（这一侧是 {PROTOCOL}）"
            continue
        return Bridge(local, win, meta), ""
    return None, reason


# ---------------------------------------------------------------- 会话实例（iid）

def _proc_stat(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return raw[raw.rfind(")") + 2:].split()


def proc_start(pid: int) -> str | None:
    st = _proc_stat(pid)
    return st[19] if st and len(st) > 19 else None


def proc_alive(pid: int, start: str) -> bool:
    return proc_start(pid) == start


def claude_pid() -> int | None:
    v = os.environ.get("CLAUDE_PID", "")
    if v.isdigit():
        return int(v)
    pid = os.getppid()
    for _ in range(12):  # 老版本没有 CLAUDE_PID：往上找 claude 进程
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            return None
        if comm.startswith("claude"):
            return pid
        st = _proc_stat(pid)
        if not st:
            return None
        pid = int(st[1])
        if pid <= 1:
            return None
    return None


def boot_tag() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")[:6]
    except OSError:
        return "0"


def current_instance() -> tuple[str, int, str] | None:
    pid = claude_pid()
    if pid is None:
        return None
    start = proc_start(pid)
    if start is None:
        return None
    return f"c{pid}-{start}-{boot_tag()}", pid, start


def state_dir(iid: str) -> Path:
    return state_root() / iid


def signal_path(iid: str) -> Path:
    return state_dir(iid) / "wake.signal"


def set_busy(iid: str, busy: bool | None) -> dict:
    sd = state_dir(iid)
    state = {"busy": busy, "since": now_iso() if busy else None}
    atomic_write(sd / "busy.json", dumps(state))
    return state


def taken_ids(sd: Path) -> list[str]:
    try:
        entries = sorted((p for p in (sd / "taken").iterdir() if NAME_OK.fullmatch(p.name + ".json")),
                         key=lambda p: p.stat().st_mtime)
    except OSError:
        return []
    ids = {}
    for entry in entries[-TAKEN_KEEP:]:
        replaced = read_json(entry, retries=0)  # 旧版的空文件仍表示该编号已交付
        batch = [wid for wid in replaced if isinstance(wid, str)] if isinstance(replaced, list) else []
        for wid in [*batch, entry.name]:
            ids.pop(wid, None)
            ids[wid] = None
    return list(ids)[-TAKEN_KEEP:]


# ---------------------------------------------------------------- 轮询进程

def poller_running(iid: str) -> bool:
    lock = state_dir(iid) / "poller.lock"
    if not lock.exists():
        return False
    try:
        with open(lock, "a+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                return e.errno in (errno.EAGAIN, errno.EACCES)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def ensure_poller(iid: str, pid: int, start: str) -> None:
    if poller_running(iid):
        return
    subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(__file__), "poller", iid, str(pid), start],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True, env=os.environ.copy(),
    )


def session_payload(iid: str, bridge: Bridge) -> dict:
    sd = state_dir(iid)
    info = read_json(sd / "info.json", retries=0) or {}
    busy = read_json(sd / "busy.json", retries=0) or {}
    proj_local = info.get("project_dir_local") or ""
    return {
        "protocol": PROTOCOL,
        "iid": iid,
        "session_id": info.get("session_id"),
        "client": "claude-code",
        "client_version": info.get("client_version"),
        "project_dir": local_to_win(proj_local) if proj_local and bridge.win else None,
        "project_name": os.path.basename(proj_local.rstrip("/")) or "root",
        "started_at": info.get("started_at"),
        "heartbeat_at": None,  # 写之前填
        "wake_ready": bool(info.get("watch_registered_at")) and signal_path(iid).exists(),
        "busy": busy.get("busy"),
        "busy_since": busy.get("since"),
        "wake_taken": taken_ids(sd),
    }


def write_heartbeat(iid: str, bridge: Bridge, payload: dict) -> None:
    payload["heartbeat_at"] = now_iso()
    atomic_write(bridge.local / "sessions" / f"{iid}.json", dumps(payload))


def ensure_heartbeat(iid: str, bridge: Bridge) -> None:
    """在工具调用带上 caller 前，让主机先看到这个会话在线。"""
    path = bridge.local / "sessions" / f"{iid}.json"
    try:
        if time.time() - path.stat().st_mtime < 2 * HEARTBEAT_EVERY:
            current = read_json(path)
            if isinstance(current, dict) and current.get("protocol") == PROTOCOL and current.get("iid") == iid:
                return
    except FileNotFoundError:
        pass
    write_heartbeat(iid, bridge, session_payload(iid, bridge))


def relay_wakes(iid: str, bridge: Bridge) -> bool:
    """把 wake/<iid>/ 里的唤醒搬到本地信号文件（本地文件才能触发 FileChanged）。返回是否搬了。"""
    d = bridge.local / "wake" / iid
    try:
        names = sorted((n for n in os.listdir(d) if NAME_OK.fullmatch(n)), key=lambda name: name[:-5])
    except OSError:
        return False
    if not names:
        return False
    got = []
    for n in names:
        obj = read_json(d / n)
        if (isinstance(obj, dict) and obj.get("id") == n[:-5] and isinstance(obj.get("text"), str)
                and obj["text"] and obj.get("protocol", PROTOCOL) == PROTOCOL):
            got.append(obj)
        elif obj is not None:
            log(f"wake 文件格式不对，丢弃：{n}")
    if got:
        atomic_write(signal_path(iid), dumps(got[-1] | {"relayed_at": now_iso(),
                                                       "replaced_ids": [old["id"] for old in got[:-1]]}))
    for n in names:
        try:
            os.unlink(d / n)
        except OSError:
            pass
    return True


def cleanup_old(bridge: Bridge) -> None:
    now = time.time()
    folders = {"outbox": OUTBOX_TTL, "transcripts": OUTBOX_TTL}
    if not bridge.win:
        folders.update(files=RECEIVED_TTL, exports=RECEIVED_TTL, wake=OUTBOX_TTL)
    for sub, ttl in folders.items():
        try:
            entries = list((bridge.local / sub).iterdir())
        except OSError:
            continue
        for e in entries:
            try:
                if e.stat().st_mtime < now - ttl:
                    shutil.rmtree(e) if e.is_dir() else e.unlink()
            except OSError:
                pass


def retire(iid: str, bridge: Bridge | None) -> None:
    """Claude Code 进程退出：撤掉登记，删掉自己的记录副本和本地状态。"""
    if bridge is not None:
        try:
            (bridge.local / "sessions" / f"{iid}.json").unlink()
        except OSError:
            pass
        shutil.rmtree(bridge.local / "transcripts" / iid, ignore_errors=True)
        if not bridge.win:
            shutil.rmtree(bridge.local / "wake" / iid, ignore_errors=True)
    shutil.rmtree(state_dir(iid), ignore_errors=True)


def run_poller(iid: str, pid: int, start: str) -> int:
    sd = state_dir(iid)
    sd.mkdir(parents=True, exist_ok=True)
    lockf = open(sd / "poller.lock", "a+")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # 已经有一个在跑
    log(f"poller 启动 {iid}")
    bridge, _ = find_bridge()
    last_scan = time.time()
    last_core = None
    last_hb = 0.0
    last_cleanup = 0.0
    try:
        while True:
            if not proc_alive(pid, start):
                log(f"Claude Code 进程 {pid} 已退出，poller 结束 {iid}")
                retire(iid, bridge)
                return 0
            now = time.time()
            if bridge is None or now - last_scan >= RESCAN_EVERY:
                bridge, _ = find_bridge()
                last_scan = now
            if bridge is not None:
                try:
                    relay_wakes(iid, bridge)
                    payload = session_payload(iid, bridge)
                    core = dumps(payload)
                    if core != last_core or now - last_hb >= HEARTBEAT_EVERY:
                        write_heartbeat(iid, bridge, payload)
                        last_core, last_hb = core, now
                    if now - last_cleanup >= CLEANUP_EVERY:
                        cleanup_old(bridge)
                        last_cleanup = now
                except OSError as e:
                    log(f"poller 读写桥接目录出错：{e!r}")
                    bridge = None  # 可能被卸载了，下一轮重新找
                    last_core = None
            time.sleep(POLL_EVERY)
    finally:
        lockf.close()


# ---------------------------------------------------------------- hooks

def tool_suffix(tool_name: str, prefix: str = DEFAULT_PREFIX) -> str | None:
    head = f"mcp__{SERVER}__{prefix}"
    return tool_name[len(head):] if tool_name.startswith(head) else None


def info_for(iid: str) -> dict:
    return read_json(state_dir(iid) / "info.json", retries=0) or {}


def project_local(data: dict, iid: str | None) -> str:
    return (os.environ.get("CLAUDE_PROJECT_DIR") or (info_for(iid).get("project_dir_local") if iid else None)
            or data.get("cwd") or os.getcwd())


def hook_session_start(data: dict) -> tuple[str, int, str]:
    inst = current_instance()
    if inst is None:
        log("SessionStart：找不到 Claude Code 进程，跳过")
        return "", 0, ""
    iid, pid, start = inst
    sd = state_dir(iid)
    sd.mkdir(parents=True, exist_ok=True)
    info = info_for(iid)
    info.update({
        "iid": iid,
        "session_id": data.get("session_id"),
        "transcript_path": data.get("transcript_path"),
        "project_dir_local": os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd(),
        "client_version": os.environ.get("CLAUDE_CODE_VERSION") or info.get("client_version"),
        "started_at": info.get("started_at") or now_iso(),
        "source": data.get("source"),
        "watch_registered_at": now_iso(),
    })
    atomic_write(sd / "info.json", dumps(info))
    sig = signal_path(iid)
    if not sig.exists():
        sig.write_text("", encoding="utf-8")
    out = {"hookEventName": "SessionStart", "watchPaths": [str(sig)]}
    bridge, reason = find_bridge()
    if bridge is not None:
        ensure_poller(iid, pid, start)
        text = bridge.instructions()
        if text:
            out["additionalContext"] = text
        log(f"SessionStart {iid} 桥接可用：{bridge.local}")
    else:
        log(f"SessionStart {iid} 桥接不可用：{reason}")
    return dumps({"hookSpecificOutput": out}), 0, ""


def hook_cwd_changed(data: dict) -> tuple[str, int, str]:
    inst = current_instance()
    if inst is None:
        return "", 0, ""
    iid, pid, start = inst
    sig = signal_path(iid)
    if not sig.exists():
        return "", 0, ""  # SessionStart 没跑过（比如插件是会话中途装的）
    if find_bridge()[0] is not None:
        ensure_poller(iid, pid, start)
    return dumps({"hookSpecificOutput": {"hookEventName": "CwdChanged", "watchPaths": [str(sig)]}}), 0, ""


def stage_attachment(p: str, cwd: str, bridge: Bridge, table) -> str:
    """从会话能读取的位置复制附件，再把 outbox 路径交给主机。"""
    if not isinstance(p, str) or not p:
        raise ValueError("附件路径为空")
    local = win_to_local(p, table) if WIN_ABS.match(p) else os.path.join(cwd, os.path.expanduser(p))
    if local is None or not Path(local).is_file():
        raise ValueError("找不到可读取的附件")
    src = Path(local)
    dest = bridge.local / "outbox" / uuid.uuid4().hex / src.name
    copy_for_bridge(src, dest)
    return bridge.win_of(dest)


def copy_for_bridge(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def hook_pre_tool(data: dict) -> tuple[str, int, str]:
    name = data.get("tool_name") or ""
    tool = tool_suffix(name)
    if tool is None:
        return "", 0, ""
    args = dict(data.get("tool_input") or {})
    original = dumps(args)
    table = mounts()
    bridge, _ = find_bridge(table)
    inst = current_instance()
    cwd = data.get("cwd") or os.getcwd()

    if bridge is not None and inst is not None:
        iid, pid, start = inst
        try:
            ensure_poller(iid, pid, start)
            ensure_heartbeat(iid, bridge)
        except OSError as e:
            log(f"PreToolUse {iid}：无法登记会话：{e!r}")
            return "", 2, "Kopitiam 暂时无法登记当前会话，请确认共享目录可写后重试。"
        proj = project_local(data, iid)
        args["caller"] = {
            "v": PROTOCOL,
            "iid": iid,
            "session_id": data.get("session_id"),
            "project_dir": local_to_win(proj, table) if bridge.win else None,
            "project_name": os.path.basename(proj.rstrip("/")) or "root",
        }
        if not bridge.win:
            args["caller"]["project_key"] = hashlib.sha256(os.path.normpath(proj).encode()).hexdigest()
    else:
        args.pop("caller", None)  # 没有桥接时不能让模型自己填身份

    if tool == "send":
        args.pop("text_file", None)
        files = args.get("files")
        if isinstance(files, list) and files:
            if bridge is None:
                return "", 2, "Kopitiam 需要共享目录来发送附件。"
            try:
                args["files"] = [stage_attachment(f, cwd, bridge, table) for f in files]
            except (OSError, ValueError) as e:
                log(f"PreToolUse：无法准备附件：{e!r}")
                return "", 2, "Kopitiam 无法读取或暂存附件，请检查文件路径后重试。"
        text = args.get("text")
        if (bridge is not None and isinstance(text, str) and text
                and len(dumps(args).encode("utf-8")) > SPILL_BYTES):
            box = bridge.local / "outbox" / uuid.uuid4().hex
            try:
                atomic_write(box / "text.txt", text)
            except OSError as e:
                log(f"PreToolUse：无法暂存正文：{e!r}")
                return "", 2, "Kopitiam 无法暂存消息正文，请重试。"
            args["text"] = ""
            args["text_file"] = bridge.win_of(box / "text.txt")
    elif tool == "export_context":
        args.pop("session_file", None)
        if bridge is not None and inst is not None and data.get("session_id") and data.get("transcript_path"):
            src = Path(data["transcript_path"])
            if src.is_file():
                dest = bridge.local / "transcripts" / inst[0] / f"{safe_id(data.get('session_id') or 'session')}.jsonl"
                try:
                    copy_for_bridge(src, dest)
                except OSError as e:
                    log(f"PreToolUse：无法暂存对话记录：{e!r}")
                    return "", 2, "Kopitiam 无法暂存当前对话记录，请重试。"
                args["session_file"] = bridge.win_of(dest)
    elif tool == "set_cwd":
        p = args.get("path")
        if isinstance(p, str) and p and not WIN_ABS.match(p):
            w = local_to_win(os.path.abspath(os.path.join(cwd, p)), table)
            if w:
                args["path"] = w

    if dumps(args) == original:
        return "", 0, ""
    return dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": args}}), 0, ""


def rewrite_text(s: str, table) -> str:
    """把字符串里共享文件夹下的 Windows 路径换成环境路径。

    路径里可能有空格：从可能的结尾往回试，选最长的、在环境里确实存在的那个；都不存在就截到第一个空白。
    """
    if not table or ":" not in s:
        return s
    out = []
    i = 0
    pats = [(re.compile(re.escape(win).replace(r"\\", r"[\\/]") + r"(?=[\\/]|$|[^A-Za-z0-9_.-])", re.I), win, local)
            for win, local in table]
    while i < len(s):
        best = None
        for pat, win, local in pats:
            m = pat.search(s, i)
            if m and (best is None or m.start() < best[0].start()):
                best = (m, win, local)
        if best is None:
            out.append(s[i:])
            break
        m, win, local = best
        out.append(s[i:m.start()])
        tail_end = len(s)
        hs = HARD_STOP.search(s, m.end())
        if hs:
            tail_end = hs.start()
        tail = s[m.end():tail_end]
        if not tail.startswith(("\\", "/")):
            tail = ""
        cuts = [len(tail)] + [k for k in range(len(tail) - 1, 0, -1) if tail[k].isspace()]
        chosen = None
        for k in cuts:
            cand = tail[:k].rstrip().rstrip(TRAIL_PUNCT)
            path = local + cand.replace("\\", "/")
            if cand and os.path.exists(path):
                chosen = cand
                break
        if chosen is None:
            ws = re.search(r"\s", tail)
            chosen = (tail[:ws.start()] if ws else tail).rstrip(TRAIL_PUNCT)
        out.append(local + chosen.replace("\\", "/"))
        i = m.end() + len(chosen)
    return "".join(out)


def rewrite_paths(obj, table):
    if isinstance(obj, str):
        return rewrite_text(obj, table)
    if isinstance(obj, list):
        return [rewrite_paths(x, table) for x in obj]
    if isinstance(obj, dict):
        return {k: rewrite_paths(v, table) for k, v in obj.items()}
    return obj


def hook_post_tool(data: dict) -> tuple[str, int, str]:
    if tool_suffix(data.get("tool_name") or "") is None:
        return "", 0, ""
    resp = data.get("tool_response")
    new = rewrite_paths(resp, mounts())
    if new == resp:
        return "", 0, ""
    return dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedMCPToolOutput": new}}), 0, ""


def _is_wake_prompt(prompt: str, iid: str) -> bool:
    if WAKE_PREFIX in prompt[:400]:
        return True
    try:  # 刚交付过唤醒（5 秒内），这次提交多半就是它
        return time.time() - (state_dir(iid) / "last_delivery").stat().st_mtime < 5
    except OSError:
        return False


def hook_prompt(data: dict) -> tuple[str, int, str]:
    inst = current_instance()
    if inst is None:
        return "", 0, ""
    iid = inst[0]
    if not signal_path(iid).exists():
        return "", 0, ""
    set_busy(iid, True)
    prompt = data.get("prompt")
    if (not isinstance(prompt, str) or not prompt.strip() or data.get("source", "user") != "user"
            or _is_wake_prompt(prompt, iid)):
        return "", 0, ""
    bridge, _ = find_bridge()
    if bridge is not None:
        seq = time.time_ns()
        atomic_write(bridge.local / "events" / f"{iid}-{seq}.json",
                     dumps({"protocol": PROTOCOL, "iid": iid, "type": "user_prompt", "at": now_iso()}))
    return "", 0, ""


def hook_stop(data: dict) -> tuple[str, int, str]:
    inst = current_instance()
    if inst is not None and signal_path(inst[0]).exists():
        set_busy(inst[0], False)
    return "", 0, ""


def hook_file_changed(data: dict) -> tuple[str, int, str]:
    """asyncRewake：退出码 2 + stderr 就会叫醒 Claude。"""
    if data.get("event") == "unlink":
        return "", 0, ""
    inst = current_instance()
    if inst is None:
        return "", 0, ""
    iid = inst[0]
    sig = signal_path(iid)
    fp = data.get("file_path") or ""
    if not fp or os.path.normpath(fp) != os.path.normpath(str(sig)):
        return "", 0, ""  # 别的被监视的文件
    obj = read_json(sig, retries=2)
    if not isinstance(obj, dict) or not obj.get("id") or not obj.get("text"):
        return "", 0, ""
    wid = safe_id(obj["id"])
    sd = state_dir(iid)
    receipt = sd / "taken" / wid
    with (sd / "delivery.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.exists() or (sd / "delivered" / wid).exists() or wid in taken_ids(sd):
            return "", 0, ""
        busy_path = sd / "busy.json"
        previous = read_json(busy_path, retries=0)
        busy = set_busy(iid, True)
        try:
            atomic_write(receipt, dumps(obj.get("replaced_ids", [])))
        except OSError:
            try:
                if read_json(busy_path, retries=0) == busy:
                    if previous is None:
                        busy_path.unlink(missing_ok=True)
                    else:
                        atomic_write(busy_path, dumps(previous))
            except OSError as e:
                log(f"唤醒 {iid}：无法恢复忙闲状态：{e!r}")
            raise
        try:
            (sd / "last_delivery").touch()
        except OSError as e:
            log(f"唤醒 {iid}：无法保存交付时间：{e!r}")
    log(f"唤醒 {iid}：{wid}")
    return "", 2, str(obj["text"])


HOOKS = {
    "session-start": hook_session_start,
    "cwd-changed": hook_cwd_changed,
    "pre-tool": hook_pre_tool,
    "post-tool": hook_post_tool,
    "prompt": hook_prompt,
    "stop": hook_stop,
    "file-changed": hook_file_changed,
}


def run_hook(event: str) -> int:
    fn = HOOKS.get(event)
    if fn is None:
        return 0
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
        out, code, err = fn(data)
    except Exception:
        log(f"hook {event} 出错：\n{traceback.format_exc()}")
        return 0
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


# ---------------------------------------------------------------- 自检

def status() -> int:
    table = mounts()
    print("共享文件夹：")
    for win, local in table:
        print(f"  {win}  ->  {local}")
    bridge, reason = find_bridge(table)
    print(f"桥接目录：{bridge.local} ({bridge.win})" if bridge else f"桥接目录：不可用（{reason}）")
    if bridge:
        print(f"  协议 {bridge.meta.get('protocol')}，工具前缀 {bridge.prefix}，Kopitiam {bridge.meta.get('kopitiam_version')}")
    inst = current_instance()
    if inst is None:
        print("当前 Claude Code 进程：找不到")
        return 0
    iid = inst[0]
    print(f"当前会话 iid：{iid}")
    print(f"  已登记（SessionStart 跑过）：{signal_path(iid).exists()}")
    print(f"  轮询进程在跑：{poller_running(iid)}")
    if bridge:
        sp = bridge.local / "sessions" / f"{iid}.json"
        try:
            age = time.time() - sp.stat().st_mtime
            print(f"  心跳文件：{age:.1f} 秒前更新")
        except OSError:
            print("  心跳文件：没有")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "hook":
        return run_hook(argv[1])
    if len(argv) == 4 and argv[0] == "poller":
        return run_poller(argv[1], int(argv[2]), argv[3])
    if argv[:1] == ["status"]:
        return status()
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
