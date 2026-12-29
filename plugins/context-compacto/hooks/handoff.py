#!/usr/bin/env python3
"""Tracks /compact-handoff runs for the PreCompact guard and the daemon's handoffs.

Claude Code runs this on UserPromptExpansion, PostToolUse, Stop and StopFailure. A handoff starts
when its command is typed, or when Claude runs it with the Skill tool, and has finished only when
that same turn ends with Stop. Every hook event of one turn carries the same prompt_id, including
messages typed and background-task notifications that arrive mid-turn. An interrupted turn fires
no Stop, so a Stop or StopFailure carrying another prompt_id means the handoff's turn was cut short.

The state is one tab-separated line in <signal dir>/<key>.handoff:
  state  session_id  prompt_id  started_epoch  ended_epoch
where state is running, done, aborted or failed. Inside tmux the key is the pane's, as for the
daemon's .ctx and .resume files. Outside tmux it is "s_<session id>", and the file is dropped
once the turn is over, since only the guard reads it there.

Every Stop of a session that keeps a transcript also writes the session id to <key>.hooked, and the
prompt_id of the turn that ended on a second line. The daemon types the handoff command only into
panes that have one, because a session started before this plugin version runs no such hooks, and
after a handoff that never started it waits for a newer one. When the second line names another turn
than the handoff's, a turn ran after the handoff, so the daemon hands off again before compacting, and
in a "=" window the guard refuses a /compact typed by hand until then.
A start inside tmux also writes <key>.transcript, "session_id<TAB>transcript path", for the daemon to
check whether the handoff's request was refused at the context limit (see slim_fork.py).

Past force_handoff_at, the daemon hands off and compacts a pane whatever its window's name, but only
at an idle prompt. So on PostToolUse in a pane it watches, once the pane's exported context reaches
that size, this tells Claude to hand off and end the turn: once a turn, and again each REMIND_STEP
tokens more. <key>.forcenote holds the last such reminder, "session_id<TAB>prompt_id<TAB>context".
It also tells the daemon which session runs there during that session's first turn.
A session whose handoff never started, which the daemon names in <key>.nohandoff, keeps its window's
own rule and is told nothing. Each reminder goes to the daemon's events.log, and so does, at most every
SKIP_LOG_SECS, a turn past that size told nothing because its handoff never started, the daemon's
heartbeat is stale, the daemon drives another tmux server or the call has no prompt_id; <key>.remindskip
holds the last such reason and time.

Config (~/.claude/precompact.conf): handoff_command=<skill or command> (default compact-handoff),
force_handoff_at=<context tokens> (default 800000, 0 = off). The hook always exits 0 and prints
nothing but that reminder, so it can't disturb a turn.

On each of these events it also starts the daemon again if it has died.
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

DEFAULT_COMMAND = "compact-handoff"
# A manual /compact repeated this many seconds after a block is taken as deliberate. The lower
# bound stops a second /compact queued right behind the first from counting as the repeat.
REPEAT_MIN_SECS, REPEAT_MAX_SECS = 5, 120
FIELDS = ("state", "session", "prompt", "started", "ended")
# compacto-resume-daemon.sh falls back to the same number on its own; change both together.
FORCE_HANDOFF_DEFAULT = 800000
REMIND_STEP = 50000
# The daemon rewrites .daemon.lock/heartbeat every poll. Daemons from before 1.5.16 don't, and they
# would never run a compaction left to them, so only a fresh one counts as a daemon that will.
DAEMON_HEARTBEAT_MAX_AGE = 60
SKIP_LOG_SECS = 300
VERSION_DIR = re.compile(r"\d+(\.\d+)*")


def signal_dir():
    return pathlib.Path(os.environ.get("COMPACTO_SIGNAL_DIR")
                        or pathlib.Path.home() / ".claude" / "compacto-signals")


def server_tag():
    """What sets this tmux server's panes apart from another server's, from the socket path in $TMUX: "" for the
    default server, the server pid on psmux, else "tmux-" and the socket name's letters and digits.

    Every server numbers its panes from %0, so a pane key needs this for any server but the default one.
    """
    socket = os.environ.get("TMUX", "").split(",")[0]
    psmux = re.search(r"psmux-(\d+)", socket)
    if psmux:
        return psmux.group(1)
    name = socket.rsplit("/", 1)[-1]
    return "" if name in ("", "default") else "tmux-" + re.sub(r"[^A-Za-z0-9]", "", name)


def pane_key():
    """The daemon's key for this pane, or "" outside tmux."""
    pane = "".join(c for c in os.environ.get("TMUX_PANE", "") if c.isalnum())
    if not pane:
        return ""
    tag = server_tag()
    return f"{tag}_{pane}" if tag else pane


