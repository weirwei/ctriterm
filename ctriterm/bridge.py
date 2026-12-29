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
from .card import TurnView, card_json
from .config import (HOME, SOCK_PATH, Config, State, expand, find_session_cwd, forks_since, pid_alive,
                     resolve_session, short_id)
from .feishu import Feishu
from .report import collect as collect_report, split_sections

log = logging.getLogger("ctriterm.bridge")

HELP = """**ctriterm 指令**
- 直接发文字：发给 kiro
- `/status`：当前会话、目录、占用方
- `/new [目录或别名]`：在目录（默认目录）新开会话
- `/cd <目录或别名>`：切换工作目录（会新开会话）
- `/dirs`：列出常用目录别名
- `/dir add <别名> <路径>`、`/dir rm <别名>`：增删别名
- `/attach <会话ID或短ID>`：接上一个已有会话（短 ID 见每张卡片底部）
- `/default <目录>`：设置默认目录
- `/日报 [修改意见]`：生成今天的日报草稿；今天已有草稿时，带意见就是修改
- `/stop`：中断正在跑的任务并清空排队
- `/kick`：把电脑上 ktake 打开的会话关掉，收回到飞书
电脑上接管：在终端执行 `ktake`（当前会话）或 `ktake <短ID>`（任意历史会话）"""

IMG_KEY = re.compile(r"img_v\d+_[A-Za-z0-9_\-]+|img_[A-Za-z0-9_\-]{8,}")
QUOTE_LIMIT = 2000     # characters of a quoted message passed to kiro
FORWARD_LIMIT = 8000   # characters of a forwarded chat record passed to kiro


def quote_lines(body: str, limit: int) -> str:
    if len(body) > limit:
        body = body[:limit] + "…（已截断）"
    return "\n".join("> " + ln for ln in body.splitlines()) or "> （空）"
