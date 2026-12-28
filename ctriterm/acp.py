"""Minimal asyncio client for `kiro-cli acp` (Agent Client Protocol over stdio JSON-RPC)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger("ctriterm.acp")

UpdateHandler = Callable[[dict], Awaitable[None] | None]


class AcpError(RuntimeError):
    pass


class AcpClient:
    def __init__(self, kiro_cli: str = "kiro-cli", on_update: UpdateHandler | None = None):
        self.kiro_cli = kiro_cli
        self.on_update = on_update
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self._loading = False  # ignore replayed history during session/load

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        # No v2-only flags here: they would force the v2 engine, whose sessions
        # are not shared with `kiro-cli chat`.
        self.proc = await asyncio.create_subprocess_exec(
            self.kiro_cli, "acp",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=64 * 1024 * 1024,
        )
        self._reader = asyncio.create_task(self._read_loop())
        await self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})

    async def stop(self) -> None:
        if not self.proc:
            return
        if self.proc.returncode is None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 10)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        if self._reader:
            self._reader.cancel()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(AcpError("acp process stopped"))
        self._pending.clear()
        self.proc = None

    async def _write(self, obj: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method: str, params: dict) -> Any:
        rid = self._next_id
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return await fut

    async def notify(self, method: str, params: dict) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                await self._dispatch(msg)
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("acp read loop crashed")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(AcpError("acp process exited"))

    async def _dispatch(self, msg: dict) -> None:
        if "method" in msg and "id" in msg:
            await self._handle_request(msg)
        elif "id" in msg:
            fut = self._pending.pop(msg["id"], None)
            if fut and not fut.done():
                if "error" in msg:
                    fut.set_exception(AcpError(json.dumps(msg["error"], ensure_ascii=False)))
                else:
                    fut.set_result(msg.get("result"))
        elif msg.get("method") == "session/update" and self.on_update and not self._loading:
            update = msg.get("params", {}).get("update", {})
            if update.get("_meta", {}).get("kiro", {}).get("replay"):
                return
            res = self.on_update(update)
            if asyncio.iscoroutine(res):
                await res

    async def _handle_request(self, msg: dict) -> None:
        method = msg["method"]
        if method == "session/request_permission":
            # Policy chosen by the user: allow everything.
            opts = msg.get("params", {}).get("options", [])
            pick = next((o for o in opts if o.get("kind") == "allow_always"), None) \
                or next((o for o in opts if str(o.get("kind", "")).startswith("allow")), None)
            if pick:
                result = {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
            else:
                result = {"outcome": {"outcome": "cancelled"}}
            title = msg.get("params", {}).get("toolCall", {}).get("title", "")
            log.info("auto-approved tool: %s", title[:200])
            await self._write({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        else:
            await self._write({"jsonrpc": "2.0", "id": msg["id"],
                               "error": {"code": -32601, "message": f"method not supported: {method}"}})

    # --- session helpers -------------------------------------------------
    async def new_session(self, cwd: str) -> str:
        res = await self.request("session/new", {"cwd": cwd, "mcpServers": []})
        return res["sessionId"]

    async def load_session(self, session_id: str, cwd: str) -> None:
        self._loading = True
        try:
            await self.request("session/load", {"sessionId": session_id, "cwd": cwd, "mcpServers": []})
        finally:
            self._loading = False

    async def prompt(self, session_id: str, text: str, images: list[dict] | None = None) -> str:
        """images: ACP image blocks {"type": "image", "mimeType": ..., "data": <base64>}."""
        blocks = [{"type": "text", "text": text}] + list(images or [])
        res = await self.request("session/prompt", {"sessionId": session_id, "prompt": blocks})
        return (res or {}).get("stopReason", "")

    async def cancel(self, session_id: str) -> None:
        await self.notify("session/cancel", {"sessionId": session_id})