def pane_label():
    """$TMUX_PANE as the daemon's events.log names it: "%N@tmux-<name>" off the default tmux server."""
    pane, tag = os.environ.get("TMUX_PANE", ""), server_tag()
    return f"{pane}@{tag}" if pane and tag.startswith("tmux-") else pane


def state_key(session_id):
    return pane_key() or "s_" + "".join(c for c in session_id if c.isalnum())


def _conf_value(key):
    try:
        lines = (pathlib.Path.home() / ".claude" / "precompact.conf").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    val = ""
    for ln in lines:
        k, sep, v = ln.partition("=")
        if sep and k.strip() == key:
            val = v.strip()
    return val


def handoff_command():
    """The handoff's skill or command name, without its slash (the daemon drops it the same way)."""
    name = _conf_value("handoff_command")
    return (name[1:] if name.startswith("/") else name) or DEFAULT_COMMAND


def daemon_conf(key):
    """key's value as the daemon's conf_get reads it: from the last "key=" line, with CRs removed and nothing
    else stripped, "" when there's none. None when the file can't be read.

    Spaces are kept so that wherever this and the daemon could differ, a value reads as no number and
    callers fall back to what they did without the daemon, rather than count on a step it won't take.
    """
    try:
        text = (pathlib.Path.home() / ".claude" / "precompact.conf").read_bytes().decode("utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        return None
    values = [ln[len(key) + 1:] for ln in text.split("\n") if ln.startswith(key + "=")]
    return values[-1].replace("\r", "") if values else ""


def daemon_threshold_on():
    """Whether the daemon's threshold compaction, which also runs its handoffs, is on: auto_compact_at isn't 0."""
    at = daemon_conf("auto_compact_at")
    return at is not None and (at == "" or (re.fullmatch(r"[0-9]+", at) is not None and int(at) > 0))


def force_handoff_at():
    """The context size at which the daemon hands off and compacts a pane in any window, or 0 when that's off."""
    at = daemon_conf("force_handoff_at")
    if at is None or not daemon_threshold_on():
        return 0
    if at == "":
        return FORCE_HANDOFF_DEFAULT
    return int(at) if re.fullmatch(r"[0-9]+", at) else 0


def daemon_alive():
    try:
        return time.time() - (signal_dir() / ".daemon.lock" / "heartbeat").stat().st_mtime <= DAEMON_HEARTBEAT_MAX_AGE
    except OSError:
        return False


def daemon_drives_this_server():
    """Whether the resume daemon drives this session's tmux server. One on any but the default server names it in
    .daemon.lock/server; on psmux one daemon drives every server."""
    tag = server_tag()
    if tag.isdigit():
        return True
    try:
        return (signal_dir() / ".daemon.lock" / "server").read_text(encoding="utf-8").strip() == tag
    except FileNotFoundError:
        return tag == ""
    except (OSError, ValueError):
        return False


def _bash():
    """The bash to run the daemon with, or "" if there is none.

    On Windows a bare "bash" resolves to System32's WSL launcher ahead of PATH,
    and the daemon has to run in Git Bash, beside the psmux it drives.
    """
    if os.name != "nt":
        return "bash"
    if os.environ.get("COMPACTO_BASH"):
        return os.environ["COMPACTO_BASH"]
    git = shutil.which("git")  # ...\Git\cmd\git.exe
    candidates = [pathlib.Path(git).resolve().parents[1] / "bin" / "bash.exe"] if git else []
    candidates += [pathlib.Path(os.environ[v]) / "Git" / "bin" / "bash.exe"
                   for v in ("ProgramW6432", "ProgramFiles") if os.environ.get(v)]
    return next((str(c) for c in candidates if c.is_file()), "")


def _lock_holder_runs(lock, bash):
    """True if the pid in the daemon's lock is a live compacto-resume-daemon.

    Same test the daemon uses to reclaim a stale lock: pid liveness alone lies
    after a reboot (lock survives on disk, pid gets recycled), so match the
    command line too.
    """
    try:
        pid = int((lock / "pid").read_text().strip())
        proc = pathlib.Path(f"/proc/{pid}/cmdline")
        if os.name == "nt":
            # The lock holds Git Bash's own pid, which only Git Bash's /proc resolves.
            argv = [bash, "-c", 'cat "/proc/$1/cmdline"', "_", str(pid)]
        elif proc.exists():
            return "compacto-resume-daemon" in proc.read_bytes().decode("utf-8", "replace")
        else:
            argv = ["ps", "-p", str(pid), "-o", "command="]
        cmd = subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout
        return "compacto-resume-daemon" in cmd
    except Exception:
        return False


def daemon_script():
    """The newest installed version's daemon. A session keeps the version it started with, so its own can be older than the
    one that died. Claude Code keeps the folder of a version it replaced for weeks, with .orphaned_at in it."""
    own = pathlib.Path(__file__).resolve().parent / "compacto-resume-daemon.sh"
    installed = {tuple(map(int, d.name.split("."))): d / "hooks" / own.name for d in own.parents[2].iterdir()
                 if VERSION_DIR.fullmatch(d.name) and (d / "hooks" / own.name).is_file() and not (d / ".orphaned_at").exists()}
    return installed[max(installed)] if installed else own


def start_daemon():
    """Starts the resume daemon if none runs, and returns its pid, else None. Only where it can run at all: inside tmux, or
    inside psmux on Windows with Git Bash installed."""
    script, bash, sig = daemon_script(), _bash(), signal_dir()
    if not (script.exists() and bash and os.environ.get("TMUX") and shutil.which("tmux")) \
            or _lock_holder_runs(sig / ".daemon.lock", bash):
        return None
    sig.mkdir(parents=True, exist_ok=True)
    log = sig / "daemon.log"
    log.touch()
    # Windows ignores start_new_session; there detaching means no console and a
    # process group of its own.
    detach = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
              if os.name == "nt" else {"start_new_session": True})
    with open(log, "a") as fh:
        # Detached so it outlives this hook and the session that spawned it.
        # A lost race with another session's spawn is fine: the daemon's own
        # singleton lock makes the loser exit cleanly.
        return subprocess.Popen([bash, str(script)], stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, **detach).pid