CARD_EVERY = 2   # seconds between card refreshes when something changed
CARD_TICK = 15   # seconds between refreshes just to advance the timer
REPORT_DIR = HOME / "report"  # cwd of the report-drafting sessions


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
        self.view: TurnView | None = None
        self.pending_forwards: list[tuple[str, str]] = []  # (message_id, quoted block)
        self.report_lock = asyncio.Lock()
        self._bg: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ util
    @property
    def owner(self) -> str:
        return self.cfg.allowed_open_ids[0] if self.cfg.allowed_open_ids else ""

    async def reply(self, text: str) -> None:
        await self.feishu.send(self.state.chat_id, text, user_id=self.owner)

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
        if self.view:
            self.view.apply(update)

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
            view = self.view = TurnView(session_id=self.state.session_id)
            self.turn_active = True
            try:
                ok, _ = await self.card_turn(self.acp, self.state.session_id, text, images, view)
            finally:
                self.turn_active = False
                self.view = None
            if not ok:
                await self.release_acp()

    async def card_turn(self, client: AcpClient, sid: str, text: str, images: list[dict] | None,
                        view: TurnView, final_body: str | None = None) -> tuple[bool, str]:
        """Run one prompt on `client`, shown as a live card. Returns (ok, reply text).
        `final_body`, if given, replaces the reply text in the finished card."""
        card_id = await self.feishu.send_card(self.state.chat_id, card_json(view.render()[0]), self.owner)
        done = asyncio.Event()
        updater = asyncio.create_task(self._card_updater(card_id, view, done)) if card_id else None
        ok = True
        try:
            stop = await client.prompt(sid, text, images)
            if stop and stop != "end_turn":
                view.footer = f"⚠️ 已结束（{stop}）· {view.elapsed()}"
        except AcpError as e:
            ok = False
            view.footer = f"❌ kiro 出错 · {view.elapsed()}"
            view.body.append(f"\n\n❌ kiro 出错：{e}")
        finally:
            view.done = True
            done.set()
            if updater:
                await updater
        reply_text = view.body_text
        if ok and final_body is not None:
            view.body = [final_body]
        card, overflow = view.render()
        if not card_id or not await self.feishu.update_card(card_id, card_json(card)):
            # No card (send or update failed): fall back to a plain message.
            if final_body is None:
                await self.reply(reply_text or "（空回复）")
            return ok, reply_text
        for chunk in overflow:
            await self.reply(chunk)
        return ok, reply_text

    async def _card_updater(self, card_id: str, view: TurnView, done: asyncio.Event) -> None:
        """Refresh the running card: on changes every CARD_EVERY s, and the timer every CARD_TICK s."""
        last = time.monotonic()
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), CARD_EVERY)
                return
            except asyncio.TimeoutError:
                pass
            if view.dirty or time.monotonic() - last >= CARD_TICK:
                view.dirty = False
                last = time.monotonic()
                await self.feishu.update_card(card_id, card_json(view.render()[0]))

    # ------------------------------------------------------------- report
    async def report(self, arg: str) -> None:
        """/日报 drafts today's report in a separate kiro session; `/日报 <意见>` revises today's draft."""
        if self.report_lock.locked():
            await self.reply("日报正在生成，稍等。")
            return
        async with self.report_lock:
            today = time.strftime("%Y-%m-%d")
            revise = bool(arg) and self.state.report_date == today and bool(self.state.report_session_id)
            view = TurnView()
            client = AcpClient(self.cfg.kiro_cli, on_update=view.apply)
            try:
                await client.start()
                if revise:
                    sid = self.state.report_session_id
                    await client.load_session(sid, str(REPORT_DIR))
                    prompt = f"按下面的意见修改日报，按原来的输出格式（三个段标记 + 多级列表）输出修改后的完整日报：\n{arg}"
                else:
                    await self.reply("📝 正在收集今天的素材（kiro 会话、git 提交、飞书消息）…")
                    exclude = set(self.state.report_sessions)
                    prompt, notes = await collect_report(self.cfg, self.owner, exclude, (self.state.chat_id,))
                    if arg:
                        prompt += f"\n\n## 额外要求\n{arg}"
                    if notes:
                        await self.reply("⚠️ " + "；".join(notes))
                    REPORT_DIR.mkdir(parents=True, exist_ok=True)
                    sid = await client.new_session(str(REPORT_DIR))
                    self.state.report_session_id, self.state.report_date = sid, today
                    self.state.report_sessions = (self.state.report_sessions + [sid])[-50:]
                    self.state.save()
                view.session_id = sid
                ok, draft = await self.card_turn(client, sid, prompt, None, view, final_body="📝 日报草稿已生成")
                sections = split_sections(draft) if ok else []
                if sections:
                    order = "、".join(name or "日报" for name, _ in sections)
                    await self.reply(f"📝 下面 {len(sections)} 条依次是：{order}。每条复制后贴进汇报对应的框。\n"
                                     "要修改就发 `/日报 <修改意见>`，例如 `/日报 项目协作那条改成已发布`。")
                    for _, body in sections:
                        await self.feishu.send(self.state.chat_id, body, self.owner)
            except Exception as e:
                log.exception("report failed")
                await self.reply(f"❌ 日报生成失败：{e}")
            finally:
                await client.stop()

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
        if mtype == "merge_forward":
            await self.stash_forward(mid, (ev.get("content") or "").strip())
            return
        if mtype not in ("text", "post", "image"):
            await self.reply("暂时只支持文字、图片和聊天记录。")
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
        if self.pending_forwards and not text.startswith("/"):
            # Forwarded chat records sent just before this message go along with it.
            for fmid, block in self.pending_forwards:
                refs = [(fmid, k) for k in IMG_KEY.findall(block)] + refs
            text = "\n\n".join(b for _, b in self.pending_forwards) + "\n\n" + text
            self.pending_forwards.clear()
        images: list[dict] = []
        if refs:
            text, images, failed = await self.fetch_images(text, refs)
            if failed:
                await self.reply(f"⚠️ {len(failed)} 张图片下载失败，kiro 看不到它们：{', '.join(failed)}")
        await self.handle_text(text, images)

    async def stash_forward(self, mid: str, content: str) -> None:
        """Hold a forwarded chat record until the next message, which carries the question."""
        if "forwarded_messages" not in content:
            msg = await self.feishu.get_message(mid)
            content = (msg or {}).get("content", "").strip() or content
        if not content:
            await self.reply("⚠️ 聊天记录内容获取失败。")
            return
        n_msgs = len(re.findall(r"^\[\d{4}-\d\d-\d\dT", content, flags=re.M))
        n_imgs = len(set(IMG_KEY.findall(content)))
        self.pending_forwards.append((mid, "> 转发的聊天记录：\n" + quote_lines(content, FORWARD_LIMIT)))
        await self.reply(f"📎 已收到聊天记录（{n_msgs} 条消息，{n_imgs} 张图片）。请接着发你的问题，会和记录一起交给 kiro。")

    async def quote_block(self, quoted_id: str) -> str:
        """Render the quoted message as a '> ' block; empty string if it can't be fetched."""
        msg = await self.feishu.get_message(quoted_id)
        if not msg:
            return "> 引用了一条消息（内容获取失败）"
        sender = msg.get("sender", {})
        who = "kiro 的回复" if sender.get("sender_type") == "app" else f"{sender.get('name') or '用户'}的消息"
        if msg.get("msg_type") == "merge_forward":
            who, limit = "聊天记录", FORWARD_LIMIT
        else:
            limit = QUOTE_LIMIT
        lines = quote_lines((msg.get("content") or "").strip(), limit)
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
            k = re.escape(key)
            text = re.sub(r"!\[[^\]]*\]\(" + k + r"\)|\[Image:\s*" + k + r"\s*\]", label, text)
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
            dropped = len(self.pending_forwards)
            self.pending_forwards.clear()
            while not self.queue.empty():
                self.queue.get_nowait()
                dropped += 1
            if self.turn_active and self.acp:
                await self.acp.cancel(self.state.session_id)
            await self.reply(f"🛑 已中断{'当前任务' if self.turn_active else '（没有运行中的任务）'}，清空排队 {dropped} 条")
        elif cmd == "/kick":
            if not self.terminal_holds():
                await self.reply("电脑上没有占用会话。")
            elif self.state.acquired_at and (forks := forks_since(self.state.session_id, self.state.acquired_at)):
                # The terminal rewound onto a forked session, so it no longer uses Feishu's
                # session: release the lock and leave the terminal running.
                self.state.holder, self.state.terminal_pid, self.state.acquired_at = "feishu", 0, 0.0
                self.state.save()
                log.info("kick: terminal moved to fork %s; released without killing", forks[0])
                await self.reply(f"🔀 终端已 rewind 到新会话 `{short_id(forks[0])}`，不再占用飞书的会话 "
                                 f"`{short_id(self.state.session_id)}`。已收回，终端不受影响。")
            else:
                os.kill(self.state.terminal_pid, signal.SIGTERM)
                await self.reply("已通知电脑上的 ktake 退出，稍后即可在飞书继续。")
        elif cmd in ("/日报", "/report"):
            t = asyncio.create_task(self.report(arg))  # in the background: chatting stays available
            self._bg.add(t)
            t.add_done_callback(self._bg.discard)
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
                    await self.reply("用法：`/attach <会话ID或短ID>`")
                    return
                matches = resolve_session(arg)
                if len(matches) != 1:
                    await self.reply(f"找不到会话 `{arg}`" if not matches else
                                     "匹配到多个会话，请多输几位：\n" + "\n".join(f"- `{m}`" for m in matches[:10]))
                    return
                arg = matches[0]
                cwd = find_session_cwd(arg)
                if not cwd:
                    await self.reply(f"会话 `{arg}` 没有记录工作目录")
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
        await self.reply(f"✅ 会话 `{short_id(self.state.session_id)}`（{self.state.session_id}）\n目录 `{self.state.cwd}`")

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
                self.state.acquired_at = time.time()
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
