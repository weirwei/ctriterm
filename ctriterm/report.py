"""Daily report (日报) draft: collect today's material and build the prompt for kiro."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger("ctriterm.report")

SESSIONS = Path.home() / ".kiro" / "sessions"
MAX_PROMPTS_PER_SESSION = 6
MAX_PROMPT_CHARS = 300
MAX_REPLY_CHARS = 400
MAX_CHAT_MSGS = 120
MAX_CHAT_CHARS = 200


def today_bounds() -> tuple[dt.datetime, dt.datetime]:
    now = dt.datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, now


def _ts(value: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    except (ValueError, AttributeError):
        return None


# --------------------------------------------------------------- sources
def kiro_sessions(start: dt.datetime, exclude: set[str]) -> list[dict]:
    """Sessions touched today with the user's prompts (and the last reply) from today."""
    out = []
    for meta_path in SESSIONS.glob("*/sess_*/session.json"):
        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            continue
        sid = meta.get("id", "")
        modified = _ts(meta.get("lastModifiedAt", ""))
        cwd = (meta.get("workspacePaths") or [""])[0]
        if sid in exclude or not modified or modified < start or cwd.startswith(("/tmp", "/private/tmp")):
            continue
        prompts, last_reply = [], ""
        try:
            for line in (meta_path.parent / "messages.jsonl").open():
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                when = _ts(msg.get("timestamp", ""))
                if not when or when < start:
                    continue
                p = msg.get("payload", {})
                content = p.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                if p.get("type") == "user":
                    prompts.append(content.strip()[:MAX_PROMPT_CHARS])
                elif p.get("type") == "assistant" and p.get("operationType") != "Reasoning":
                    last_reply = content.strip()
        except FileNotFoundError:
            pass
        if not prompts:
            continue
        out.append({
            "id": sid, "title": meta.get("title", ""), "cwd": cwd,
            "forked": bool(meta.get("parentSessionId")),
            "prompts": prompts[-MAX_PROMPTS_PER_SESSION:],
            "last_reply": last_reply[-MAX_REPLY_CHARS:],
            "modified": modified.strftime("%H:%M"),
        })
    return sorted(out, key=lambda s: s["modified"])


