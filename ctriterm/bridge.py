"""The resident bridge: Feishu <-> kiro-cli acp, plus a local control socket for `ktake`."""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import signal
import time

from .acp import AcpClient, AcpError
from .config import SOCK_PATH, Config, State, expand, find_session_cwd, pid_alive
from .feishu import Feishu

log = logging.getLogger("ctriterm.bridge")

HELP = """**ctriterm 指令**
- 直接发文字：发给 kiro
- `/status`：当前会话、目录、占用方
- `/new [目录或别名]`：在目录（默认目录）新开会话
- `/cd <目录或别名>`：切换工作目录（会新开会话）
- `/dirs`：列出常用目录别名
- `/dir add <别名> <路径>`、`/dir rm <别名>`：增删别名
- `/attach <session_id>`：接上一个已有会话（如电脑上开的）
- `/default <目录>`：设置默认目录
- `/stop`：中断正在跑的任务并清空排队
- `/kick`：把电脑上 ktake 打开的会话关掉，收回到飞书
电脑上接管：在终端执行 `ktake`"""

IMG_KEY = re.compile(r"img_v\d+_[A-Za-z0-9_\-]+|img_[A-Za-z0-9_\-]{8,}")
QUOTE_LIMIT = 2000  # characters of a quoted message passed to kiro
PROGRESS_EVERY = 90  # seconds between progress pings during a long turn


