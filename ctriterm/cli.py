"""Command line: `ctriterm init|serve|status` and `ktake`."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys

from .config import HOME, LOG_PATH, SOCK_PATH, Config, State, expand, find_session_cwd, resolve_session, short_id


def control(req: dict, timeout: float = 120) -> dict | None:
    """Send one request to the bridge; None if it isn't running."""
    if not SOCK_PATH.exists():
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(SOCK_PATH))
    except (ConnectionRefusedError, FileNotFoundError):
        return None
    with s:
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf or b"{}")


def lark_owner_open_id(lark_cli: str) -> str:
    try:
        out = subprocess.run([lark_cli, "auth", "status"], capture_output=True, text=True, timeout=30).stdout
        return json.loads(out)["identities"]["user"]["openId"]
    except Exception:
        return ""


def cmd_init(args) -> int:
    cfg = Config.load()
    open_id = args.open_id or lark_owner_open_id(cfg.lark_cli)
    if not open_id:
        print("无法从 lark-cli 读取 open_id，请用 --open-id 指定", file=sys.stderr)
        return 1
    if open_id not in cfg.allowed_open_ids:
        cfg.allowed_open_ids.append(open_id)
    if args.default_cwd:
        cfg.default_cwd = expand(args.default_cwd)
    cfg.save()
    print(f"已写入 {HOME / 'config.json'}：allowed_open_ids={cfg.allowed_open_ids} default_cwd={cfg.default_cwd}")
    return 0


def cmd_serve(args) -> int:
    from .bridge import Bridge
    HOME.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
    )
    if control({"cmd": "status"}, timeout=3):
        print("bridge 已在运行", file=sys.stderr)
        return 1
    asyncio.run(Bridge(Config.load()).serve())
    return 0


def cmd_status(args) -> int:
    resp = control({"cmd": "status"}, timeout=5)
    if resp is None:
        print("bridge 未运行；state:", json.dumps(State.load().__dict__, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(resp, ensure_ascii=False, indent=2))
    return 0


def cmd_inject(args) -> int:
    resp = control({"cmd": "inject", "text": " ".join(args.text)})
    print(resp)
    return 0 if resp and resp.get("ok") else 1


def ktake(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ktake", description="在终端接管 ctriterm 的会话（任意目录下执行都可以）")
    p.add_argument("session", nargs="?", help="会话 ID 或短 ID（卡片底部的 8 位）；省略则接管飞书当前会话")
    p.add_argument("--force", action="store_true", help="飞书任务正在运行时，中断它再接管")
    args = p.parse_args(argv)
    cfg = Config.load()
    pid = os.getpid()

    target = ""
    if args.session:
        matches = resolve_session(args.session)
        if not matches:
            print(f"找不到会话 {args.session}", file=sys.stderr)
            return 1
        if len(matches) > 1:
            print("匹配到多个会话，请多输几位：\n  " + "\n  ".join(matches[:10]), file=sys.stderr)
            return 1
        target = matches[0]

    status = control({"cmd": "status"}, timeout=5)
    current = (status or {}).get("state", {}).get("session_id") or State.load().session_id
    if target and target != current:
        # A historical session: resume it directly; Feishu keeps its current session untouched.
        return run_kiro(cfg, target, find_session_cwd(target), bridged_pid=None)

    resp = control({"cmd": "acquire", "pid": pid, "force": args.force}) if status is not None else None
    if resp is None:
        st = State.load()
        if not st.session_id:
            print("bridge 未运行，也没有记录的会话。", file=sys.stderr)
            return 1
        print("⚠️ bridge 未运行，直接恢复上次的会话。", file=sys.stderr)
        return run_kiro(cfg, st.session_id, st.cwd or find_session_cwd(st.session_id), bridged_pid=None)
    if not resp.get("ok"):
        hint = "（可用 ktake --force 中断后接管）" if resp.get("busy") else ""
        print(f"接管失败：{resp.get('error')}{hint}", file=sys.stderr)
        return 1
    return run_kiro(cfg, resp["session_id"], resp["cwd"] or find_session_cwd(resp["session_id"]), bridged_pid=pid)


def run_kiro(cfg: Config, sid: str, cwd: str | None, bridged_pid: int | None) -> int:
    """Run `kiro-cli chat --resume-id` in the session's own directory, whatever the caller's cwd."""
    if not cwd or not os.path.isdir(cwd):
        print(f"会话 {sid} 的工作目录不存在：{cwd}", file=sys.stderr)
        if bridged_pid:
            control({"cmd": "release", "pid": bridged_pid}, timeout=10)
        return 1
    kind = "接管飞书当前会话" if bridged_pid else "恢复会话"
    print(f"{kind} {short_id(sid)}（{sid}）  目录 {cwd}", file=sys.stderr)
    child = subprocess.Popen([cfg.kiro_cli, "chat", "--resume-id", sid], cwd=cwd)

    # Ctrl+C belongs to kiro in the foreground; SIGTERM (from /kick) is forwarded.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: child.terminate())
    try:
        code = child.wait()
    finally:
        if bridged_pid:
            control({"cmd": "release", "pid": bridged_pid}, timeout=10)
    if bridged_pid:
        print("已交还给飞书。", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ctriterm", description="飞书 ↔ kiro-cli 远程会话桥")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init", help="写入配置（默认读取 lark-cli 当前用户 open_id）")
    s.add_argument("--open-id")
    s.add_argument("--default-cwd")
    sub.add_parser("serve", help="前台运行 bridge")
    sub.add_parser("status", help="查看 bridge 状态")
    s = sub.add_parser("inject", help="本地测试：模拟飞书发一条消息")
    s.add_argument("text", nargs="+")
    sub.add_parser("take", help="同 ktake")
    args, rest = p.parse_known_args(argv)
    if args.cmd == "take":
        return ktake(rest)
    return {"init": cmd_init, "serve": cmd_serve, "status": cmd_status, "inject": cmd_inject}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
