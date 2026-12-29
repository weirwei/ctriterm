"""Config and persisted state under ~/.ctriterm/."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

HOME = Path(os.environ.get("CTRITERM_HOME", Path.home() / ".ctriterm"))
CONFIG_PATH = HOME / "config.json"
STATE_PATH = HOME / "state.json"
SOCK_PATH = HOME / "ctl.sock"
LOG_PATH = HOME / "bridge.log"


@dataclass
class Config:
    allowed_open_ids: list[str] = field(default_factory=list)
    default_cwd: str = "~"
    kiro_cli: str = "kiro-cli"
    lark_cli: str = "lark-cli"
    caffeinate: bool = True
    dirs: dict[str, str] = field(default_factory=dict)  # alias -> path
    report_chat_id: str = ""                 # group where daily reports are posted (read for the last report)
    report_title: str = ""                   # card title of your reports, e.g. "张三的日报"
    report_git_roots: list[str] = field(default_factory=list)  # dirs scanned for git repos
    report_exclude_chats: list[str] = field(default_factory=list)  # chats never sent to kiro

    def resolve_dir(self, arg: str) -> str:
        """Alias or path -> absolute path; empty arg means default_cwd."""
        if not arg:
            return expand(self.default_cwd)
        return expand(self.dirs.get(arg, arg))

    @classmethod
    def load(cls) -> "Config":
        data = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self) -> None:
        HOME.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2))


@dataclass
class State:
    chat_id: str = ""            # Feishu p2p chat with the owner
    session_id: str = ""         # kiro session shared between Feishu and terminal
    cwd: str = ""                # working directory the session was created in
    holder: str = "feishu"       # "feishu" | "terminal"
    terminal_pid: int = 0
    acquired_at: float = 0.0     # epoch seconds when the terminal took the session
    report_session_id: str = ""  # today's report-drafting session
    report_date: str = ""
    report_sessions: list[str] = field(default_factory=list)  # excluded from report material

    @classmethod
    def load(cls) -> "State":
        data = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self) -> None:
        HOME.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2))
        tmp.replace(STATE_PATH)


def expand(path: str) -> str:
    return str(Path(os.path.expandvars(os.path.expanduser(path))).resolve())


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def find_session_cwd(session_id: str) -> str | None:
    """Look up the workspace a kiro session was created in (~/.kiro/sessions/*/<id>/session.json)."""
    for meta in (Path.home() / ".kiro" / "sessions").glob(f"*/{session_id}/session.json"):
        try:
            data = json.loads(meta.read_text())
        except Exception:
            continue
        for key in ("workspacePaths", "workspace_paths"):
            paths = data.get(key) or data.get("_meta", {}).get(key)
            if paths:
                return paths[0]
        if data.get("cwd"):
            return data["cwd"]
    return None


def short_id(session_id: str) -> str:
    """sess_d88e9637-8b57-... -> d88e9637"""
    return session_id.removeprefix("sess_")[:8]


def resolve_session(prefix: str) -> list[str]:
    """Full session ids under ~/.kiro/sessions matching a full id or a short prefix."""
    prefix = prefix.strip().removeprefix("sess_")
    if len(prefix) < 4 or not all(c in "0123456789abcdef-" for c in prefix.lower()):
        return []
    found = {d.name for d in (Path.home() / ".kiro" / "sessions").glob(f"*/sess_{prefix.lower()}*") if d.is_dir()}
    return sorted(found)


def forks_since(session_id: str, since: float) -> list[str]:
    """Sessions forked (e.g. by rewind) from session_id, directly or through other forks,
    created at or after `since` (epoch seconds). Newest first."""
    from datetime import datetime
    metas = []
    for meta in (Path.home() / ".kiro" / "sessions").glob(f"*/{session_id}/session.json"):
        for other in meta.parent.parent.glob("sess_*/session.json"):  # forks live in the same workspace dir
            try:
                metas.append(json.loads(other.read_text()))
            except Exception:
                continue
    chain, found, changed = {session_id}, [], True
    while changed:
        changed = False
        for m in metas:
            if m.get("parentSessionId") in chain and m.get("id") not in chain:
                chain.add(m["id"])
                changed = True
                try:
                    created = datetime.fromisoformat(m.get("createdAt", "").replace("Z", "+00:00")).timestamp()
                except ValueError:
                    created = 0
                if created >= since - 5:
                    found.append((created, m["id"]))
    return [sid for _, sid in sorted(found, reverse=True)]