def _last_daemon_drove_this_server():
    """Whether .daemon.server, the last daemon's note of the tmux server it drove, names this session's. On psmux one daemon
    drives every server and leaves no such note."""
    try:
        return (signal_dir() / ".daemon.server").read_text(encoding="utf-8").strip() == server_tag()
    except FileNotFoundError:
        return True


def revive_daemon():
    """Starts the daemon again once it has died, unless you turned it off (.daemon.off). A new session does that too,
    but a long turn in this one could fill its context before anyone opens a new one."""
    sig = signal_dir()
    if not os.environ.get("TMUX") or daemon_alive() or (sig / ".daemon.off").exists() or not _last_daemon_drove_this_server():
        return
    try:
        # A daemon touches this log as it stops, and one started by a hook writes it as it starts too. So a restart by hand
        # gets a minute to start its own, and a daemon that can't run isn't started at every tool call.
        if time.time() - (sig / "daemon.log").stat().st_mtime < DAEMON_HEARTBEAT_MAX_AGE:
            return
    except FileNotFoundError:
        pass
    pid = start_daemon()
    if pid:
        log_event(f"daemon-revived {pane_label()} pid={pid}")


def pane_sizes(key):
    """(context, msgs) from the pane's statusline export, or None unless both read as plain numbers the way the
    daemon reads them (a trailing CR dropped): the daemon skips a pane whose metric isn't one."""
    try:
        line = (signal_dir() / f"{key}.ctx").read_bytes().decode("utf-8").split("\n")[0]
    except (OSError, ValueError):
        return None
    sizes = [f[:-1] if f.endswith("\r") else f for f in line.split("\t")[1:3]]
    if len(sizes) < 2 or not all(re.fullmatch(r"[0-9]+", s) for s in sizes):
        return None
    return int(sizes[0]), int(sizes[1])


def _write(path, line):
    # Swapped in whole because the daemon polls these files. Bytes, because text mode on
    # Windows would end the line with CRLF.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(line.encode("utf-8"))
    os.replace(tmp, path)


def read_state(key):
    try:
        parts = (signal_dir() / f"{key}.handoff").read_text(encoding="utf-8").rstrip("\n").split("\t")
        st = dict(zip(FIELDS, parts)) if len(parts) == len(FIELDS) else None
        if st:
            st["started"] = int(st["started"])
            st["ended"] = int(st["ended"]) if st["ended"] else None
        return st
    except (OSError, ValueError):
        return None


def write_state(key, st):
    _write(signal_dir() / f"{key}.handoff",
           "\t".join("" if st[f] is None else str(st[f]) for f in FIELDS) + "\n")


