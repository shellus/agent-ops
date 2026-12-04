#!/usr/bin/env python3
"""Control Antigravity CLI (agy) conversations as detached background turns.

Every turn is one detached `agy --print` process in stream-json mode: the prompt is fed as one NDJSON
message on stdin and events are written to a run directory, so the turn survives this client. agy has
no daemon that owns turns, so interrupt ends the turn's process tree, and the conversation is resumed
by ID on the next turn.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ctl_common import (EXIT_COMPLETED, EXIT_ERROR, EXIT_FAILED, EXIT_INTERRUPTED, EXIT_OVERLOADED, EXIT_TIMEOUT,
                        EXIT_IDLE, STATUS_BY_EXIT, add_prompt_args, add_wait_args, emit, event_logger, read_prompt,
                        utf8_stdio)

STATE_DIR = Path(os.environ.get("AGY_CTL_HOME") or Path.home() / ".agy_ctl") / "runs"
CONVERSATIONS_DIR = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
OVERLOAD = re.compile(r"\b(?:429|503)\b|resource[_ ]exhausted|overloaded|no capacity|high traffic|rate[ -]?limit|quota",
                      re.I)
START_TIMEOUT = 90
WINDOWS = os.name == "nt"


def agy_bin() -> str:
    # 走 PATH 上的 agy（可能是注入代理的 shim），不直接调用 agy.exe
    return shutil.which("agy") or "agy"


# ---------- run records ----------

class Run:
    def __init__(self, path: Path) -> None:
        self.dir = path
        self.meta: dict[str, Any] = json.loads((path / "run.json").read_text(encoding="utf-8"))

    @property
    def id(self) -> str:
        return self.dir.name

    @property
    def events_path(self) -> Path:
        return self.dir / "events.jsonl"

    def save(self) -> None:
        tmp = self.dir / "run.json.tmp"
        tmp.write_text(json.dumps(self.meta, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.dir / "run.json")

    def events(self) -> list[dict[str, Any]]:
        out = []
        try:
            with open(self.events_path, encoding="utf-8") as fh:
                for line in fh:
                    if line.endswith("\n"):
                        try:
                            out.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass
        except FileNotFoundError:
            pass
        return out

    def result(self) -> dict[str, Any] | None:
        return next((e["result"] for e in reversed(self.events()) if e.get("event") == "result"), None)

    def running(self) -> bool:
        return self.result() is None and pid_alive(self.meta["pid"])

    def status(self) -> str:
        res = self.result()
        if res:
            return result_status(res)
        if pid_alive(self.meta["pid"]):
            return "running"
        return "interrupted" if self.meta.get("interrupted") else "failed"


def all_runs() -> list[Run]:
    if not STATE_DIR.is_dir():
        return []
    runs = [Run(p) for p in STATE_DIR.iterdir() if (p / "run.json").is_file()]
    return sorted(runs, key=lambda r: r.meta["started"])


def conversation_runs(conversation: str) -> list[Run]:
    runs = [r for r in all_runs() if r.meta.get("conversation") == conversation]
    if not runs:
        sys.exit(f"no agy_ctl run recorded for conversation {conversation}")
    return runs


def result_status(res: dict[str, Any]) -> str:
    # 无头模式下无法询问的权限会被自动拒绝，agy 仍报 SUCCESS，只在 denied_actions 中体现
    if res.get("status") == "SUCCESS" and not res.get("denied_actions"):
        return "completed"
    return "overloaded" if OVERLOAD.search(str(res.get("error", ""))) else "failed"


def result_message(res: dict[str, Any]) -> str:
    text = res.get("response", "") or res.get("error", "")
    denied = ", ".join(f"{d.get('action')}({d.get('display_name', '')})" for d in res.get("denied_actions") or [])
    return f"{text}\n\ndenied actions: {denied}".strip() if denied else text


# ---------- processes ----------

def pid_alive(pid: int) -> bool:
    if WINDOWS:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid: int) -> None:
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def ssh_on_windows() -> bool:
    return WINDOWS and bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"))


def spawn(run_dir: Path, cmd: list[str], cwd: str) -> int:
    # SSH 公钥登录的会话访问不到 Windows 凭据管理器，agy 读不到登录令牌，改到桌面登录会话中启动
    if ssh_on_windows():
        return spawn_in_desktop(run_dir)
    return spawn_here(run_dir, cmd, cwd)


def spawn_in_desktop(run_dir: Path) -> int:
    """Start the turn through a one-shot interactive scheduled task, so agy runs in the desktop logon session."""
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")  # 交互会话中不弹控制台窗口
    task = f"agy_ctl-{run_dir.name}"
    tr = subprocess.list2cmdline([str(pythonw if pythonw.is_file() else exe), os.path.abspath(__file__),
                                  "_launch", str(run_dir)])
    if len(tr) > 261:
        raise RuntimeError(f"scheduled task command exceeds 261 characters; shorten AGY_CTL_HOME: {tr}")
    proc = subprocess.run(["schtasks", "/create", "/tn", task, "/tr", tr, "/sc", "once", "/st", "00:00", "/it", "/f"],
                          capture_output=True)
    try:
        if proc.returncode:
            raise RuntimeError(f"schtasks /create failed: {proc.stderr.decode(errors='replace').strip()}")
        proc = subprocess.run(["schtasks", "/run", "/tn", task], capture_output=True)
        if proc.returncode:
            raise RuntimeError(f"schtasks /run failed: {proc.stderr.decode(errors='replace').strip()}")
        deadline = time.time() + 30
        while time.time() < deadline:
            if (run_dir / "launch_error.txt").is_file():
                raise RuntimeError(f"desktop launch failed: {(run_dir / 'launch_error.txt').read_text(encoding='utf-8')}")
            if (run_dir / "pid").is_file():
                return int((run_dir / "pid").read_text())
            time.sleep(0.5)
        raise TimeoutError("agy was not started in the desktop session within 30s; "
                           "the Windows user must stay logged on (a locked screen is fine)")
    finally:
        subprocess.run(["schtasks", "/delete", "/tn", task, "/f"], capture_output=True)


def launch_in_desktop(run_dir: Path) -> None:
    """Entry point of the scheduled task: spawn agy here and report its pid to the SSH-side caller."""
    try:
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        pid = spawn_here(run_dir, meta["cmd"], meta["cwd"])
        (run_dir / "pid.tmp").write_text(str(pid))
        os.replace(run_dir / "pid.tmp", run_dir / "pid")
    except Exception as exc:  # 任务进程没有可见输出，错误只能经文件回传
        (run_dir / "launch_error.txt").write_text(f"{type(exc).__name__}: {exc}", encoding="utf-8")


def spawn_here(run_dir: Path, cmd: list[str], cwd: str) -> int:
    with open(run_dir / "input.jsonl", "rb") as stdin, open(run_dir / "events.jsonl", "wb") as out, \
            open(run_dir / "stderr.log", "wb") as err:
        kwargs: dict[str, Any] = {"cwd": cwd, "stdin": stdin, "stdout": out, "stderr": err}
        if WINDOWS:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            try:
                # 脱离调用方的 Job，避免客户端所在会话结束时连带结束 agy
                return subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs).pid
            except OSError:
                return subprocess.Popen(cmd, creationflags=flags, **kwargs).pid
        return subprocess.Popen(cmd, start_new_session=True, **kwargs).pid


def start_run(args: argparse.Namespace, conversation: str | None, cwd: str, name: str | None) -> Run:
    run_dir = STATE_DIR / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
    run_dir.mkdir(parents=True)
    message = {"event": "user", "message": {"content": read_prompt(args)}}
    (run_dir / "input.jsonl").write_text(json.dumps(message, ensure_ascii=False) + "\n", encoding="utf-8")
    cmd = [agy_bin(), "--input-format", "stream-json", "--output-format", "stream-json",
           "--dangerously-skip-permissions"]
    if conversation:
        cmd += ["--conversation", conversation]
    if args.model:
        cmd += ["--model", args.model]
    if args.effort:
        cmd += ["--effort", args.effort]
    cmd.append("--print=")  # 提示词走 stdin；--print 须放最后，否则会把后一个参数当作提示词
    meta = {"conversation": conversation, "cwd": cwd, "name": name, "model": args.model, "effort": args.effort,
            "started": time.time(), "cmd": cmd}
    (run_dir / "run.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    meta["pid"] = spawn(run_dir, cmd, cwd)
    run = Run(run_dir)
    run.meta.update(meta)
    run.save()
    return await_init(run)


def await_init(run: Run) -> Run:
    """Block until agy reports the conversation ID, so the caller can address the turn."""
    deadline = time.time() + START_TIMEOUT
    while time.time() < deadline:
        for e in run.events():
            if e.get("event") == "init" and e.get("conversation_id"):
                if run.meta["conversation"] not in (None, e["conversation_id"]):
                    kill_tree(run.meta["pid"])
                    raise RuntimeError(f"agy opened {e['conversation_id']} instead of {run.meta['conversation']}")
                run.meta["conversation"] = e["conversation_id"]
                if run.meta.get("name") is None:
                    run.meta["name"] = previous_name(e["conversation_id"])
                run.save()
                return run
            if e.get("event") == "result":
                raise RuntimeError(f"agy failed to start: {e['result'].get('error', '')}")
        if not pid_alive(run.meta["pid"]):
            err = (run.dir / "stderr.log").read_text(encoding="utf-8", errors="replace").strip()
            raise RuntimeError(f"agy exited before starting: {err[-2000:]}")
        time.sleep(0.5)
    kill_tree(run.meta["pid"])
    raise TimeoutError(f"agy did not report a conversation within {START_TIMEOUT}s; see {run.dir}")


def previous_name(conversation: str) -> str | None:
    return next((r.meta.get("name") for r in reversed(all_runs())
                 if r.meta.get("conversation") == conversation and r.meta.get("name")), None)


# ---------- event rendering & waiting ----------

class Renderer:
    """Turn agy stream-json events into one log line per finished step."""

    def __init__(self) -> None:
        self.text: dict[int, str] = {}

    def line(self, e: dict[str, Any]) -> str | None:
        kind = e.get("event")
        if kind == "init":
            model = e.get("init", {}).get("model")
            return f"init {e.get('conversation_id')}" + (f" model={model}" if model else "")
        if kind == "result":
            res = e["result"]
            err = f": {res['error']}" if res.get("error") else ""
            denied = f" denied={[d.get('action') for d in res['denied_actions']]}" if res.get("denied_actions") else ""
            return f"result {res.get('status')}{err}{denied}"
        if kind != "step_update":
            return kind
        s = e["step_update"]
        idx, stype = s.get("step_index", -1), s.get("step_type")
        if stype == "agent_response":
            self.text[idx] = self.text.get(idx, "") + s.get("text_delta", "")
        if s.get("state") != "DONE":
            return None
        if stype == "agent_response":
            text = self.text.pop(idx, "").strip()
            return f"agent: {text}" if text else None
        if stype == "tool":
            params = s.get("tool_info", {}).get("parameters", {})
            if s.get("tool_name") == "run_command":
                return f"$ {params.get('CommandLine', '')}"
            target = next((params[k] for k in ("Path", "AbsolutePath", "TargetFile", "Url") if k in params), "")
            return f"tool: {s.get('tool_name')} {target}".rstrip()
        if stype == "user_input":
            return None
        return stype

    def error(self, e: dict[str, Any]) -> str | None:
        s = e.get("step_update", {})
        if s.get("state") == "ERROR":
            msg = s.get("error") or s.get("tool_info", {}).get("error", {}).get("message", "")
            return f"error: {s.get('tool_name') or s.get('step_type')}: {msg}"[:500]
        return None


def follow(run: Run, args: argparse.Namespace, on_line: Callable[[str], None]) -> int:
    deadline = time.time() + args.timeout if args.timeout else None
    last_event, offset, buf = time.time(), 0, b""
    render = Renderer()
    while True:
        try:
            with open(run.events_path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except FileNotFoundError:
            chunk = b""
        if chunk:
            offset += len(chunk)
            buf += chunk
            last_event = time.time()
            *lines, buf = buf.split(b"\n")
            for raw in lines:
                try:
                    e = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                text = render.line(e) or render.error(e)
                if text:
                    on_line(text)
                if e.get("event") == "result":
                    status = result_status(e["result"])
                    return {"completed": EXIT_COMPLETED, "overloaded": EXIT_OVERLOADED}.get(status, EXIT_FAILED)
            continue
        if not pid_alive(run.meta["pid"]):
            run.meta = Run(run.dir).meta  # interrupt 可能刚写入标记
            return EXIT_INTERRUPTED if run.meta.get("interrupted") else EXIT_FAILED
        if deadline is not None and time.time() >= deadline:
            return EXIT_TIMEOUT
        # 任何事件都算活动；长时间静默运行的命令同样会触发，由主 Agent 查看日志后重新 wait
        if args.idle and time.time() - last_event >= args.idle:
            return EXIT_IDLE
        time.sleep(1)


def wait_run(run: Run, args: argparse.Namespace) -> int:
    on_line, log = event_logger(args)
    code = follow(run, args, on_line)
    status = STATUS_BY_EXIT[code]
    res = run.result() or {}
    message = result_message(res)
    if code in (EXIT_INTERRUPTED, EXIT_FAILED) and not res:
        err = (run.dir / "stderr.log").read_text(encoding="utf-8", errors="replace").strip()
        message = err[-2000:]
    if log:
        log.write(time.strftime("[%H:%M:%S] ") + f"result: {status}\n")
        log.close()
    conv = run.meta["conversation"]
    emit(args, {"conversation": conv, "run": run.id, "status": status, "message": message},
         f"conversation {conv}\nrun {run.id}\nstatus {status}\n\n{message}".rstrip())
    return code


def launched(args: argparse.Namespace, run: Run) -> int:
    if args.wait:
        return wait_run(run, args)
    conv = run.meta["conversation"]
    emit(args, {"conversation": conv, "run": run.id}, f"conversation {conv}\nrun {run.id}")
    return EXIT_COMPLETED


# ---------- commands ----------

def require_idle(conversation: str) -> Run | None:
    if not (CONVERSATIONS_DIR / f"{conversation}.db").is_file():
        # agy 对未知 ID 只打印警告并新建会话，必须在这里拦下
        sys.exit(f"agy conversation {conversation} not found in {CONVERSATIONS_DIR}")
    runs = [r for r in all_runs() if r.meta.get("conversation") == conversation]
    if runs and runs[-1].running():
        sys.exit(f"conversation {conversation} has a running turn ({runs[-1].id}); use steer or interrupt")
    return runs[-1] if runs else None


def cmd_start(args: argparse.Namespace) -> int:
    return launched(args, start_run(args, None, os.path.abspath(args.cwd or os.getcwd()), args.name))


def cmd_send(args: argparse.Namespace) -> int:
    last = require_idle(args.conversation)
    cwd = os.path.abspath(args.cwd) if args.cwd else (last.meta["cwd"] if last else os.getcwd())
    if last:  # 与 Codex 会话一致：未显式覆盖时沿用上一轮的模型和强度
        args.model = args.model or last.meta.get("model")
        args.effort = args.effort or last.meta.get("effort")
    return launched(args, start_run(args, args.conversation, cwd, None))


def interrupt_run(run: Run) -> None:
    run.meta["interrupted"] = True
    run.save()
    kill_tree(run.meta["pid"])
    for _ in range(20):
        if not pid_alive(run.meta["pid"]):
            return
        time.sleep(0.5)
    raise RuntimeError(f"process {run.meta['pid']} still alive after interrupt")


def cmd_steer(args: argparse.Namespace) -> int:
    run = conversation_runs(args.conversation)[-1]
    if not run.running():
        sys.exit(f"conversation {args.conversation} has no running turn; use send")
    interrupt_run(run)
    args.cwd = None
    return cmd_send(args)


def cmd_interrupt(args: argparse.Namespace) -> int:
    run = conversation_runs(args.conversation)[-1]
    if not run.running():
        sys.exit(f"conversation {args.conversation} has no running turn")
    interrupt_run(run)
    emit(args, {"conversation": args.conversation, "run": run.id, "interrupted": True},
         f"interrupted {args.conversation} ({run.id})")
    return EXIT_COMPLETED


def cmd_wait(args: argparse.Namespace) -> int:
    runs = conversation_runs(args.conversation)
    run = next((r for r in runs if r.id == args.run), None) if args.run else runs[-1]
    if not run:
        sys.exit(f"run {args.run} not found for conversation {args.conversation}")
    return wait_run(run, args)


def cmd_status(args: argparse.Namespace) -> int:
    runs = conversation_runs(args.conversation)
    run = runs[-1]
    res = run.result() or {}
    payload = {"conversation": args.conversation, "name": run.meta.get("name"), "cwd": run.meta["cwd"],
               "model": run.meta.get("model"), "turns": len(runs), "run": run.id, "status": run.status(),
               "pid": run.meta["pid"], "message": result_message(res)}
    human = "\n".join(f"{k} {v}" for k, v in payload.items() if k != "message")
    emit(args, payload, f"{human}\n\n{payload['message']}".rstrip())
    return EXIT_COMPLETED


def cmd_list(args: argparse.Namespace) -> int:
    latest: dict[str, Run] = {}
    for r in all_runs():
        if r.meta.get("conversation"):
            latest[r.meta["conversation"]] = r
    rows = sorted(latest.values(), key=lambda r: r.meta["started"], reverse=True)
    if args.cwd:
        cwd = os.path.normcase(os.path.abspath(args.cwd))
        rows = [r for r in rows if os.path.normcase(r.meta["cwd"]) == cwd]
    rows = rows[:args.limit]
    if args.json:
        print(json.dumps([{"conversation": r.meta["conversation"], "name": r.meta.get("name"), "cwd": r.meta["cwd"],
                           "status": r.status(), "started": r.meta["started"]} for r in rows], ensure_ascii=False))
        return EXIT_COMPLETED
    for r in rows:
        stamp = time.strftime("%m-%d %H:%M", time.localtime(r.meta["started"]))
        print(f"{r.meta['conversation']}  {stamp}  {r.status():<11}  {r.meta['cwd']}  {r.meta.get('name') or ''}")
    return EXIT_COMPLETED


def main() -> int:
    if sys.argv[1:2] == ["_launch"]:  # 仅供 spawn_in_desktop 的计划任务调用
        launch_in_desktop(Path(sys.argv[2]))
        return EXIT_COMPLETED
    ap =argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def run_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--cwd", help="working directory (start: current directory; send: the previous turn's)")
        p.add_argument("--model", help="model id from `agy models`")
        p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="reasoning effort")
        p.add_argument("--wait", action="store_true", help="wait for the new turn like `wait`")
        add_wait_args(p)

    p = sub.add_parser("start", help="create a conversation and start its first turn")
    add_prompt_args(p); run_args(p)
    p.add_argument("--name", help="title shown by `list` (agy_ctl only)")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("send", help="start a new turn on an idle conversation")
    p.add_argument("conversation"); add_prompt_args(p); run_args(p)
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("steer", help="interrupt the running turn and continue with this prompt")
    p.add_argument("conversation"); add_prompt_args(p); run_args(p)
    p.set_defaults(func=cmd_steer)

    p = sub.add_parser("interrupt", help="end the running turn and its process tree")
    p.add_argument("conversation")
    p.set_defaults(func=cmd_interrupt)

    p = sub.add_parser("wait", help="wait for a turn to end and print its final message")
    p.add_argument("conversation"); p.add_argument("--run", help="run id (default: latest)"); add_wait_args(p)
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("status", help="show conversation status and the latest turn")
    p.add_argument("conversation")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("list", help="list conversations started through agy_ctl")
    p.add_argument("--cwd"); p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_list)

    args = ap.parse_args()
    utf8_stdio()
    try:
        return args.func(args)
    except (RuntimeError, TimeoutError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
