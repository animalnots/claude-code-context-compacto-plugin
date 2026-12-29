#!/usr/bin/env python3
"""SessionStart hook: post-install notice + resume-daemon keepalive.

Claude Code has no true "post-install" hook, so this fires on SessionStart and
shows a single `systemMessage` (a user-visible field) the first time it runs on
a machine that has no precompact config yet — i.e. a fresh install. Returning
users (who already have ~/.claude/precompact.conf) and subsequent sessions are
skipped via a marker file.

It also revives compacto-resume-daemon.sh if it died (the daemon is a plain
foreground process; an OOM kill or closed pane takes it out silently and every
auto-compact/resume stops until someone notices). Every new session checks the
daemon's own lock and respawns it when dead — announcing the restart, so deaths
are visible instead of silent. Between two new sessions, handoff.py does.

On /resume and /clear it drops what the pane's last session left for the daemon,
its size (<key>.ctx) and a compaction Claude Code asked for there
(<key>.compactwant), or the daemon could compact this session for that one. When
the daemon typed the /resume (<key>.resumewant), it has dropped both itself.

It is intentionally bulletproof: stdin is drained, every error is swallowed, and
it always exits 0, so it can never disrupt session start.
"""
import json
import os
import pathlib
import sys

# A typed /resume runs the new session's status line only after this hook, but the old session's can still run after it too,
# and then the old size is back. /clear and `claude --resume` don't wait: if this drops the new one's instead, the daemon
# waits until the status line runs again.
try:
    payload = json.loads(sys.stdin.read())
    import handoff
    key = handoff.pane_key()
    # A `claude -p` (sdk-cli) or Agent SDK session (sdk-py, sdk-ts) runs beside the one on screen, whose size is still right.
    # The daemon can type its own /resume (.resumewant) again when the fork is already open. That runs this hook again but
    # not the status line, so a size dropped then would be missing until the next reply.
    on_screen = not os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk")
    if (key and on_screen and payload.get("source") in ("resume", "clear")
            and not (handoff.signal_dir() / f"{key}.resumewant").exists()):
        for name in ("ctx", "compactwant"):
            (handoff.signal_dir() / f"{key}.{name}").unlink(missing_ok=True)
except Exception:
    pass

out = {}

try:
    claude_dir = pathlib.Path.home() / ".claude"
    marker = claude_dir / ".cc-notice-shown"
    conf = claude_dir / "precompact.conf"
    # Show once, and only for a fresh install (no config yet). A pre-existing
    # config means a returning user / plugin update, who already knows the tool.
    if not marker.exists() and not conf.exists():
        out["systemMessage"] = (
            "context-compacto active: /compact now keeps the last 25k tokens verbatim "
            "(head=0) and summarizes the middle (sonnet; opus[1m] for oversized middles). "
            "Tune with /cc:end /cc:begin /cc:model200k /cc:model1m, or see /cc:help. After "
            "compacting, load the compressed session in this chat with the printed "
            "`/resume <id>` (or run `/resume` and pick the newest `compact …` entry)."
        )
        claude_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text("shown\n", encoding="utf-8")
except Exception:
    pass


try:
    import handoff
    pid = handoff.start_daemon()
    if pid:
        note = (f"context-compacto: resume daemon was not running — restarted (pid {pid}, "
                f"log {handoff.signal_dir() / 'daemon.log'}).")
        out["systemMessage"] = (out.get("systemMessage", "") + " " + note).strip()
except Exception:
    pass

if out:
    print(json.dumps(out))

sys.exit(0)