def record_start(key, session_id, prompt, now, transcript):
    write_state(key, {"state": "running", "session": session_id, "prompt": prompt, "started": now, "ended": None})
    if pane_key() and isinstance(transcript, str) and transcript:
        _write(signal_dir() / f"{key}.transcript", f"{session_id}\t{transcript}\n")


def read_note(key):
    try:
        session, prompt, ctx = (signal_dir() / f"{key}.forcenote").read_text(encoding="utf-8").rstrip("\n").split("\t")
        return session, prompt, int(ctx)
    except (OSError, ValueError):
        return None


def handoff_never_started(key, session_id):
    try:
        return (signal_dir() / f"{key}.nohandoff").read_text(encoding="utf-8").strip() == session_id
    except (OSError, ValueError):
        return False


def force_status(key, session_id):
    """(context, force_handoff_at, why the daemon won't hand the pane off, or "") once the pane's exported context
    reaches force_handoff_at, else None."""
    at = force_handoff_at() if pane_key() else 0
    sizes = pane_sizes(key) if at else None
    if not sizes or sizes[0] < at:
        return None
    why = ("the resume daemon's heartbeat is stale" if not daemon_alive()
           else "the resume daemon drives another tmux server" if not daemon_drives_this_server()
           else "its handoff never started" if handoff_never_started(key, session_id) else "")
    return sizes[0], at, why


def past_force_handoff_at(key, session_id):
    """(context, force_handoff_at) while the daemon would hand this pane off and compact it at its next idle
    prompt whatever its window's name, else None."""
    status = force_status(key, session_id)
    return status[:2] if status and not status[2] else None


def log_event(line):
    try:
        with open(signal_dir() / "events.log", "ab") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n".encode("utf-8"))
    except OSError:
        pass


def log_skipped(key, ctx, why):
    path, now = signal_dir() / f"{key}.remindskip", int(time.time())
    try:
        last_why, last_at = path.read_text(encoding="utf-8").rstrip("\n").split("\t")
        if last_why == why and now - int(last_at) < SKIP_LOG_SECS:
            return
    except (OSError, ValueError):
        pass
    _write(path, f"{why}\t{now}\n")
    log_event(f"remind-skipped {pane_label()} ctx={ctx} ({why})")


def handoff_reminder(key, session_id, prompt):
    """What to tell Claude when this turn should hand off now, or None."""
    status = force_status(key, session_id)
    if not status:
        return None
    ctx, at, why = status
    if not why and not prompt:
        why = "no prompt_id"
    if why:
        log_skipped(key, ctx, why)
        return None
    st = read_state(key)
    if st and st["state"] == "running" and (st["session"], st["prompt"]) == (session_id, prompt):
        return None
    note = read_note(key)
    if note and note[:2] == (session_id, prompt) and ctx < note[2] + REMIND_STEP:
        return None
    _write(signal_dir() / f"{key}.forcenote", f"{session_id}\t{prompt}\t{ctx}\n")
    log_event(f"remind-sent {pane_label()} ctx={ctx}")
    return (f"context-compacto: this session's context is {ctx // 1000}k tokens, past force_handoff_at "
            f"({at // 1000}k). Finish only the step in progress, then run the {handoff_command()} skill to write "
            "the handoff, and end your turn without starting anything else. The resume daemon compacts the "
            "session as soon as this turn ends.")


def read_guard(key):
    try:
        session, prompt, at = (signal_dir() / f"{key}.guard").read_text(encoding="utf-8").rstrip("\n").split("\t")
        return session, prompt, int(at)
    except (OSError, ValueError):
        return None


def record_guard(key, session_id, prompt, now):
    _write(signal_dir() / f"{key}.guard", f"{session_id}\t{prompt}\t{now}\n")