async def _git(*args: str, cwd: str) -> str:
    proc = await asyncio.create_subprocess_exec("git", *args, cwd=cwd,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return out.decode(errors="replace").strip() if proc.returncode == 0 else ""


async def find_repos(roots: list[str], extra_dirs: list[str]) -> list[str]:
    repos: set[str] = set()
    for d in extra_dirs:
        if os.path.isdir(d):
            top = await _git("rev-parse", "--show-toplevel", cwd=d)
            if top:
                repos.add(top)
    for root in roots:
        root = os.path.expanduser(root)
        if not os.path.isdir(root):
            continue
        proc = await asyncio.create_subprocess_exec(
            "find", root, "-maxdepth", "4", "-name", ".git", "-not", "-path", "*/node_modules/*",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
        except asyncio.TimeoutError:
            proc.kill()
            log.warning("repo scan of %s timed out", root)
            continue
        repos.update(str(Path(p).parent) for p in out.decode().split("\n") if p)
    return sorted(repos)


async def git_commits(repos: list[str], start: dt.datetime) -> dict[str, list[str]]:
    """Today's commits authored by the repo's configured user.email, across all branches."""
    since = start.isoformat()
    result: dict[str, list[str]] = {}

    async def one(repo: str) -> None:
        email = await _git("config", "user.email", cwd=repo)
        if not email:
            return
        log_out = await _git("log", "--all", f"--since={since}", f"--author={email}",
                             "--format=%h %s", cwd=repo)
        if log_out:
            result[repo] = list(dict.fromkeys(log_out.splitlines()))[:30]

    await asyncio.gather(*(one(r) for r in repos))
    return dict(sorted(result.items()))


async def _lark(lark_cli: str, *args: str) -> dict:
    proc = await asyncio.create_subprocess_exec(lark_cli, *args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    for blob in (out, err):
        try:
            return json.loads(blob)
        except json.JSONDecodeError:
            continue
    return {"ok": False, "error": {"message": (out or err).decode(errors="replace")[-300:]}}


async def last_report(lark_cli: str, chat_id: str, title: str) -> tuple[str, str]:
    """(time, content) of the latest report card titled `title` in the report group, as the user."""
    d = await _lark(lark_cli, "im", "+chat-messages-list", "--as", "user", "--chat-id", chat_id,
                    "--no-reactions", "--format", "json")
    if not d.get("ok"):
        log.warning("last_report failed: %s", d.get("error"))
        return "", ""
    items = (d.get("data") or {}).get("messages") or (d.get("data") or {}).get("items") or []
    for m in items:  # newest first
        content = m.get("content") or ""
        if f'title="{title}"' in content:
            body = re.sub(r"</?card[^>]*>", "", content).replace("[查看详情]", "").strip()
            return m.get("create_time", ""), body
    return "", ""


async def my_messages(lark_cli: str, open_id: str, start: dt.datetime, end: dt.datetime,
                      exclude_chats: set[str]) -> tuple[list[str], str]:
    """Messages the user sent today, grouped by chat. Returns (lines, problem)."""
    d = await _lark(lark_cli, "im", "+messages-search", "--as", "user", "--sender", open_id,
                    "--start", start.isoformat(timespec="seconds"), "--end", end.isoformat(timespec="seconds"),
                    "--page-size", "50", "--page-all", "--page-limit", "5", "--no-reactions", "--format", "json")
    if not d.get("ok"):
        err = d.get("error") or {}
        if err.get("subtype") == "missing_scope":
            return [], "缺少 search:message 授权，未收集飞书聊天记录"
        return [], f"飞书聊天记录获取失败：{err.get('message', '')[:120]}"
    items = (d.get("data") or {}).get("messages") or (d.get("data") or {}).get("items") or []
    by_chat: dict[str, list[tuple[str, str]]] = {}
    for m in items:
        chat = m.get("chat_id", "")
        if chat in exclude_chats or m.get("msg_type") in ("interactive", "sticker"):
            continue
        text = re.sub(r"!\[[^\]]*\]\(img_[^)]*\)|\[Image:\s*img_[^\]]*\]", "[图片]", m.get("content") or "")
        text = text.replace("[Sticker]", "").strip().replace("\n", " ")
        if not text or text == "[图片]":
            continue
        by_chat.setdefault(chat, []).append((str(m.get("create_time", "")), text[:MAX_CHAT_CHARS]))
    lines, n = [], 0
    # chats in order of first activity; messages oldest first (search results are not time-ordered)
    for i, (chat, msgs) in enumerate(sorted(by_chat.items(), key=lambda kv: min(t for t, _ in kv[1])), 1):
        lines.append(f"- 会话 {i}（{len(msgs)} 条）")
        for when, text in sorted(msgs):
            if n >= MAX_CHAT_MSGS:
                break
            lines.append(f"  [{when[-5:]}] {text}")
            n += 1
    return lines, ""


# ---------------------------------------------------------------- prompt
async def collect(cfg, owner_open_id: str, exclude_sessions: set[str],
                  bot_chats: tuple[str, ...] = ()) -> tuple[str, list[str]]:
    """Build the drafting prompt. Returns (prompt, notes about missing material).
    `bot_chats` (the chat with this bot) are skipped: those messages are already in the kiro sessions."""
    start, end = today_bounds()
    notes: list[str] = []
    sessions = kiro_sessions(start, exclude_sessions)
    repos = await find_repos(cfg.report_git_roots, [s["cwd"] for s in sessions])
    commits, (prev_time, prev), (chat_lines, chat_problem) = await asyncio.gather(
        git_commits(repos, start),
        last_report(cfg.lark_cli, cfg.report_chat_id, cfg.report_title),
        my_messages(cfg.lark_cli, owner_open_id, start, end, {cfg.report_chat_id, *cfg.report_exclude_chats, *bot_chats}),
    )
    if chat_problem:
        notes.append(chat_problem)
    if not prev:
        notes.append("没找到上一份日报，格式按默认模板")

    parts = [f"# 今天是 {start:%Y-%m-%d %A}，请帮我写今天的日报草稿。", ""]
    parts += ["## 上一份日报（格式和条目以它为准）", f"提交时间：{prev_time}", prev or "（无）", ""]
    parts.append("## 今天的 kiro 会话（我和 AI 一起做的事）")
    for s in sessions:
        tag = "（rewind 分支）" if s["forked"] else ""
        parts.append(f"### {s['modified']} {s['title']}{tag}  目录：{s['cwd']}")
        parts += [f"- 我：{p}" for p in s["prompts"]]
        if s["last_reply"]:
            parts.append(f"- 最后的结论：{s['last_reply']}")
    if not sessions:
        parts.append("（无）")
    parts += ["", "## 今天的 git 提交"]
    for repo, lines in commits.items():
        parts.append(f"- {repo}")
        parts += [f"  - {line}" for line in lines]
    if not commits:
        parts.append("（无）")
    parts += ["", "## 今天我在飞书发的消息（按会话分组，会话名称不可见；这些是沟通记录，能反映答疑、对齐需求、跟进反馈等工作）"]
    parts += chat_lines or [f"（{chat_problem or '无'}）"]
    parts += ["", REPORT_RULES]
    return "\n".join(parts), notes


SECTIONS = ("今日总结", "明日计划", "需要协调与帮助")

REPORT_RULES = """## 写作要求
- 内容以上一份日报为底稿（上面的文字是从卡片里抽出来的，列表层级丢了，请按事项之间的从属关系恢复层级）：今天有进展的更新状态或补充子项；今天新出现的事项按同样写法加上；已发布且今天没有动静的条目可以去掉。
- 只写素材里有依据的内容，不要编造进度。拿不准的状态在行尾标「（待确认）」。
- 用业务语言描述做了什么，不写代码细节、文件名、提交哈希、会话 ID。
- 明日计划：延续进行中的事项；需要协调与帮助：素材里没有明确的求助就留空。
- 不要调用任何工具，不要开场白或解释。

## 输出格式（严格遵守，会被程序按段拆开分别粘贴）
三段依次输出，每段以单独一行的段标记开头：【今日总结】【明日计划】【需要协调与帮助】。段标记下面是该段正文，用 Markdown 多级列表：
- 产品名单独一行（如「词元万象」），今日总结里接着一行「进行中：」；这两行是普通文字，不是列表项。
- 一级事项用编号列表「1. 」；它的子事项缩进 4 个空格，也用编号列表「1. 」；再下一层缩进 8 个空格，用「- 」。
- 状态写在事项末尾，和事项之间空一格，如「选题审批总览支持总编审批 已发布」。
- 不要加粗、标题、代码块或表格；某段没有内容时，段标记下面空着。

示例：
【今日总结】
词元万象
进行中：
1. 项目协作 三期 开发中
    1. 我的项目编辑列表补了 IP 列，单元格可以直接改 开发完成
    2. 选题审批总览支持总编审批 开发完成
        - 快速筛选改成审题、内容、精修三种待审批状态
    3. 群消息太多影响日常工作 问题 方案设计中
【明日计划】
词元万象
1. 项目协作 三期
【需要协调与帮助】
"""


def split_sections(draft: str) -> list[tuple[str, str]]:
    """Split the draft on 【段标记】 lines into (section, body); empty bodies dropped.
    Falls back to one unnamed section when no markers are found."""
    parts, current, buf = [], None, []
    for line in draft.splitlines():
        m = re.fullmatch(r"\s*【(.+?)】\s*[:：]?\s*", line)
        if m and m.group(1) in SECTIONS:
            if current is not None:
                parts.append((current, "\n".join(buf).strip()))
            current, buf = m.group(1), []
        else:
            buf.append(line)
    if current is None:
        return [("", draft.strip())] if draft.strip() else []
    parts.append((current, "\n".join(buf).strip()))
    return [(name, body) for name, body in parts if body]
