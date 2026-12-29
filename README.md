# ctriterm

Use one [kiro-cli](https://kiro.dev) session from both Feishu (飞书) and your terminal.

Leave your Mac running and talk to kiro from your phone through a Feishu bot. When you get back to your desk, run `ktake` in iTerm2 (or any terminal) and keep working in the **same session**, with full context. Exit kiro and Feishu picks the session back up.

```
飞书私聊 ──长连接──▶ lark-cli event consume ──▶ ctriterm bridge ──ACP──▶ kiro-cli acp
                                                    ▲                        │
                                     ctl.sock       │                 ~/.kiro/sessions
                                                    │                        │
                         iTerm2: ktake ─────────────┘──▶ kiro-cli chat --resume-id <sid>
```

## Why it works

`kiro-cli acp` (v3 engine) and `kiro-cli chat` store sessions in the same place (`~/.kiro/sessions/`), so a session created over ACP can be resumed with `kiro-cli chat --resume-id`, and vice versa. ctriterm makes sure only one side holds the session at a time.

## Requirements

- macOS, Python ≥ 3.11
- `kiro-cli` (tested with 3.14), logged in
- [`lark-cli`](https://github.com/larksuite/cli) configured with a Feishu app that has:
  - bot capability, long-connection event subscription for `im.message.receive_v1`
  - permissions to send and update messages (interactive cards), add reactions, read messages and download message resources
- No public IP needed: the bot uses Feishu's WebSocket long connection.

> Only one long-connection client per Feishu app should be running. If another bridge (e.g. kiro2chat) uses the same app, stop it first, otherwise messages are delivered to one of them at random.

## Install

```bash
git clone git@github.com:weirwei/ctriterm.git
cd ctriterm
uv tool install -e .          # installs `ctriterm` and `ktake`
ctriterm init --default-cwd ~ # owner open_id is read from `lark-cli auth status`
```

Run the bridge (detached):

```bash
cd ~ && nohup ctriterm serve > ~/.ctriterm/serve.out 2>&1 < /dev/null &
```

Stop it with `pkill -TERM -f 'ctriterm serve'`. The bridge runs `caffeinate -i` while alive so the Mac doesn't idle-sleep (closing the lid still sleeps).

## Usage

### In Feishu (private chat with the bot)

Any text is sent to kiro. Images and quoted replies are forwarded too. A forwarded chat record is held until your next message and sent along with it. Each message gets an "OnIt" reaction as soon as it is received.

Each turn is shown as one interactive card that updates while kiro works:

- **💭 思考** and **🔧 工具调用** collapsible panels at the top, collapsed by default. The tool panel lists each call with its status (⏳ / ✅ / ❌) and command or path.
- The reply below them.
- A status line at the bottom: `⏳ 运行中 · elapsed · current tool`, then `✅ 完成 · elapsed`, followed by the session's short ID (for `ktake <short ID>`).

The card refreshes about every 2 s when something changes and every 15 s otherwise. Replies longer than about 12,000 characters continue in follow-up messages.

Tip: configure the bot's custom menu with the "send text message" action (e.g. `/status`, `/cd github`) for one-tap commands on mobile.

| Command | What it does |
|---|---|
| `/help` | List commands |
| `/status` | Current session, directory, who holds it, queue |
| `/new [dir\|alias]` | New session in a directory (default dir if omitted) |
| `/cd <dir\|alias>` | Switch working directory (starts a new session) |
| `/attach <id\|short id>` | Attach to an existing kiro session, e.g. one started in the terminal |
| `/default <dir\|alias>` | Set the default directory |
| `/dirs` | List directory aliases |
| `/dir add <alias> <path>` / `/dir rm <alias>` | Manage aliases |
| `/日报 [notes]` | Draft today's daily report (see below); with notes, revise today's draft |
| `/stop` | Cancel the running task and clear the queue |
| `/kick` | Take the session back from the terminal. If the terminal has rewound onto a forked session since `ktake`, it is left running; otherwise its kiro is closed |

Unknown `/commands` are passed through to kiro.

### Daily report (`/日报`)

`/日报` drafts today's report in a separate kiro session (your chat session is untouched), shown as a live card. The draft then arrives as one message per 汇报 field (今日总结, 明日计划, 需要协调与帮助 when not empty), written as nested lists, so each can be copied into its own box in Feishu 汇报 (汇报 has no submit API, so ctriterm only writes the draft).

Material, all gathered locally:

- your last report card in `report_chat_id` (read as you; it sets the format and the item list)
- kiro sessions touched today: title, directory, your prompts, last conclusion (report sessions excluded)
- today's git commits by the repo's `user.email`, in the repos of those sessions and under `report_git_roots`
- messages you sent in Feishu today (needs the `search:message` user scope; skipped with a notice otherwise; `report_exclude_chats` are never included)

`/日报 <notes>` revises today's draft in the same session, e.g. `/日报 项目协作那条改成已发布`. Config keys: `report_chat_id`, `report_title` (e.g. `张三的日报`), `report_git_roots`, `report_exclude_chats`.

### In the terminal

```bash
ktake            # take over Feishu's current session
ktake d88e9637   # resume any session by its short ID (shown at the bottom of every reply card)
ktake --force    # cancel a running Feishu task first
```

`ktake` works from any directory: kiro is always started in the session's own working directory.

- Taking over Feishu's current session locks it: Feishu messages get an "in use on the computer" notice until you quit kiro, then the session goes back to Feishu.
- Resuming a different (historical) session leaves Feishu alone; both sessions run side by side. Use `/attach <short ID>` in Feishu to continue that session there later.

### Local testing

```bash
CTRITERM_HOME=/tmp/ctri-test CTRITERM_DRY_SEND=1 CTRITERM_NO_FEISHU=1 ctriterm serve
ctriterm inject "hello"   # (same CTRITERM_HOME) simulate a Feishu message
ctriterm status
```

## Files

| Path | Content |
|---|---|
| `~/.ctriterm/config.json` | `allowed_open_ids`, `default_cwd`, `dirs`, binary paths |
| `~/.ctriterm/state.json` | chat id, current session id and cwd, holder |
| `~/.ctriterm/bridge.log` | log |
| `~/.ctriterm/media/` | downloaded images |
| `~/.ctriterm/ctl.sock` | control socket used by `ktake` (mode 0600) |

## Security

- **Every tool call is auto-approved.** Anyone who can message the bot as an allowed user can run commands on your Mac. Only open_ids in `allowed_open_ids` are accepted, and only in private chats.
- The bridge never uses v2-only `kiro-cli acp` flags (such as `--trust-all-tools`), because those switch to the v2 engine whose sessions can't be shared with `kiro-cli chat`.

## Limitations

- The reply text appears when each message finishes, not token by token.
- Text, rich text, images and forwarded chat records; file attachments are not forwarded yet.
- Quoted replies resolve one level only.
- If you switch sessions inside the terminal kiro (`/chat new`), Feishu stays on the old one; use `/attach`.
- No launchd service yet; start `ctriterm serve` yourself after a reboot.