def block_reason(state, session_id, trigger, window_name, now, guard, last_turn=None):
    """Why a compaction must not run now, or None to let it run.

    A handoff still running in this session blocks every compaction: a /compact queued behind it
    runs the moment its turn ends, interrupted or not. In a "=" window (without "!") auto
    compaction is refused, and a manual one needs this session's handoff to have finished with no
    turn ended since: last_turn, the prompt_id of the session's last turn to end, when it's known.
    A manual /compact repeated within the REPEAT window of a block of the same state runs anyway.
    """
    ours = state if state and state.get("session") == session_id else None
    equals = "=" in window_name and "!" not in window_name
    cmd = "/" + handoff_command()
    if ours and ours["state"] == "running":
        started = time.strftime("%H:%M:%S", time.localtime(ours["started"]))
        reason = (f"precompact: {cmd} started at {started} and hasn't finished (still running, or its "
                  "turn was interrupted), so compacting now could lose what it was saving.")
    elif equals and trigger == "auto":
        return f"precompact: '=' in the tmux window name: compaction waits for {cmd}, which the resume daemon runs."
    elif equals and not (ours and ours["state"] == "done"):
        reason = f"precompact: '=' in the tmux window name: compact after {cmd} finishes."
    elif equals and last_turn and last_turn != ours["prompt"]:
        reason = f"precompact: '=' in the tmux window name: a turn ran after {cmd} finished, so compact after it runs again."
    else:
        return None
    # Claude Code retries its own compaction on every turn, so only a typed /compact can repeat.
    if trigger != "manual":
        return reason
    prompt = ours["prompt"] if ours else ""
    if (guard and guard[:2] == (session_id, prompt)
            and REPEAT_MIN_SECS <= now - guard[2] <= REPEAT_MAX_SECS):
        return None
    return f"{reason} Run /compact again within {REPEAT_MAX_SECS // 60} minutes to compact anyway."


def last_turn(key, session_id):
    """The prompt_id on <key>.hooked's second line while its first names this session; "" from hooks that stamp none."""
    try:
        lines = (signal_dir() / f"{key}.hooked").read_text(encoding="utf-8").split("\n")
    except (OSError, ValueError):
        return None
    return lines[1].rstrip("\r") if len(lines) > 1 and lines[0].rstrip("\r") == session_id else None


def check_compaction(session_id, trigger, window_name):
    """block_reason for this session's handoff state, recording a manual block so a repeat can pass."""
    key, now = state_key(session_id), int(time.time())
    state = read_state(key)
    reason = block_reason(state, session_id, trigger, window_name, now, read_guard(key), last_turn(key, session_id))
    if reason and trigger == "manual":
        ours = state if state and state.get("session") == session_id else None
        # A PreCompact hook that crashes lets Claude Code compact natively, so the block must
        # survive a failed write; only the repeat override is lost.
        try:
            record_guard(key, session_id, ours["prompt"] if ours else "", now)
        except OSError:
            pass
    return reason


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if not isinstance(payload, dict) or not payload.get("session_id"):
        return
    event, session = payload.get("hook_event_name"), payload["session_id"]
    prompt = payload.get("prompt_id") or ""
    key, now = state_key(session), int(time.time())
    if event == "UserPromptExpansion":
        if prompt and payload.get("command_name") == handoff_command():
            record_start(key, session, prompt, now, payload.get("transcript_path"))
        return
    if event == "PostToolUse":
        # A subagent's tool call carries its parent's session, transcript and prompt_id.
        if payload.get("agent_id"):
            return
        tool_input = payload.get("tool_input")
        skill = tool_input.get("skill") if isinstance(tool_input, dict) else None
        if (payload.get("tool_name") == "Skill" and isinstance(skill, str) and prompt
                and (skill[1:] if skill.startswith("/") else skill) == handoff_command()):
            st = read_state(key)
            if not (st and st["state"] == "running" and (st["session"], st["prompt"]) == (session, prompt)):
                record_start(key, session, prompt, now, payload.get("transcript_path"))
            return
        text = handoff_reminder(key, session, prompt)
        if text:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}))
        return
    if event not in ("Stop", "StopFailure"):
        return
    # Older precompact.py versions start their summarizer (claude -p --no-session-persistence) with
    # this pane's TMUX_PANE; only a Stop whose transcript is on disk comes from the pane's own Claude.
    transcript = payload.get("transcript_path")
    if event == "Stop" and pane_key() and isinstance(transcript, str) and os.path.isfile(transcript):
        _write(signal_dir() / f"{key}.hooked", session + "\n" + (prompt + "\n" if prompt else ""))
    st = read_state(key)
    if not (prompt and st and st["state"] == "running" and st["session"] == session):
        return
    if prompt != st["prompt"]:
        st["state"] = "aborted"
    else:
        st["state"] = "done" if event == "Stop" else "failed"
    st["ended"] = now
    if pane_key():
        write_state(key, st)
    else:
        (signal_dir() / f"{key}.handoff").unlink(missing_ok=True)


if __name__ == "__main__":
    for step in (main, revive_daemon):
        try:
            step()
        except Exception:
            pass
    sys.exit(0)