class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state = State.load()
        self.feishu = Feishu(cfg.lark_cli)
        self.acp: AcpClient | None = None
        self.loaded_sid = ""
        self.turn_lock = asyncio.Lock()
        self.turn_active = False
        self.queue: asyncio.Queue[tuple[str, list[dict]]] = asyncio.Queue()
        self.seen: collections.deque[str] = collections.deque(maxlen=500)
        self._buf: list[str] = []
        self._last_msg_id = ""
        self._tools: list[str] = []
        self._bg: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ util
    async def reply(self, text: str) -> None:
        owner = self.cfg.allowed_open_ids[0] if self.cfg.allowed_open_ids else ""
        await self.feishu.send(self.state.chat_id, text, user_id=owner)

    def terminal_holds(self) -> bool:
        if self.state.holder != "terminal":
            return False
        if pid_alive(self.state.terminal_pid):
            return True
        log.info("terminal holder pid %s gone; reclaiming", self.state.terminal_pid)
        self.state.holder, self.state.terminal_pid = "feishu", 0
        self.state.save()
        return False

    async def release_acp(self) -> None:
        if self.acp:
            await self.acp.stop()
        self.acp, self.loaded_sid = None, ""

    async def ensure_session(self) -> None:
        if self.acp and self.acp.alive and self.loaded_sid and self.loaded_sid == self.state.session_id:
            return
        await self.release_acp()
        self.acp = AcpClient(self.cfg.kiro_cli, on_update=self.on_update)
        await self.acp.start()
        if self.state.session_id:
            cwd = self.state.cwd or find_session_cwd(self.state.session_id) or expand(self.cfg.default_cwd)
            try:
                await self.acp.load_session(self.state.session_id, cwd)
                self.state.cwd = cwd
                self.loaded_sid = self.state.session_id
                self.state.save()
                return
            except AcpError as e:
                log.warning("load %s failed: %s", self.state.session_id, e)
                await self.reply(f"⚠️ 会话 `{self.state.session_id}` 加载失败，已新开会话。\n{e}")
        cwd = self.state.cwd or expand(self.cfg.default_cwd)
        self.state.session_id = await self.acp.new_session(cwd)
        self.state.cwd = cwd
        self.loaded_sid = self.state.session_id
        self.state.save()

    # --------------------------------------------------------- acp updates
    def on_update(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content", {})
            if content.get("type") != "text":
                return
            mid = update.get("_meta", {}).get("kiro", {}).get("messageId", "")
            if self._buf and mid and mid != self._last_msg_id:
                self._buf.append("\n\n")
            self._last_msg_id = mid or self._last_msg_id
            self._buf.append(content.get("text", ""))
        elif kind == "tool_call":
            title = update.get("title") or update.get("kind") or "tool"
            self._tools.append(title.splitlines()[0][:120])

    # -------------------------------------------------------------- turns
    async def worker(self) -> None:
        while True:
            text, images = await self.queue.get()
            try:
                await self.run_turn(text, images)
            except Exception as e:
                log.exception("turn failed")
                await self.reply(f"❌ 出错了：{e}")
                await self.release_acp()

    async def run_turn(self, text: str, images: list[dict] | None = None) -> None:
        async with self.turn_lock:
            if self.terminal_holds():
                await self.reply("💻 会话正在电脑上使用中，这条没有发送。退出终端里的 kiro 后再发，或发 `/kick` 收回。")
                return
            await self.ensure_session()
            self._buf, self._tools, self._last_msg_id = [], [], ""
            self.turn_active = True
            ticker = asyncio.create_task(self._progress())
            try:
                stop = await self.acp.prompt(self.state.session_id, text, images)
            except AcpError as e:
                await self.release_acp()
                await self.reply(f"❌ kiro 出错：{e}")
                return
            finally:
                self.turn_active = False
                ticker.cancel()
            out = "".join(self._buf).strip()
            if stop and stop != "end_turn":
                out += f"\n\n_(stopReason: {stop})_"
            await self.reply(out)

    async def _progress(self) -> None:
        start, reported = time.monotonic(), 0
        while True:
            await asyncio.sleep(PROGRESS_EVERY)
            new = self._tools[reported:]
            reported = len(self._tools)
            mins = int((time.monotonic() - start) // 60)
            lines = "\n".join(f"- {t}" for t in new[-8:]) or "- （思考中）"
            await self.reply(f"⏳ 已运行 {mins} 分钟，最近动作：\n{lines}")

    # ------------------------------------------------------------ messages
    async def on_feishu_event(self, ev: dict) -> None:
        mid = ev.get("message_id") or ev.get("id")
        if mid in self.seen:
            return
        self.seen.append(mid)
        sender = ev.get("sender_id", "")
        if ev.get("sender_type") != "user" or ev.get("chat_type") != "p2p":
            return
        if sender not in self.cfg.allowed_open_ids:
            log.warning("ignored message from non-allowed sender %s", sender)
            return
        # First thing: acknowledge with a reaction (in the background, so it never delays the turn).
        t = asyncio.create_task(self.feishu.react(mid))
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        if ev.get("chat_id") and ev["chat_id"] != self.state.chat_id:
            self.state.chat_id = ev["chat_id"]
            self.state.save()
        mtype = ev.get("message_type")
        if mtype not in ("text", "post", "image"):
            await self.reply("暂时只支持文字和图片消息。")
            return
        text = (ev.get("content") or "").strip()
        refs = [(mid, k) for k in IMG_KEY.findall(text)]
        if mtype == "image" and not refs:
            log.warning("image message without a recognisable key: %s", json.dumps(ev, ensure_ascii=False)[:500])
        quoted_id = ev.get("reply_to") or ev.get("root_id")
        if quoted_id and quoted_id != mid:
            quote = await self.quote_block(quoted_id)
            if quote:
                refs = [(quoted_id, k) for k in IMG_KEY.findall(quote)] + refs
                text = f"{quote}\n\n{text}"
        images: list[dict] = []
        if refs:
            text, images, failed = await self.fetch_images(text, refs)
            if failed:
                await self.reply(f"⚠️ {len(failed)} 张图片下载失败，kiro 看不到它们：{', '.join(failed)}")
        await self.handle_text(text, images)

    async def quote_block(self, quoted_id: str) -> str:
        """Render the quoted message as a '> ' block; empty string if it can't be fetched."""
        msg = await self.feishu.get_message(quoted_id)
        if not msg:
            return "> 引用了一条消息（内容获取失败）"
        sender = msg.get("sender", {})
        who = "kiro 的回复" if sender.get("sender_type") == "app" else f"{sender.get('name') or '用户'}的消息"
        body = (msg.get("content") or "").strip()
        if len(body) > QUOTE_LIMIT:
            body = body[:QUOTE_LIMIT] + "…（已截断）"
        lines = "\n".join("> " + ln for ln in body.splitlines()) or "> （空）"
        return f"> 引用 {who}（{msg.get('create_time', '')}）：\n{lines}"

    async def fetch_images(self, text: str, refs: list[tuple[str, str]]) -> tuple[str, list[dict], list[str]]:
        """Download (message_id, image_key) pairs; replace placeholders with [图片 N]."""
        images, failed = [], []
        for mid, key in dict.fromkeys(refs):  # dedupe, keep order
            img = await self.feishu.download_image(mid, key)
            if img:
                images.append(img)
                label = f"[图片 {len(images)}]"
            else:
                failed.append(key)
                label = "[图片下载失败]"
            text = re.sub(r"!\[[^\]]*\]\(" + re.escape(key) + r"\)", label, text)
            text = text.replace(key, label)
        if not text.strip():
            text = "（见图片）"
        return text.strip(), images, failed

    async def handle_text(self, text: str, images: list[dict] | None = None) -> None:
        images = images or []
        if not text and not images:
            return
        if text.startswith("/") and not images:
            cmd, _, arg = text.partition(" ")
            if await self.command(cmd.lower(), arg.strip()):
                return
        self.queue.put_nowait((text, images))
        if self.turn_active or self.queue.qsize() > 1:
            await self.reply(f"📥 已排队（前面还有 {self.queue.qsize() - 1 + int(self.turn_active)} 条）")

    async def command(self, cmd: str, arg: str) -> bool:
        """Return True if handled; unknown /commands fall through to kiro."""
        if cmd in ("/help", "/h"):
            await self.reply(HELP)
        elif cmd == "/status":
            holder = "💻 电脑终端" if self.terminal_holds() else "📱 飞书"
            await self.reply(
                f"- 会话：`{self.state.session_id or '（未创建）'}`\n- 目录：`{self.state.cwd or expand(self.cfg.default_cwd)}`\n"
                f"- 占用方：{holder}\n- 任务：{'运行中' if self.turn_active else '空闲'}，排队 {self.queue.qsize()} 条\n"
                f"- 默认目录：`{expand(self.cfg.default_cwd)}`")
        elif cmd == "/stop":
            dropped = 0
            while not self.queue.empty():
                self.queue.get_nowait()
                dropped += 1
            if self.turn_active and self.acp:
                await self.acp.cancel(self.state.session_id)
            await self.reply(f"🛑 已中断{'当前任务' if self.turn_active else '（没有运行中的任务）'}，清空排队 {dropped} 条")
        elif cmd == "/kick":
            if not self.terminal_holds():
                await self.reply("电脑上没有占用会话。")
            else:
                os.kill(self.state.terminal_pid, signal.SIGTERM)
                await self.reply("已通知电脑上的 ktake 退出，稍后即可在飞书继续。")
        elif cmd == "/dirs":
            lines = [f"- `{k}` → `{v}`" for k, v in sorted(self.cfg.dirs.items())]
            await self.reply("**常用目录**\n" + ("\n".join(lines) or "（无）"))
        elif cmd == "/dir":
            await self.dir_command(arg)
        elif cmd in ("/new", "/cd", "/attach", "/default"):
            await self.session_command(cmd, arg)
        else:
            return False
        return True

    async def dir_command(self, arg: str) -> None:
        action, _, rest = arg.partition(" ")
        name, _, path = rest.strip().partition(" ")
        if action == "add" and name and path.strip():
            full = expand(path.strip())
            if not os.path.isdir(full):
                await self.reply(f"目录不存在：`{full}`")
                return
            self.cfg.dirs[name] = full
            self.cfg.save()
            await self.reply(f"已添加 `{name}` → `{full}`")
        elif action == "rm" and name:
            if self.cfg.dirs.pop(name, None) is None:
                await self.reply(f"没有别名 `{name}`")
                return
            self.cfg.save()
            await self.reply(f"已删除 `{name}`")
        else:
            await self.reply("用法：`/dir add <别名> <路径>` 或 `/dir rm <别名>`")

    async def session_command(self, cmd: str, arg: str) -> None:
        if cmd == "/default":
            path = self.cfg.resolve_dir(arg) if arg else ""
            if not path or not os.path.isdir(path):
                await self.reply(f"目录不存在：`{arg}`")
                return
            self.cfg.default_cwd = path
            self.cfg.save()
            await self.reply(f"默认目录已设为 `{path}`（下次 `/new` 生效）")
            return
        if cmd == "/cd" and not arg:
            await self.reply("用法：`/cd <目录>`")
            return
        if self.turn_active or self.terminal_holds():
            await self.reply("当前有任务在跑或电脑上正在使用，先 `/stop` 或退出终端。")
            return
        async with self.turn_lock:
            if cmd == "/attach":
                if not arg:
                    await self.reply("用法：`/attach <session_id>`")
                    return
                cwd = find_session_cwd(arg)
                if not cwd:
                    await self.reply(f"找不到会话 `{arg}`")
                    return
                await self.release_acp()
                self.state.session_id, self.state.cwd = arg, cwd
            else:
                path = self.cfg.resolve_dir(arg)
                if not os.path.isdir(path):
                    await self.reply(f"目录不存在：`{path}`")
                    return
                await self.release_acp()
                self.state.session_id, self.state.cwd = "", path
            self.state.save()
            await self.ensure_session()
        await self.reply(f"✅ 会话 `{self.state.session_id}`\n目录 `{self.state.cwd}`")

    # ---------------------------------------------------- control socket
    async def on_control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = json.loads(await reader.readline() or b"{}")
            resp = await self.control(req)
        except Exception as e:
            log.exception("control request failed")
            resp = {"ok": False, "error": str(e)}
        writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())
        await writer.drain()
        writer.close()

    async def control(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "status":
            return {"ok": True, "state": self.state.__dict__, "turn_active": self.turn_active,
                    "queued": self.queue.qsize()}
        if cmd == "acquire":
            pid = int(req.get("pid", 0))
            if self.terminal_holds() and self.state.terminal_pid != pid:
                return {"ok": False, "error": f"已被另一个终端占用（pid {self.state.terminal_pid}）"}
            if self.turn_active:
                if not req.get("force"):
                    return {"ok": False, "busy": True, "error": "飞书那边有任务正在运行"}
                await self.acp.cancel(self.state.session_id)
            async with self.turn_lock:
                if not self.state.session_id:
                    await self.ensure_session()
                await self.release_acp()
                self.state.holder, self.state.terminal_pid = "terminal", pid
                self.state.save()
            if self.state.chat_id:
                await self.reply("💻 会话已在电脑上接管，飞书消息暂停转发。")
            return {"ok": True, "session_id": self.state.session_id, "cwd": self.state.cwd}
        if cmd == "release":
            if self.state.holder == "terminal" and self.state.terminal_pid == int(req.get("pid", 0)):
                self.state.holder, self.state.terminal_pid = "feishu", 0
                self.state.save()
                if self.state.chat_id:
                    await self.reply("📱 电脑端已退出，可以在飞书继续对话。")
            return {"ok": True}
        if cmd == "inject":  # local testing: behave as if the owner sent this text
            await self.handle_text(req.get("text", ""))
            return {"ok": True}
        return {"ok": False, "error": f"unknown cmd {cmd}"}

    # ---------------------------------------------------------------- run
    async def serve(self) -> None:
        if not self.cfg.allowed_open_ids:
            raise SystemExit("config.allowed_open_ids 为空，先运行 `ctriterm init`")
        if SOCK_PATH.exists():
            SOCK_PATH.unlink()
        server = await asyncio.start_unix_server(self.on_control, path=str(SOCK_PATH))
        os.chmod(SOCK_PATH, 0o600)
        caff = None
        if self.cfg.caffeinate:
            caff = await asyncio.create_subprocess_exec("caffeinate", "-i", "-w", str(os.getpid()))
        log.info("bridge up: session=%s cwd=%s holder=%s", self.state.session_id, self.state.cwd, self.state.holder)
        tasks = [asyncio.create_task(self.worker())]
        if os.environ.get("CTRITERM_NO_FEISHU") != "1":
            tasks.append(asyncio.create_task(self.feishu.consume(self.on_feishu_event)))
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        log.info("shutting down")
        try:
            await asyncio.wait_for(self._cleanup(tasks, server, caff), 10)
        except asyncio.TimeoutError:
            log.error("cleanup timed out after 10s; forcing exit")
            SOCK_PATH.unlink(missing_ok=True)
            os._exit(1)

    async def _cleanup(self, tasks, server, caff) -> None:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.release_acp()
        server.close()
        if caff and caff.returncode is None:
            caff.terminate()
        SOCK_PATH.unlink(missing_ok=True)
        log.info("stopped")
