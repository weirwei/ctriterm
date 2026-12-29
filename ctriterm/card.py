"""Feishu card (JSON 2.0) for one kiro turn: collapsed thinking / tool panels above the reply."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

STATUS_ICON = {"pending": "⏳", "in_progress": "⏳", "completed": "✅", "failed": "❌"}
MAX_TOOLS = 40            # tool lines shown in the panel
MAX_THOUGHT = 3000        # characters of thinking shown
MAX_BODY = 12000          # characters of reply kept in the card; the rest goes to follow-up messages
MAX_DETAIL = 80           # characters of a tool's command/path shown


@dataclass
class Tool:
    title: str
    status: str = "pending"
    detail: str = ""


@dataclass
class TurnView:
    started: float = field(default_factory=time.monotonic)
    tools: dict[str, Tool] = field(default_factory=dict)  # toolCallId -> Tool, insertion ordered
    thought: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    last_msg_id: str = ""
    done: bool = False
    footer: str = ""
    session_id: str = ""
    dirty: bool = False

    # --- ACP updates --------------------------------------------------
    def apply(self, update: dict) -> bool:
        """Fold one session/update into the view; return True (and mark dirty) if it changed."""
        changed = self._apply(update)
        self.dirty = self.dirty or changed
        return changed

    def _apply(self, update: dict) -> bool:
        kind = update.get("sessionUpdate")
        content = update.get("content") or {}
        if kind == "agent_message_chunk" and content.get("type") == "text":
            mid = update.get("_meta", {}).get("kiro", {}).get("messageId", "")
            if self.body and mid and mid != self.last_msg_id:
                self.body.append("\n\n")
            self.last_msg_id = mid or self.last_msg_id
            self.body.append(content.get("text", ""))
            return True
        if kind == "agent_thought_chunk" and content.get("type") == "text":
            self.thought.append(content.get("text", ""))
            return True
        if kind in ("tool_call", "tool_call_update"):
            tid = update.get("toolCallId", "")
            tool = self.tools.get(tid)
            if tool is None:
                tool = self.tools[tid] = Tool(title="tool")
            if update.get("title"):
                tool.title = update["title"].splitlines()[0][:120]
            if update.get("status"):
                tool.status = update["status"]
            raw = update.get("rawInput") or {}
            detail = raw.get("command") or raw.get("path") or raw.get("pattern") or raw.get("query") or ""
            if detail and not tool.detail:
                tool.detail = str(detail).splitlines()[0][:MAX_DETAIL]
            return True
        return False

    @property
    def body_text(self) -> str:
        return "".join(self.body).strip()

    def elapsed(self) -> str:
        s = int(time.monotonic() - self.started)
        return f"{s // 60} 分 {s % 60} 秒" if s >= 60 else f"{s} 秒"

    # --- rendering ----------------------------------------------------
    def render(self) -> tuple[dict, list[str]]:
        """Return (card JSON, overflow reply chunks to send as extra messages)."""
        elements: list[dict] = []
        thought = "".join(self.thought).strip()
        if thought:
            if len(thought) > MAX_THOUGHT:
                thought = "…" + thought[-MAX_THOUGHT:]
            elements.append(panel("💭 思考", [md(thought, size="notation")]))
        if self.tools:
            tools = list(self.tools.values())
            failed = sum(t.status == "failed" for t in tools)
            title = f"🔧 工具调用（{len(tools)} 次{f'，{failed} 次失败' if failed else ''}）"
            lines = []
            if len(tools) > MAX_TOOLS:
                lines.append(f"…前面还有 {len(tools) - MAX_TOOLS} 次")
            for t in tools[-MAX_TOOLS:]:
                line = f"{STATUS_ICON.get(t.status, '•')} {t.title}"
                if t.detail and t.detail != t.title:
                    line += f"  `{t.detail.replace('`', '')}`"
                lines.append(line)
            elements.append(panel(title, [md("\n".join(lines), size="notation")]))

        body, overflow = self.body_text, []
        if len(body) > MAX_BODY:
            cut = body.rfind("\n", 0, MAX_BODY)
            cut = cut if cut > MAX_BODY // 2 else MAX_BODY
            body, rest = body[:cut], body[cut:].lstrip("\n")
            overflow = [rest]
            body += "\n\n_（内容较长，后续部分见下一条消息）_"
        if body:
            elements.append(md(body))
        if self.done:
            status = self.footer or f"✅ 完成 · {self.elapsed()}"
        else:
            running = [t for t in self.tools.values() if t.status in ("pending", "in_progress")]
            doing = f" · {running[-1].title}" if running else ""
            status = f"⏳ 运行中 · {self.elapsed()}{doing}"
        if self.session_id:
            sid = self.session_id.removeprefix("sess_")[:8]
            status += f" · 会话 `{sid}`"
        elements.append(md(status, size="notation", color="grey"))
        summary = (self.body_text[:60] or status).replace("\n", " ")
        card = {
            "schema": "2.0",
            "config": {"update_multi": True, "summary": {"content": summary}},
            "body": {"elements": elements},
        }
        return card, overflow


def md(content: str, size: str = "normal", color: str | None = None) -> dict:
    if color:
        content = f"<font color='{color}'>{content}</font>"
    return {"tag": "markdown", "content": content, "text_size": size}


def panel(title: str, elements: list[dict]) -> dict:
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {
            "title": {"tag": "markdown", "content": title},
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": "4px",
        "padding": "4px 8px 4px 8px",
        "elements": elements,
    }


def card_json(card: dict) -> str:
    return json.dumps(card, ensure_ascii=False)
