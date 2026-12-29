"""Feishu I/O through lark-cli: receive via `event consume`, send via `im +messages-send`."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import signal
from typing import Awaitable, Callable

log = logging.getLogger("ctriterm.feishu")

MAX_CHUNK = 8000  # characters per Feishu message


class Feishu:
    def __init__(self, lark_cli: str = "lark-cli"):
        self.lark_cli = lark_cli
        self.dry_send = os.environ.get("CTRITERM_DRY_SEND") == "1"

    async def consume(self, on_message: Callable[[dict], Awaitable[None]],
                      event_key: str = "im.message.receive_v1") -> None:
        """Run `lark-cli event consume <event_key>` forever, restarting on exit."""
        backoff = 2
        while True:
            proc = await asyncio.create_subprocess_exec(
                self.lark_cli, "event", "consume", event_key, "--as", "bot",
                # stdin must stay open: EOF makes an unbounded consume exit.
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
                # lark-cli is a node wrapper that spawns the real binary; a separate
                # process group lets us signal both on shutdown.
                start_new_session=True,
            )
            stderr_task = asyncio.create_task(self._log_stderr(proc))
            try:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    backoff = 2
                    try:
                        await on_message(event)
                    except Exception:
                        log.exception("message handler failed")
            finally:
                code = await stop_group(proc)
                try:
                    await asyncio.wait_for(stderr_task, 3)
                except asyncio.TimeoutError:
                    stderr_task.cancel()
            log.warning("event consume %s exited (code %s); restarting in %ss", event_key, code, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _log_stderr(self, proc: asyncio.subprocess.Process) -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            log.info("[lark-cli] %s", line.decode(errors="replace").rstrip())

    async def react(self, message_id: str, emoji: str = "OnIt") -> None:
        """Add an emoji reaction to show the message was received; falls back to OK."""
        if self.dry_send or not message_id:
            log.info("[dry-react %s] %s", message_id, emoji)
            return
        for e in (emoji, "OK"):
            code, out, err = await self._run("im", "reactions", "create", "--as", "bot", "--message-id", message_id,
                                             "--data", json.dumps({"reaction_type": {"emoji_type": e}}))
            if code == 0:
                return
            log.warning("react %s failed (%s): %s %s", e, code, out[-300:], err[-300:])

    async def get_message(self, message_id: str) -> dict | None:
        """Fetch one message (content pre-rendered as text) via +messages-mget."""
        code, out, err = await self._run("im", "+messages-mget", "--as", "bot", "--message-ids", message_id,
                                         "--no-reactions", "--format", "json")
        try:
            msgs = json.loads(out)["data"]["messages"]
            return msgs[0] if msgs else None
        except Exception:
            log.warning("get_message %s failed (%s): %s %s", message_id, code, out[-300:], err[-300:])
            return None

    async def download_image(self, message_id: str, key: str) -> dict | None:
        """Download an image of a message into ~/.ctriterm/media; return an ACP image block."""
        from .config import HOME
        media = HOME / "media"
        media.mkdir(parents=True, exist_ok=True)
        name = f"{message_id}_{key}"[:120]
        code, out, err = await self._run("im", "+messages-resources-download", "--as", "bot",
                                         "--message-id", message_id, "--file-key", key, "--type", "image",
                                         "--output", name, cwd=str(media))  # --output must be relative
        if code != 0:
            log.warning("download %s failed (%s): %s %s", key, code, out[-400:], err[-400:])
            return None
        files = sorted(media.glob(name + "*"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            log.warning("download %s: no file written; stdout=%s", key, out[-400:])
            return None
        data = files[0].read_bytes()
        mime = sniff_mime(data)
        if not mime:
            log.warning("download %s: not a recognised image (%s)", key, files[0])
            return None
        log.info("downloaded %s -> %s (%d bytes, %s)", key, files[0].name, len(data), mime)
        return {"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode()}

    async def _run(self, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        """Run lark-cli; retry network failures (exit code 4, e.g. a DNS blip) up to 3 times."""
        for attempt in range(4):
            proc = await asyncio.create_subprocess_exec(
                self.lark_cli, *args, cwd=cwd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await proc.communicate()
            if proc.returncode != 4 or attempt == 3:
                break
            log.warning("lark-cli network error, retrying (%d)", attempt + 1)
            await asyncio.sleep(2 * (attempt + 1))
        return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")

    async def send_card(self, chat_id: str, card_json: str, user_id: str = "") -> str | None:
        """Send an interactive card; return its message_id."""
        target = ["--chat-id", chat_id] if chat_id else (["--user-id", user_id] if user_id else [])
        if self.dry_send or not target:
            log.info("[dry-card %s] %s", chat_id, card_json[:2000])
            return "om_dry"
        code, out, err = await self._run("im", "+messages-send", "--as", "bot", *target,
                                         "--msg-type", "interactive", "--content", card_json)
        try:
            return json.loads(out)["data"]["message_id"]
        except Exception:
            log.error("send card failed (%s): %s %s", code, out[-500:], err[-500:])
            return None

    async def update_card(self, message_id: str, card_json: str) -> bool:
        if self.dry_send or message_id == "om_dry":
            log.info("[dry-update %s] %s", message_id, card_json[:2000])
            return True
        code, out, err = await self._run("api", "PATCH", f"/open-apis/im/v1/messages/{message_id}",
                                         "--as", "bot", "--data", json.dumps({"content": card_json}))
        if code != 0 or '"code": 0' not in out and '"ok": true' not in out:
            log.error("update card failed (%s): %s %s", code, out[-500:], err[-500:])
            return False
        return True

    async def send_text(self, chat_id: str, text: str, user_id: str = "") -> None:
        """Plain-text message (easy to long-press and copy on mobile)."""
        target = ["--chat-id", chat_id] if chat_id else (["--user-id", user_id] if user_id else [])
        for chunk in split_text(text.strip(), MAX_CHUNK):
            if self.dry_send or not target:
                log.info("[dry-text %s] %s", chat_id, chunk)
                continue
            code, out, err = await self._run("im", "+messages-send", "--as", "bot", *target, "--text", chunk)
            if code != 0:
                log.error("send text failed (%s): %s %s", code, out[-500:], err[-500:])

    async def send(self, chat_id: str, text: str, user_id: str = "") -> None:
        """Send to chat_id, or to user_id (open_id) when the chat isn't known yet."""
        target = ["--chat-id", chat_id] if chat_id else (["--user-id", user_id] if user_id else [])
        text = text.strip() or "（空回复）"
        for chunk in split_text(text, MAX_CHUNK):
            if self.dry_send or not target:
                log.info("[dry-send %s] %s", chat_id, chunk)
                print(f"[send -> {chat_id}]\n{chunk}\n", flush=True)
                continue
            code, out, err = await self._run("im", "+messages-send", "--as", "bot", *target, "--markdown", chunk)
            if code != 0:
                log.error("send failed (%s): %s %s", code, out[-500:], err[-500:])


async def stop_group(proc: asyncio.subprocess.Process) -> int | None:
    """Graceful stop for lark-cli: stdin EOF first, then SIGTERM to the whole group. Never SIGKILL."""
    if proc.stdin and not proc.stdin.is_closing():
        proc.stdin.close()
    try:
        return await asyncio.wait_for(proc.wait(), 5)
    except asyncio.TimeoutError:
        pass
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        return await asyncio.wait_for(proc.wait(), 5)
    except asyncio.TimeoutError:
        log.warning("lark-cli pid %s did not exit after SIGTERM", proc.pid)
        return None


def sniff_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def split_text(text: str, size: int) -> list[str]:
    chunks: list[str] = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks
