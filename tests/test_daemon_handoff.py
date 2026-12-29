import fcntl
import json
import os
import pathlib
import pty
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid

import pytest

from conftest import HOOKS, drawn, read_compact, run_hook

ROOT = pathlib.Path(__file__).resolve().parents[1]
DAEMON = ROOT / "plugins" / "context-compacto" / "hooks" / "compacto-resume-daemon.sh"
FAKE = pathlib.Path(__file__).with_name("fake_claude.py")
THRESH = 265000          # auto_compact_at; a "=" window hands off at min(600000, 2x) = 530000


class Rig:
    def __init__(self, tmp_path, server="default"):
        # tmux refuses a socket path much over 100 bytes, and pytest's tmp_path can be longer. A socket named
        # "default" is the default server to the plugin; another name gives the panes' signal files that tag.
        self.sockets = tempfile.mkdtemp(prefix="cct-", dir="/tmp")
        self.tmux = ["tmux", "-S", f"{self.sockets}/{server}"]
        self.tag = "" if server == "default" else f"tmux-{server}"
        self.home, self.signals = tmp_path / "home", tmp_path / "signals"
        (self.home / ".claude").mkdir(parents=True)
        self.signals.mkdir()
        (self.home / ".claude" / "precompact.conf").write_text(f"auto_compact_at={THRESH}\nauto_resume=1\n")
        self.log, self.transcript = tmp_path / "fake.log", tmp_path / "t.jsonl"
        self.transcript.write_text('{"type":"user","uuid":"u1","message":{"role":"user","content":"hi"}}\n')
        self.daemon_out = tmp_path / "daemon.out"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("COMPACTO_", "PRECOMPACT_", "TMUX", "CLAUDE_"))}
        self.env.update(HOME=str(self.home), COMPACTO_SIGNAL_DIR=str(self.signals),
                        COMPACTO_TMUX=" ".join(self.tmux), CLAUDE_PROJECT_DIR=str(tmp_path / "proj"),
                        COMPACTO_POLL_SECS="0.2", COMPACTO_CONTINUE_SETTLE="1",
                        COMPACTO_MIN_COMPACT_INTERVAL="1", COMPACTO_REARM_GRACE="1",
                        COMPACTO_COMPACT_COOLDOWN="60", COMPACTO_HANDOFF_START_TIMEOUT="3",
                        COMPACTO_PYTHON=sys.executable, COMPACTO_LIMIT_CHECK_SECS="1")
        self.daemon = None
        self.target = None
        self.clients = []

    def start(self, window, msgs, handoff="ok", hooked=True, draft="", daemon=True, resume="ok", ctx=True,
              compact="ok", old_hooks=False, done_for="3s", dialog=False, context=None, limit="no", suggest="",
              echo_after="0", faint_rule=False, blurred=False, session=None, raw=False, turn=0, tool=0,
              turn_skill=False, turn_dialog=False, queued="", deaf=False, stale_dialog=False, compacting="",
              note="", permission=False, turn_prompt="", size=(120, 30), statusline="0", turn_typed="", writes_after="0",
              revives=False):
        if session:
            # Where Claude Code keeps it, so the daemon can find it from the session id alone.
            moved = self.home / ".claude" / "projects" / "-w" / f"{session}.jsonl"
            moved.parent.mkdir(parents=True, exist_ok=True)
            moved.write_text(self.transcript.read_text())
            self.transcript = moved
        cmd = [sys.executable, str(FAKE), "--log", str(self.log), "--transcript", str(self.transcript),
               "--msgs", str(msgs), "--handoff", handoff, "--resume", resume, "--compact", compact,
               "--done-for", done_for, "--limit", limit, "--suggest", suggest, "--echo-after", echo_after,
               "--turn", str(turn), "--tool", str(tool), "--queued", queued, "--note", note,
               "--statusline", statusline, "--turn-typed", turn_typed, "--writes-after", writes_after] \
            + (["--hooked"] if hooked else []) + ([] if ctx else ["--no-ctx"]) \
            + (["--old-hooks"] if old_hooks else []) + (["--dialog"] if dialog else []) \
            + (["--faint-rule"] if faint_rule else []) + (["--blurred"] if blurred else []) \
            + (["--ctx", str(context)] if context is not None else []) + (["--session", session] if session else []) \
            + (["--raw"] if raw else []) + (["--turn-skill"] if turn_skill else []) \
            + (["--turn-dialog"] if turn_dialog else []) + (["--deaf"] if deaf else []) \
            + (["--stale-dialog"] if stale_dialog else []) + (["--compacting", compacting] if compacting else []) \
            + (["--revives"] if revives else []) + (["--permission"] if permission else []) + (["--turn-prompt", turn_prompt] if turn_prompt else [])
        subprocess.run(self.tmux + ["new-session", "-d", "-s", "t", "-n", window, "-x", str(size[0]), "-y", str(size[1]),
                                    shlex.join(cmd)], env=self.env, check=True)
        self.target = subprocess.run(self.tmux + ["display-message", "-p", "-t", "t", "#{pane_id}"],
                                     capture_output=True, text=True, check=True).stdout.strip()
        self.wait_for("READY")
        if draft:
            self.keys(draft)
        if daemon:
            self.start_daemon()

    def start_daemon(self):
        # A suite run in the background ignores SIGINT, and bash can't trap what was ignored when it started.
        self.daemon = subprocess.Popen(["bash", str(DAEMON)], env=self.env, stdout=open(self.daemon_out, "w"),
                                       stderr=subprocess.STDOUT,
                                       preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))

    def keys(self, *keys):
        subprocess.run(self.tmux + ["send-keys", "-t", self.target, *keys], check=True)

    def pane(self, fmt, target=None):
        return subprocess.run(self.tmux + ["display-message", "-p", "-t", target or self.target, fmt],
                              capture_output=True, text=True, check=True).stdout.strip()

    def screen(self):
        return subprocess.run(self.tmux + ["capture-pane", "-p", "-t", self.target], capture_output=True, text=True,
                              check=True).stdout

    def scroll(self):
        """Scrolls the pane up as the wheel does, which puts it in copy-mode."""
        subprocess.run(self.tmux + ["copy-mode", "-e", "-t", self.target], check=True)
        self.keys("-X", "-N", "5", "scroll-up")

    def scrolled(self):
        return self.pane("#{pane_in_mode}") == "1"

    def attach(self, session="t"):
        """A client showing the session, so its current window counts as viewed."""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 120, 0, 0))
        self.clients.append(subprocess.Popen(self.tmux + ["attach-session", "-t", session], stdin=slave, stdout=slave,
                                             stderr=slave, env={**self.env, "TERM": "xterm-256color"},
                                             start_new_session=True))
        os.close(slave)
        threading.Thread(target=self._drain, args=(master,), daemon=True).start()
        end = time.time() + 10
        while self.pane("#{session_attached}", session) != "1" and time.time() < end:
            time.sleep(0.05)
        assert self.pane("#{session_attached}", session) == "1"

    @staticmethod
    def _drain(fd):
        try:
            while os.read(fd, 65536):
                pass
        except OSError:
            pass
        os.close(fd)

    def other_window(self):
        subprocess.run(self.tmux + ["new-window", "-d", "-t", "t:9", "cat"], env=self.env, check=True)

    def show_other_window(self):
        subprocess.run(self.tmux + ["select-window", "-t", "t:9"], check=True)

    def tmux_without(self, fmt):
        """Renames fmt in the daemon's tmux commands to one tmux doesn't know, so the real server prints nothing for it."""
        shim = self.home / "tmux-without"
        shim.write_text(f'#!/bin/bash\nexec {shlex.join(self.tmux)} "${{@//{fmt}/not_a_format}}"\n')
        shim.chmod(0o755)
        self.env["COMPACTO_TMUX"] = str(shim)

    def watch_markers(self):
        """Turns markers on: they need a format that prints @cc_state, and the fake's name to count as Claude."""
        self.env["COMPACTO_CLAUDE_CMD_REGEX"] = "."
        subprocess.run(self.tmux + ["set-option", "-g", "window-status-format", "#{@cc_state}#W"], check=True)

    def wait_marker(self, mark, timeout=10):
        end = time.time() + timeout
        while self.pane("#{@cc_state}") != mark and time.time() < end:
            time.sleep(0.05)
        assert self.pane("#{@cc_state}") == mark

    def events(self):
        if not self.log.exists():
            return []
        return [ln.split("\t", 1)[1] for ln in self.log.read_text().splitlines()]

    def times(self, prefix):
        return [float(ln.split("\t", 1)[0]) for ln in self.log.read_text().splitlines()
                if ln.split("\t", 1)[1].startswith(prefix)]

    def daemon_log(self):
        p = self.signals / "events.log"
        return p.read_text() if p.exists() else ""

    def wait_log(self, text, timeout=15):
        end = time.time() + timeout
        while text not in self.daemon_log() and time.time() < end:
            time.sleep(0.2)
        assert text in self.daemon_log()

    def wait_for(self, prefix, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if any(e.startswith(prefix) for e in self.events()):
                return
            time.sleep(0.1)
        raise AssertionError(f"no {prefix!r} in {self.events()}\ndaemon: {self.daemon_out.read_text() if self.daemon_out.exists() else ''}")

    def typed(self):
        return [e[len("TYPED "):] for e in self.events() if e.startswith("TYPED ")]

    def wait_typed(self, n, timeout=30):
        end = time.time() + timeout
        while len(self.typed()) < n and time.time() < end:
            time.sleep(0.1)
        return self.typed()

    def signal(self, suffix):
        n = self.target.lstrip("%")
        return self.signals / f"{self.tag}_{n}.{suffix}" if self.tag else self.signals / f"{n}.{suffix}"

    def report(self, size):
        """The statusline runs again, as it also does by itself while the session is idle."""
        self.signal("ctx").write_text(f"{self.target}\t{size}\t{size}\n")

    def want(self, size):
        """A compaction left to the daemon at this size, as the hook leaves Claude Code's own one."""
        self.signal("compactwant").write_text(f"{size}\n")

    def stuck(self):
        """The session's transcript as one at the context limit leaves it: its last request, after a tool result, refused."""
        base = {"isSidechain": False, "sessionId": "s-limit", "cwd": "/w", "version": "2.1.322", "userType": "external",
                "timestamp": "2026-11-11T12:00:00.000Z"}
        rows = [dict(base, type="user", uuid="u1", parentUuid=None, message={"role": "user", "content": "build it"}),
                dict(base, type="assistant", uuid="a1", parentUuid="u1", message={
                    "role": "assistant", "model": "claude-opus-5-5",
                    "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}),
                dict(base, type="user", uuid="r1", parentUuid="a1", message={
                    "role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}),
                dict(base, type="assistant", uuid="e1", parentUuid="r1", isApiErrorMessage=True, message={
                    "role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "Prompt is too long"}]})]
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def fork(self, fork, age=0):
        """The hook's /resume signal for a fork written age seconds ago."""
        p = self.signal("resume")
        p.write_text(f"{self.target}\t{fork}" + (f"\t{self.tag}" if self.tag else "") + "\n")
        os.utime(p, (time.time() - age, time.time() - age))

    def made(self):
        """The fork the last /compact made."""
        return [e for e in self.events() if e.startswith("COMPACTED ")][-1].split()[1]

    def stop(self):
        # Before the daemon, as the stand-in's SessionStart hook starts another one when none is alive.
        subprocess.run(self.tmux + ["kill-server"], capture_output=True)
        if self.daemon:
            self.daemon.terminate()
            self.daemon.wait(timeout=10)
        for client in self.clients:
            client.wait(timeout=10)
        shutil.rmtree(self.sockets, ignore_errors=True)
        self.stop_hooks_daemon()

    def stop_hooks_daemon(self):
        """Ends a daemon that the SessionStart hook started, the one still holding the lock."""
        lock = self.signals / ".daemon.lock"
        pid = (lock / "pid").read_text().strip() if (lock / "pid").exists() else "0"
        if str(DAEMON) not in subprocess.run(["ps", "-p", pid, "-o", "command="], capture_output=True, text=True).stdout:
            return
        os.kill(int(pid), signal.SIGTERM)
        end = time.time() + 10
        while lock.exists() and time.time() < end:
            time.sleep(0.05)
        assert not lock.exists()


@pytest.fixture
def rig(tmp_path, request):
    r = Rig(tmp_path, getattr(request, "param", "default"))
    yield r
    r.stop()
    assert not [e for e in r.events() if e.startswith("TYPED_WHILE_BUSY")], r.events()


def test_equals_window_hands_off_then_compacts_then_resumes(rig):
    rig.start("gloss=", 600000)
    rig.wait_for("COMPACTED")
    rig.wait_for("TYPED /resume ")
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    assert rig.times("COMPACTED")[0] > rig.times("IDLE")[0]
    log = rig.daemon_log()
    assert "handoff-sent" in log and "handoff-compact" in log
    time.sleep(3)
    assert len(rig.typed()) == 3          # the resumed fork is small: nothing more to do
    assert not (rig.signals / "0.handoffsent").exists()


def test_a_handoff_typed_by_hand_is_followed_by_compact_not_a_second_handoff(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.keys("/compact-handoff", "Enter")
    rig.wait_for("IDLE")
    rig.start_daemon()
    rig.wait_for("COMPACTED")
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    assert "handoff-sent" not in rig.daemon_log()


def test_a_cut_short_handoff_is_retried_after_the_back_off(rig):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "3"
    rig.start("gloss=", 600000, handoff="interrupt,ok")
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:3] == ["/compact-handoff", "/compact-handoff", "/compact"]
    assert "was cut short (fail #1)" in rig.daemon_log()


def test_compact_waits_until_the_handoff_turn_really_ends(rig):
    rig.start("gloss=", 600000, handoff="slowstop")
    rig.wait_for("COMPACTED")
    assert rig.times("TYPED /compact")[-1] > rig.times("IDLE")[0]
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]   # the second Stop ends the same turn


def test_a_turn_that_ends_between_the_handoff_and_compact_brings_a_fresh_handoff(rig):
    rig.start("gloss=", 600000, handoff="late,ok")
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:3] == ["/compact-handoff", "/compact-handoff", "/compact"]
    assert "handoff-redo" in rig.daemon_log()


def test_with_hooks_that_stamp_no_turn_a_handoff_is_still_followed_by_compact(rig):
    rig.start("gloss=", 600000, handoff="late", old_hooks=True)
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]


@pytest.mark.parametrize("handoff,why", [("interrupt", "cut short"), ("apierror", "API error"),
                                          ("ignore", "never started")])
def test_a_handoff_that_does_not_finish_is_never_followed_by_compact(rig, handoff, why):
    rig.start("gloss=", 600000, handoff=handoff)
    rig.wait_for("TYPED /compact-handoff")
    end = time.time() + 15
    while why not in rig.daemon_log() and time.time() < end:
        time.sleep(0.2)
    assert why in rig.daemon_log()
    time.sleep(2)
    assert rig.typed() == ["/compact-handoff"]


def test_after_a_handoff_that_never_started_only_a_newer_stop_allows_a_retry(rig):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "1"
    rig.start("gloss=", 600000, handoff="ignore,ok")
    rig.wait_for("IGNORED")
    time.sleep(7)
    assert rig.typed() == ["/compact-handoff"]
    assert "never started" in rig.daemon_log()
    run_hook("handoff.py", {"hook_event_name": "Stop", "session_id": str(uuid.uuid4()), "prompt_id": str(uuid.uuid4()),
                            "transcript_path": str(rig.transcript)},
             dict(rig.env, TMUX_PANE=rig.target))
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:3] == ["/compact-handoff", "/compact-handoff", "/compact"]


def test_equals_window_waits_for_double_the_threshold(rig):
    rig.start("gloss=", 400000)
    time.sleep(4)
    assert rig.typed() == []


def test_plain_window_still_compacts_at_the_threshold(rig):
    rig.start("gloss", 300000)
    rig.wait_for("COMPACTED")
    assert rig.typed()[0] == "/compact"


def test_a_conf_saved_with_crlf_line_ends_still_sets_the_threshold(rig):
    (rig.home / ".claude" / "precompact.conf").write_text(f"auto_compact_at={THRESH}\r\nauto_resume=1\r\n")
    rig.start("gloss", 300000)
    rig.wait_for("COMPACTED")
    assert rig.typed()[0] == "/compact"


@pytest.mark.parametrize("window,msgs,first", [("gloss=", 600000, "/compact-handoff"), ("gloss", 300000, "/compact")])
def test_a_finished_turn_timed_in_days_counts_as_idle(rig, window, msgs, first):
    rig.start(window, msgs, done_for="1d 1h 7m")
    rig.wait_for("COMPACTED")
    assert rig.typed()[0] == first


def test_bang_wins_over_equals(rig):
    rig.start("gloss=!", 600000)
    time.sleep(4)
    assert rig.typed() == []


def test_session_without_the_hooks_is_left_alone(rig):
    rig.start("gloss=", 600000, hooked=False)
    time.sleep(4)
    assert rig.typed() == []
    assert "handoff-unhooked" in rig.daemon_log()


def test_a_draft_in_the_input_box_holds_the_handoff(rig):
    rig.start("gloss=", 600000, draft="hello")
    time.sleep(4)
    assert rig.typed() == []
    log = rig.daemon_log()
    assert log.count("handoff-held %0 /compact-handoff (its input box holds 5 characters)") == 1, log
    rig.keys(*["BSpace"] * 5)
    rig.wait_for("TYPED /compact-handoff")
    assert "hello" not in rig.daemon_log()


@pytest.mark.parametrize("blurred", [False, True])
@pytest.mark.parametrize("window,msgs,first", [("gloss=", 600000, "/compact-handoff"), ("gloss", 300000, "/compact")])
def test_a_suggested_prompt_in_the_input_box_holds_nothing(rig, window, msgs, first, blurred):
    rig.start(window, msgs, suggest="run the tests", blurred=blurred)
    rig.wait_for("COMPACTED")
    assert rig.typed()[0] == first


def box_text(*lines):
    awk = DAEMON.read_text().split("IFS= read -r -d '' BOX_AWK <<'AWK'\n", 1)[1].split("\nAWK\n", 1)[0]
    screen = "\n".join(["─" * 40, *lines, "─" * 40]) + "\n"
    return subprocess.run(["/usr/bin/awk", awk], input=screen.encode(), capture_output=True, check=True,
                          env=dict(os.environ, LC_ALL="C")).stdout.decode()


@pytest.mark.parametrize("lines,text", [
    pytest.param(["❯ \033[7mr\033[0;2mun the tests\033[0m"], "", id="suggestion"),
    pytest.param(["\033[38;5;246m❯ \033[7m\033[39mr\033[0;2mun the tests\033[0m"], "", id="suggestion-coloured-prompt"),
    pytest.param(["❯ \033[7mr\033[0;2m\033[38;5;246mun the tests\033[0m"], "", id="suggestion-in-a-colour"),
    pytest.param(["❯ \033[2mrun the tests\033[0m"], "", id="suggestion-all-faint"),
    pytest.param(["❯ \033[7mз\033[0;2mапусти тесты\033[0m"], "", id="suggestion-multibyte"),
    pytest.param(["❯ \033[7mr\033[0;2mun the tests and then fix whatever fa", "ils in the daemon please\033[0m"], "",
                 id="suggestion-wrapped"),
    pytest.param(["❯ \033[7m \033[0m"], "", id="empty"),
    pytest.param(["\033[38;5;246m❯ \033[7m\033[39m \033[0m"], "", id="empty-coloured-prompt"),
    pytest.param(["❯ \033[7mx\033[0m"], "x", id="letter-under-the-cursor"),
    pytest.param(["❯ hello\033[7m \033[0m"], "hello", id="draft-then-cursor"),
    pytest.param(["❯ he\033[7ml\033[0mlo"], "hello", id="cursor-inside-a-draft"),
    pytest.param(["❯ /comp\033[7ma\033[0;2mct"], "/compa", id="inline-completion"),
    pytest.param(["❯ \033[38;5;7mx\033[2m\033[39mhint\033[0m"], "x", id="colour-7-before-a-hint"),
])
def test_the_input_box_reads_typed_text_and_not_a_hint_or_the_cursor_on_it(lines, text):
    assert box_text(*lines) == text


def test_an_input_box_with_a_faint_border_is_still_typed_into(rig):
    rig.start("gloss=", 600000, faint_rule=True)
    rig.wait_for("COMPACTED")
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]


def test_keys_a_slow_screen_shows_late_still_count_as_typed(rig):
    rig.start("gloss=", 600000, echo_after="2")
    rig.wait_for("COMPACTED", timeout=40)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    assert "not-typed" not in rig.daemon_log()


def test_a_stray_space_in_the_input_box_goes_with_the_typed_handoff(rig):
    rig.start("gloss=", 600000, draft=" ")
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    assert "handoff-not-typed %0 (a blank was before it, erased with it)" in rig.daemon_log()


def test_keys_that_show_after_the_typing_check_gave_up_are_erased_and_typed_again(rig):
    rig.start("gloss=", 600000, echo_after="5,0")
    rig.wait_for("COMPACTED", timeout=40)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    log = rig.daemon_log()
    assert "handoff-not-typed %0 (its input box stayed empty)" in log and "leftover-erased %0 /compact-handoff" in log


def test_late_keys_that_show_in_part_first_are_waited_for_then_erased(rig):
    rig.start("gloss=", 600000, echo_after="5,0")
    rig.wait_log("handoff-not-typed %0 (its input box stayed empty)")
    rig.keys(*["BSpace"] * 3)
    time.sleep(3)
    rig.keys("o", "f", "f")
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    assert "leftover-erased %0 /compact-handoff" in rig.daemon_log()


def test_late_keys_after_a_late_draft_are_erased_and_the_draft_kept(rig):
    rig.start("gloss=", 600000, draft="hello", echo_after="8,0")
    rig.wait_log("leftover-erased %0 /compact-handoff", timeout=20)
    time.sleep(2)
    assert rig.typed() == []
    rig.keys(*["BSpace"] * 5)
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]


def test_the_compact_after_a_quick_handoff_does_not_wait_for_the_floor(rig):
    rig.env["COMPACTO_MIN_COMPACT_INTERVAL"] = "30"
    rig.start("gloss=", 600000)
    rig.wait_for("COMPACTED")


def test_a_compact_whose_typing_failed_is_tried_again_only_after_the_floor(rig):
    rig.env["COMPACTO_MIN_COMPACT_INTERVAL"] = "6"
    rig.start("gloss=", 600000, echo_after="0,5,0")
    rig.wait_for("COMPACTED", timeout=60)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    first = {}
    for ln in rig.daemon_log().splitlines():
        first.setdefault(ln.split()[2], time.mktime(time.strptime(ln[:19], "%Y-%m-%d %H:%M:%S")))
    assert first["handoff-compact"] - first["handoff-compact-not-typed"] >= 5


def test_claude_codes_own_compaction_mid_turn_runs_at_the_next_idle_prompt(rig):
    rig.start("gloss", 100000)
    rig.keys("turn", "Enter")
    typed = rig.wait_typed(3)
    assert typed[:2] == ["turn", "/compact"] and typed[2].startswith("/resume ")
    assert "AUTO_COMPACT_BLOCKED precompact: the resume daemon compacts this pane once the turn ends" in rig.events()
    assert rig.times("TYPED /compact")[0] > rig.times("IDLE")[0]
    assert ", asked by Claude Code" in rig.daemon_log()
    rig.wait_log("resume-confirmed")
    assert not rig.signal("compactwant").exists()


# A session older than the plugin's SessionStart hook leaves the request where it is.
@pytest.mark.parametrize("msgs,old_hooks", [(100000, False), (1000, True)],
                         ids=["smaller than the session was", "as big as the session was, older hooks"])
def test_a_fork_no_smaller_than_claude_codes_request_is_not_compacted_again(rig, msgs, old_hooks):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "2"
    rig.start("gloss", msgs, daemon=False, old_hooks=old_hooks)
    rig.want(1000)                       # the size the stand-in's forks report
    rig.start_daemon()
    rig.wait_log("resume-confirmed")
    time.sleep(5)                        # past the re-arm grace and the floor between compactions
    assert len(rig.typed()) == 2 and rig.typed()[0] == "/compact"


def test_a_left_compaction_is_dropped_once_the_session_is_smaller(rig):
    rig.start("gloss", 100000, daemon=False)
    rig.want(200000)
    rig.start_daemon()
    time.sleep(3)
    assert rig.typed() == []
    assert not rig.signal("compactwant").exists()


@pytest.mark.parametrize("window", ["gloss=", "gloss!"])
def test_equals_and_bang_windows_drop_a_left_compaction(rig, window):
    rig.start(window, 100000, daemon=False)
    rig.want(100000)
    rig.start_daemon()
    time.sleep(3)
    assert rig.typed() == []
    assert not rig.signal("compactwant").exists()


def test_a_fork_older_than_the_panes_last_turn_is_compacted_afresh_instead_of_resumed(rig):
    rig.start("gloss", 100000, daemon=False)    # its Stop stamps the pane's last turn now
    rig.fork("stale-fork", age=5)
    rig.start_daemon()
    typed = rig.wait_typed(2)
    assert typed[0] == "/compact" and typed[1].startswith("/resume ")
    assert "/resume stale-fork" not in typed
    assert "resume-stale" in rig.daemon_log()


def test_a_fork_newer_than_the_panes_last_turn_is_resumed_before_a_left_compaction(rig):
    rig.start("gloss", 100000, daemon=False)
    time.sleep(1.1)
    rig.fork("fresh-fork")
    rig.want(100000)
    rig.start_daemon()
    rig.wait_for("TYPED /resume fresh-fork")
    time.sleep(3)
    assert rig.typed() == ["/resume fresh-fork"]
    assert not rig.signal("compactwant").exists()


@pytest.mark.parametrize("why", ["no size export", "threshold compaction off", "a ! window", "no size reported yet",
                                 "msgs it can't read"])
def test_where_the_daemon_cannot_compact_afresh_a_stale_fork_is_still_resumed(rig, why):
    if why == "threshold compaction off":
        (rig.home / ".claude" / "precompact.conf").write_text("auto_compact_at=0\nauto_resume=1\n")
    window = "gloss!" if why == "a ! window" else "gloss"
    rig.start(window, 0 if why == "no size reported yet" else 100000,
              daemon=False, ctx=why not in ("no size export", "msgs it can't read"))
    if why == "msgs it can't read":
        rig.signal("ctx").write_text(f"{rig.target}\t100000\t100k\n")
    rig.fork("stale-fork", age=5)
    rig.start_daemon()
    rig.wait_for("TYPED /resume stale-fork")


@pytest.mark.parametrize("handoff", ["none", "another session's"])
def test_in_an_equals_window_a_stale_fork_is_dropped_and_a_pane_under_its_threshold_left_alone(rig, handoff):
    rig.start("gloss=", 100000, daemon=False)
    if handoff == "another session's":
        now = int(time.time())
        rig.signal("handoff").write_text(f"done\t{uuid.uuid4()}\tp1\t{now - 1000}\t{now - 990}\n")
    rig.fork("stale-fork", age=5)
    rig.start_daemon()
    end = time.time() + 10
    while "resume-stale" not in rig.daemon_log() and time.time() < end:
        time.sleep(0.2)
    time.sleep(2)
    assert "resume-stale" in rig.daemon_log()
    assert rig.typed() == []


def test_in_an_equals_window_over_its_threshold_a_stale_fork_is_handed_off_afresh(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.fork("stale-fork", age=5)
    rig.start_daemon()
    typed = rig.wait_typed(3)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    assert "/resume stale-fork" not in typed


def test_a_resume_the_session_swallowed_is_not_resent_after_the_turn_it_ran(rig):
    rig.start("gloss", 300000, resume="eat,ok")
    typed = rig.wait_typed(4)
    resumes = [t for t in typed if t.startswith("/resume ")]
    assert typed[:4] == ["/compact", resumes[0], "/compact", resumes[1]] and resumes[0] != resumes[1]
    assert "resume-stale" in rig.daemon_log()


def wait_beat(rig):
    end = time.time() + 10
    while not (rig.signals / ".daemon.lock" / "heartbeat").exists() and time.time() < end:
        time.sleep(0.05)
    assert (rig.signals / ".daemon.lock" / "heartbeat").exists()


@pytest.mark.parametrize("sig,off", [(signal.SIGINT, True), (signal.SIGTERM, False)], ids=["Ctrl-C", "a kill"])
def test_only_ctrl_c_keeps_the_hooks_from_starting_the_daemon_again(rig, sig, off):
    rig.start("gloss", 1000)
    wait_beat(rig)
    rig.daemon.send_signal(sig)
    assert rig.daemon.wait(timeout=10) == 0 and not (rig.signals / ".daemon.lock").exists()
    assert (rig.signals / ".daemon.off").exists() is off
    assert (rig.signals / ".daemon.server").read_text() == "\n"
    rig.start_daemon()
    wait_beat(rig)
    assert not (rig.signals / ".daemon.off").exists()


@pytest.mark.parametrize("sig", ["INT", "TERM"])
def test_a_signal_that_comes_between_two_substitutions_still_stops_the_daemon(tmp_path, sig):
    daemon = DAEMON.read_text()
    lock, script = tmp_path / ".daemon.lock", tmp_path / "daemon.sh"
    lock.mkdir()
    script.write_text("\n".join([
        "clear_markers() { :; }", re.search(r"^stopped\(\) .*", daemon, re.M).group(0),
        *re.findall(r"^trap .*?(?:INT|TERM)$", daemon, re.S | re.M),
        f'x="$(kill -{sig} $$; sleep 0.1)$(echo second)"', "echo runs on", ""]))
    r = subprocess.run(["bash", str(script)], env=dict(os.environ, SIGNAL_DIR=str(tmp_path), LOCK=str(lock)),
                       capture_output=True, text=True, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    assert (r.stdout, r.stderr, r.returncode) == ("compacto-resume-daemon: stopped.\n", "", 0)
    assert not lock.exists() and (tmp_path / ".daemon.off").exists() is (sig == "INT")


def test_a_daemon_whose_lock_names_another_one_leaves_it_that_lock(rig):
    rig.start("gloss", 1000)
    wait_beat(rig)
    pid = rig.signals / ".daemon.lock" / "pid"
    pid.write_text("1\n")
    assert rig.daemon.wait(timeout=10) == 0 and pid.read_text() == "1\n"
    assert "pid 1 holds the lock now" in rig.daemon_out.read_text()


def test_hooks_that_fire_at_once_over_a_killed_daemons_lock_leave_one_daemon(rig):
    rig.start("gloss", 1000, daemon=False)
    lock = rig.signals / ".daemon.lock"
    lock.mkdir()
    (lock / "pid").write_text("99999999\n")
    env = dict(rig.env, TMUX=f"{rig.tmux[-1]},1,0", TMUX_PANE=rig.target)
    hooks = [subprocess.Popen([sys.executable, str(HOOKS / "handoff.py")], stdin=subprocess.PIPE, env=env) for _ in range(8)]
    for h in hooks:
        h.stdin.close()         # they all wait for this, so they start their daemons together
    for h in hooks:
        assert h.wait(timeout=30) == 0
    pids = re.findall(r"daemon-revived \S+ pid=(\d+)", rig.daemon_log())

    def running():
        return [p for p in pids if str(DAEMON) in subprocess.run(["ps", "-p", p, "-o", "command="], capture_output=True,
                                                                 text=True).stdout]
    try:
        wait_beat(rig)
        end = time.time() + 15
        while len(running()) != 1 and time.time() < end:
            time.sleep(0.1)
        time.sleep(1)
        assert running() == [(lock / "pid").read_text().strip()]
    finally:
        for p in running():
            os.kill(int(p), signal.SIGTERM)
        end = time.time() + 10
        while running() and time.time() < end:
            time.sleep(0.05)


def test_a_tool_call_just_after_a_daemon_you_started_is_killed_leaves_the_restart_to_you(rig):
    rig.start("gloss", 1000)
    wait_beat(rig)
    rig.daemon.terminate()
    rig.daemon.wait(timeout=10)
    run_hook("handoff.py", {"hook_event_name": "PostToolUse", "session_id": SID},
             dict(rig.env, TMUX=f"{rig.tmux[-1]},1,0", TMUX_PANE=rig.target))
    assert "daemon-revived" not in rig.daemon_log()


def test_a_daemon_killed_during_a_long_turn_is_back_to_hand_off_after_it(rig):
    rig.start("gloss=", 600000, session=SID, turn=10, hooked=False, revives=True)
    wait_beat(rig)
    rig.daemon.terminate()
    rig.daemon.wait(timeout=10)
    assert "IDLE" not in rig.events() and "daemon-revived" not in rig.daemon_log()
    os.utime(rig.signals / "daemon.log", (time.time() - 70, time.time() - 70))
    typed = rig.wait_typed(3, timeout=40)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    assert rig.daemon_log().count(f"daemon-revived {rig.target} pid=") == 1


def test_the_daemon_keeps_a_heartbeat_only_while_it_runs(rig):
    rig.start("gloss", 1000)
    beat = rig.signals / ".daemon.lock" / "heartbeat"
    end = time.time() + 5
    while not beat.exists() and time.time() < end:
        time.sleep(0.1)
    first = beat.stat().st_mtime
    time.sleep(1.5)
    assert beat.stat().st_mtime > first
    rig.daemon.terminate()
    rig.daemon.wait(timeout=10)
    assert not beat.exists()


def test_a_daemon_started_before_its_tmux_server_waits_for_it_and_leaves_the_default_servers_files_alone(rig):
    later = rig.tmux[:2] + [f"{rig.sockets}/later"]
    rig.env["COMPACTO_TMUX"] = " ".join(later)
    theirs = {"0.ctx": "%0\t300000\t300000\n", "0.hooked": "s-default\n", "0.transcript": "s-default\t/t.jsonl\n"}
    for name, line in theirs.items():
        (rig.signals / name).write_text(line)
    lock = rig.signals / ".daemon.lock"
    rig.start_daemon()
    time.sleep(2)
    assert not (lock / "heartbeat").exists() and not (lock / "server").exists()
    subprocess.run(later + ["new-session", "-d", "-s", "t", "cat"], env=rig.env, check=True)
    try:
        end = time.time() + 10
        while not (lock / "server").exists() and time.time() < end:
            time.sleep(0.1)
        assert (lock / "server").read_text() == "tmux-later\n"
        time.sleep(1.5)
        assert (lock / "heartbeat").exists()
        assert {name: (rig.signals / name).read_text() for name in theirs} == theirs
    finally:
        subprocess.run(later + ["kill-server"], capture_output=True)


@pytest.mark.parametrize("rig", ["other"], indirect=True)
def test_a_daemon_on_another_tmux_server_compacts_and_resumes_its_pane_under_that_servers_names(rig):
    rig.start("gloss", 300000)
    typed = rig.wait_typed(2)
    assert typed[0] == "/compact" and typed[1].startswith("/resume ")
    rig.wait_log(f"resume-confirmed {rig.target}@tmux-other ")
    assert (rig.signals / ".daemon.lock" / "server").read_text() == "tmux-other\n"
    assert (rig.signals / ".daemon.server").read_text() == "tmux-other\n"
    assert not [p.name for p in rig.signals.iterdir() if p.name[0].isdigit()]
    log = rig.daemon_log()
    assert f"resume-sent {rig.target}@tmux-other {typed[1][len('/resume '):]}\n" in log
    assert not re.search(r"^\S+ \S+ \S+ %\d+( |$)", log, re.M), log


@pytest.mark.parametrize("rig,theirs", [("default", "tmux-x"), ("other", "")], indirect=["rig"],
                         ids=["the daemon on the default server", "the daemon on another server"])
def test_a_daemon_leaves_the_signals_of_another_tmux_servers_panes_alone(rig, theirs):
    rig.start("gloss", 100000, daemon=False)
    time.sleep(1.1)
    rig.fork("own-fork")
    n, key, end = rig.target.lstrip("%"), f"{theirs}_" if theirs else "", f"\t{theirs}\n" if theirs else "\n"
    foreign = {f"{key}{n}.ctx": f"{rig.target}\t300000\t300000{end}",
               f"{key}{n}.resume": f"{rig.target}\tforeign-fork{end}", f"{key}9.ctx": f"%9\t1000\t1000{end}"}
    for name, line in foreign.items():
        (rig.signals / name).write_text(line)
    rig.start_daemon()
    rig.wait_for("TYPED /resume own-fork")
    time.sleep(3)
    assert rig.typed() == ["/resume own-fork"]
    assert {name: (rig.signals / name).read_text() for name in foreign} == foreign


def test_in_an_equals_window_a_fork_from_before_a_handoff_is_compacted_afresh_after_it(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.fork("pre-handoff-fork", age=5)
    rig.keys("/compact-handoff", "Enter")
    rig.wait_for("IDLE")
    rig.start_daemon()
    typed = rig.wait_typed(3)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    assert "/resume pre-handoff-fork" not in typed
    assert "resume-stale" in rig.daemon_log()


def test_a_compaction_asked_for_soon_after_the_last_one_is_not_held_by_its_line_on_screen(rig):
    rig.start("gloss", 100000, daemon=False, note="\n".join([COMPACT, *drawn(WORKED)]))
    rig.want(100000)
    rig.start_daemon()
    rig.wait_for("TYPED /resume ")       # the fork still shows that older "❯ /compact"
    time.sleep(2)                        # past the re-arm grace, as a fork that grows back takes far longer
    rig.want(1000)
    typed = rig.wait_typed(4)
    assert typed[2] == "/compact" and typed[3].startswith("/resume ")


def test_a_compaction_asked_for_again_while_the_last_one_is_stuck_in_the_queue_is_not_stacked(rig):
    rig.start("gloss", 100000, daemon=False, compact="freeze")
    rig.want(100000)
    rig.start_daemon()
    rig.wait_for("FROZEN")
    time.sleep(1.1)                      # so this size is newer than the /compact in whole seconds too
    rig.report(100000)
    rig.want(100000)                     # Claude Code asked again, in a turn the stuck /compact waited behind
    time.sleep(4)                        # past the re-arm grace and the floor between compactions
    assert rig.typed() == ["/compact"]


@pytest.mark.parametrize("plays", ["freeze", "ok"], ids=["stuck in the queue", "made its fork"])
@pytest.mark.parametrize("again", [False, True], ids=["asked once", "asked again since"])
def test_a_compaction_asked_for_is_typed_again_after_a_small_drop_only_if_asked_again(rig, plays, again):
    no_auto_resume(rig)
    rig.start("gloss", 100000, daemon=False, compact=plays)
    rig.want(90000)                      # asked for at 90k, in a turn that went on to 100k
    rig.start_daemon()
    rig.wait_for("FROZEN" if plays == "freeze" else "COMPACTED")
    time.sleep(1)                        # the daemon has noted the size it typed at by then
    if again:
        rig.want(95000)
    rig.report(95000)
    time.sleep(6)                        # past the re-arm grace and the floor between compactions
    assert rig.typed() == ["/compact"] * (2 if again else 1)


COMPACT = "❯ /compact"
QUEUED = "  ⎿  Queued · ctrl+x ctrl+s to send now"
WORKED = ("precompact blocked (manual); preview at /w/p.md. Summarized middle with sonnet. Compressed fork written. Resume in "
          "this chat with:  /resume 4eefd22c   (or  claude --resume 4eefd22c  from a new shell).")
REFUSED = ("precompact: /compact-handoff started at 14:00:00 and hasn't finished (still running, or its turn was interrupted), "
           "so compacting now could lose what it was saving. Run /compact again within 2 minutes to compact anyway.")
FAILED = ("precompact blocked (manual); preview at /w/p.md. Fork not created: no summary, fork skipped Summary error: model "
          "'sonnet' (200k) failed: claude exit=1 stdout=You've hit your session limit stderr= (middle kept raw in preview).")
UNWRITTEN = ("precompact blocked (manual); preview at /w/p.md. Summarized middle with sonnet. Fork not created: OSError: "
             "[Errno 28] No space left on device")
TURN = ["", "❯ go on", "", "⏺ Done.", "", "✻ Worked for 3s · done 11:09", ""]


def crlf(lines):
    return [line + "\r" for line in lines]


@pytest.mark.parametrize("locale", ["en_US.UTF-8", "C"])
@pytest.mark.parametrize("lines,read", [
    pytest.param([COMPACT, *drawn(WORKED)], "pending", id="worked"),
    pytest.param([COMPACT, *drawn(REFUSED)], "pending", id="refused"),
    pytest.param([COMPACT, *drawn(FAILED)], "failed", id="failed"),
    pytest.param([COMPACT, *drawn(UNWRITTEN)], "failed", id="its-fork-was-not-written"),
    pytest.param([COMPACT, "  ⎿ \u00a0Error during compaction: API Error"], "failed", id="failed-natively"),
    pytest.param([COMPACT, QUEUED], "pending", id="queued"),
    pytest.param([COMPACT], "pending", id="queued-with-no-line-under-it"),
    pytest.param([COMPACT, *drawn(FAILED), COMPACT, QUEUED], "pending", id="failed-then-queued"),
    pytest.param([COMPACT, *drawn(FAILED), COMPACT], "pending", id="failed-then-queued-with-no-line-under-it"),
    pytest.param([COMPACT, *drawn(FAILED), "  /compact"], "pending", id="failed-then-queued-with-no-pointer"),
    pytest.param([COMPACT, *drawn(FAILED), COMPACT, *drawn(WORKED)], "pending", id="failed-then-worked"),
    pytest.param([COMPACT, *drawn(FAILED), COMPACT + " keep the notes", *drawn(WORKED)], "pending",
                 id="failed-then-worked-with-instructions"),
    pytest.param([COMPACT, *drawn(WORKED), COMPACT, *drawn(FAILED)], "failed", id="worked-then-failed"),
    pytest.param([COMPACT, COMPACT, *drawn(FAILED)], "failed", id="queued-before-one-that-failed"),
    pytest.param([COMPACT, *drawn(REFUSED), *TURN], "pending", id="refused-then-a-turn"),
    pytest.param([COMPACT, *drawn(REFUSED), *TURN, COMPACT, *drawn(FAILED)], "failed", id="refused-then-a-turn-then-failed"),
    pytest.param([COMPACT, *drawn(FAILED), *TURN], "failed", id="failed-then-a-turn"),
    *(pytest.param([COMPACT, *drawn(FAILED, w)], "failed", id=f"failed-{w}-wide") for w in (11, 16, 23, 40, 60)),
    *(pytest.param([COMPACT, *drawn(UNWRITTEN, w)], "failed", id=f"its-fork-was-not-written-{w}-wide") for w in (11, 16, 23, 40)),
    *(pytest.param([COMPACT, *drawn(WORKED, w)], "pending", id=f"worked-{w}-wide") for w in (11, 16, 23, 40, 60)),
    pytest.param(drawn(FAILED, 40)[1:], "failed", id="failed-its-command-off-the-top"),
    pytest.param(drawn(FAILED, 40)[-2:], "failed", id="failed-only-its-end-left"),
    pytest.param(drawn(WORKED, 40)[1:], "", id="worked-its-command-off-the-top"),
    pytest.param(crlf([COMPACT, *drawn(UNWRITTEN, 16)]), "failed", id="failed-crlf"),
    pytest.param(crlf([COMPACT, *drawn(FAILED), COMPACT, QUEUED]), "pending", id="failed-then-queued-crlf"),
    pytest.param([COMPACT, "⏺ Compaction blocked by PreCompact hook"], "pending", id="queued-above-prose"),
    pytest.param([COMPACT, *drawn(WORKED), "", "⏺ A failed one reads", "  Fork not created: no summary"], "pending",
                 id="worked-then-prose-on-a-failed-one"),
    pytest.param(["⏺ Type /compact yourself."], "", id="prose"),
])
def test_only_a_compact_whose_own_result_says_it_failed_stops_counting_as_pending(tmp_path, lines, read, locale):
    screen = [*lines, "", "─" * 40, "❯\u00a0", "─" * 40]
    assert read_compact(tmp_path, screen, locale) == read


TALL, SMALL = (120, 30), (60, 12)        # a /compact's result pushes its own line off the top of the small one
sizes = pytest.mark.parametrize("size", [TALL, SMALL], ids=["tall pane", "small pane"])


@sizes
def test_a_failed_compact_is_tried_again_after_the_back_off(rig, size):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "3"
    rig.start("gloss", 300000, compact="fail,ok", size=size)
    rig.wait_for("COMPACT_FAILED")
    assert (COMPACT in rig.screen()) == (size == TALL)
    typed = rig.wait_typed(3)
    assert typed[:2] == ["/compact", "/compact"] and typed[2].startswith("/resume ")
    first, second = rig.times("TYPED /compact")
    assert second - first >= 3


def test_a_failed_compact_claude_code_asked_for_is_tried_again(rig):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "3"
    rig.start("gloss", 170000, daemon=False, compact="fail,ok")
    rig.want(170000)
    rig.start_daemon()
    typed = rig.wait_typed(3)
    assert typed[:2] == ["/compact", "/compact"] and typed[2].startswith("/resume ")
    assert rig.daemon_log().count(", asked by Claude Code") == 2


def no_auto_resume(rig):
    (rig.home / ".claude" / "precompact.conf").write_text(f"auto_compact_at={THRESH}\n")


@sizes
@pytest.mark.parametrize("asked", [False, True], ids=["over the threshold", "asked by Claude Code"])
def test_a_compact_that_made_its_fork_is_not_typed_again(rig, size, asked):
    no_auto_resume(rig)                  # so the pane stays in the old session, at its size
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "2"
    msgs = 100000 if asked else 300000
    rig.start("gloss", msgs, size=size, daemon=False)
    if asked:
        rig.want(msgs)
    rig.start_daemon()
    rig.wait_for("COMPACTED")
    assert (COMPACT in rig.screen()) == (size == TALL)
    if size == TALL:
        time.sleep(1.1)
        rig.report(msgs)
    time.sleep(9)                        # past three back-offs
    assert rig.typed() == ["/compact"]


def test_a_failed_compact_is_not_tried_again_once_one_you_typed_made_its_fork(rig):
    no_auto_resume(rig)
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "4"
    rig.start("gloss", 300000, compact="fail,ok")
    rig.wait_for("COMPACT_FAILED")
    rig.keys("/compact keep the notes", "Enter")
    rig.wait_for("COMPACTED")
    time.sleep(9)                        # past two back-offs
    assert rig.typed() == ["/compact", "/compact keep the notes"]


def cut_short_handoff(rig):
    """A handoff of session SID ended with Esc, so with no Stop: the hook refuses the first /compact after it."""
    rig.signal("handoff").write_text(f"running\t{SID}\tp-handoff\t{int(time.time())}\t\n")


def test_a_refused_compact_is_not_typed_again_as_that_would_confirm_yours(rig):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "7"
    rig.start("gloss", 300000, daemon=False, session=SID)
    cut_short_handoff(rig)
    rig.start_daemon()
    rig.wait_for("COMPACT_BLOCKED")
    rig.keys("/compact", "Enter")        # refused too, and a third one 5 s after it wouldn't be
    time.sleep(1.5)
    rig.report(300000)
    time.sleep(10)                       # past the back-off
    assert rig.typed() == ["/compact", "/compact"]
    assert not [e for e in rig.events() if e.startswith("COMPACTED")]


@pytest.mark.parametrize("refused", [False, True], ids=["made its fork", "was refused"])
def test_a_compact_you_typed_that_did_not_fail_is_not_followed_by_the_daemons(rig, refused):
    no_auto_resume(rig)
    rig.start("gloss", 300000, daemon=False, session=SID)
    if refused:
        cut_short_handoff(rig)
    rig.keys("/compact", "Enter")
    rig.wait_for("COMPACT_BLOCKED" if refused else "COMPACTED")
    time.sleep(5)                        # from here the hook would take another one as your go-ahead
    rig.start_daemon()
    time.sleep(4)
    assert rig.typed() == ["/compact"]


def test_a_fork_you_resumed_is_not_compacted_at_the_size_of_the_session_it_replaced(rig):
    rig.env.update(COMPACTO_POLL_SECS="2", COMPACTO_COMPACT_COOLDOWN="2")
    # A fork shows an earlier /compact that failed, not the one that made it.
    rig.start("gloss", 300000, daemon=False, note="\n".join([COMPACT, *drawn(FAILED)]))
    sent = rig.signal("compacting")
    sent.touch()
    os.utime(sent, (time.time() - 60, time.time() - 60))
    rig.start_daemon()
    rig.wait_log("release")
    rig.report(0)                        # the fork's own size comes a moment after its screen
    time.sleep(5)
    assert rig.typed() == []


def another_session(rig, size):
    """The id of a session of this project that its last reply left at this size."""
    other = "6c2e4d3f-9e5b-4f7c-8d1e-2b3c4d5e6f70"
    rig.transcript.with_name(f"{other}.jsonl").write_text(json.dumps(
        {"type": "assistant", "message": {"role": "assistant", "usage": {"input_tokens": size}}}) + "\n")
    return other


def open_session(rig, command, size):
    """Types the command that opens another session, and gives the daemon time to act on the size it then reports."""
    rig.keys(command, "Enter")
    end = time.time() + 15
    while not (rig.signal("ctx").exists() and f"\t{size}\t" in rig.signal("ctx").read_text()) and time.time() < end:
        time.sleep(0.1)
    time.sleep(2)


# What each run of the status line takes once another session is opened.
statusline = pytest.mark.parametrize("secs", ["0", "3"], ids=["fast status line", "slow status line"])


@statusline
@pytest.mark.parametrize("msgs,first", [(300000, []), (900000, ["/compact-handoff"])],
                         ids=["plain window", "past force_handoff_at"])
def test_a_fork_you_resume_is_not_compacted_for_an_older_compact_on_its_screen_that_failed(rig, msgs, first, secs):
    no_auto_resume(rig)
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "4"
    rig.start("gloss", msgs, compact="fail,ok", statusline=",".join(["0"] * (1 + len(first)) + [secs]))
    rig.wait_for("COMPACT_FAILED")
    rig.keys("/compact", "Enter")
    rig.wait_for("COMPACTED")
    fork = rig.made()
    time.sleep(5)                        # past the back-off
    open_session(rig, f"/resume {fork}", 1000)
    assert COMPACT in rig.screen()
    assert rig.typed() == [*first, "/compact", "/compact", f"/resume {fork}"]


@statusline
@pytest.mark.parametrize("asked", [False, True], ids=["over the threshold", "asked by Claude Code"])
@pytest.mark.parametrize("cleared", [False, True], ids=["another session", "cleared"])
def test_a_session_you_open_is_not_compacted_for_the_one_before_it(rig, cleared, asked, secs):
    no_auto_resume(rig)
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "3"
    msgs = 100000 if asked else 300000
    rig.start("gloss", msgs, daemon=False, statusline=f"0,{secs}")
    if asked:
        rig.want(msgs)
    rig.start_daemon()
    rig.wait_for("COMPACTED")
    time.sleep(1.1)
    rig.report(msgs)                     # newer than the /compact, as after a turn
    time.sleep(3.5)                      # past the back-off
    # The other session is over the size Claude Code asked at, and under the threshold.
    command, size = ("/clear", 0) if cleared else (f"/resume {another_session(rig, 150000)}", 150000)
    open_session(rig, command, size)
    assert rig.typed() == ["/compact", command]


@statusline
def test_a_session_you_go_back_to_gets_its_own_handoff_not_the_one_of_the_session_you_left(rig, secs):
    no_auto_resume(rig)
    fail_a_compact_after_its_handoff(rig, "gloss", 900000, statusline=f"0,0,0,0,{secs}")
    other = another_session(rig, 950000)
    rig.keys(f"/resume {other}", "Enter")
    rig.wait_for("COMPACTED", timeout=60)
    age_the_handoff(rig)
    time.sleep(5.5)                      # past the back-off
    rig.keys(f"/resume {SID}", "Enter")
    typed = rig.wait_typed(8, timeout=60)
    assert typed[:8] == ["/compact-handoff", "/compact", f"/resume {other}", "/compact-handoff", "/compact",
                         f"/resume {SID}", "/compact-handoff", "/compact"]


def test_a_failed_compact_is_still_tried_again_and_its_fork_resumed_once_with_a_slow_status_line(rig):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "3"
    rig.start("gloss", 300000, compact="fail,ok", statusline="0,3")
    rig.wait_log("resume-confirmed", timeout=30)
    time.sleep(3)
    assert rig.typed() == ["/compact", "/compact", f"/resume {rig.made()}"]


def test_a_fork_whose_size_comes_in_just_as_its_resume_is_typed_again_is_not_resumed_a_third_time(rig):
    # A poll longer than the second /resume takes, so the daemon looks for the size only once that one's hook has run.
    rig.env.update(COMPACTO_POLL_SECS="3", COMPACTO_RESUME_RETRY_SECS="2", COMPACTO_RESUME_GIVEUP="12")
    rig.start("gloss", 300000, statusline="0,typed")
    rig.wait_log("resume-confirmed", timeout=30)
    assert rig.typed() == ["/compact"] + [f"/resume {rig.made()}"] * 2


def test_resuming_a_session_starts_the_daemon_where_none_runs(rig):
    rig.start("gloss", 300000, daemon=False)
    rig.keys(f"/resume {another_session(rig, 300000)}", "Enter")
    typed = rig.wait_typed(3)
    assert typed[1] == "/compact" and typed[2].startswith("/resume ")


@pytest.mark.parametrize("asked", [False, True], ids=["over the threshold", "asked by Claude Code"])
def test_a_compact_whose_keys_were_lost_is_typed_again_once_the_pane_reports_its_size(rig, asked):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "2"
    msgs = 100000 if asked else 300000
    rig.start("gloss", msgs, daemon=False, compact="lost,ok")
    if asked:
        rig.want(msgs)
    rig.start_daemon()
    rig.wait_for("LOST")
    time.sleep(5)                        # past two back-offs: it could be one that worked, scrolled off the top
    assert rig.typed() == ["/compact"]
    rig.report(msgs)
    assert rig.wait_typed(2)[1] == "/compact"


def test_a_compact_tried_again_that_sticks_in_the_queue_is_not_stacked(rig):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "2"
    rig.start("gloss", 300000, compact="fail,freeze")
    rig.wait_for("FROZEN", timeout=30)
    time.sleep(1.1)
    rig.report(300000)
    time.sleep(6)                        # past two more back-offs
    assert rig.typed() == ["/compact", "/compact"]


def age_the_handoff(rig):
    """Makes the finished handoff too old to count as one just typed by hand."""
    state = rig.signal("handoff")
    *kept, ended = state.read_text().rstrip("\n").split("\t")
    state.write_text("\t".join([*kept, str(int(ended) - 600)]) + "\n")


def test_in_an_equals_window_an_old_handoff_typed_by_hand_is_followed_by_a_fresh_one(rig):
    rig.start("gloss=", 600000, daemon=False, session=SID)
    rig.keys("/compact-handoff", "Enter")
    rig.wait_for("IDLE")
    age_the_handoff(rig)
    rig.start_daemon()
    assert rig.wait_typed(3)[:3] == ["/compact-handoff", "/compact-handoff", "/compact"]


def fail_a_compact_after_its_handoff(rig, window="gloss=", msgs=600000, statusline="0"):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "4"
    rig.start(window, msgs, compact="fail,ok", session=SID, statusline=statusline)
    rig.wait_for("COMPACT_FAILED")
    age_the_handoff(rig)


def test_in_an_equals_window_a_failed_compact_is_tried_again_without_another_handoff(rig):
    fail_a_compact_after_its_handoff(rig)
    typed = rig.wait_typed(4)
    assert typed[:3] == ["/compact-handoff", "/compact", "/compact"] and typed[3].startswith("/resume ")


@pytest.mark.parametrize("turn", ["toolturn", "work"], ids=["ended by itself", "cut short with Esc"])
def test_in_an_equals_window_a_turn_after_a_failed_compact_brings_a_fresh_handoff(rig, turn):
    fail_a_compact_after_its_handoff(rig)
    rig.keys(turn, "Enter")
    typed = rig.wait_typed(5, timeout=60)
    assert typed[:5] == ["/compact-handoff", "/compact", turn, "/compact-handoff", "/compact"]


@pytest.mark.parametrize("window", ["gloss", "gloss!", "gloss="])
def test_another_session_you_resume_after_a_failed_compact_gets_its_own_handoff(rig, window):
    fail_a_compact_after_its_handoff(rig, window, 900000)     # past force_handoff_at, so any window hands off
    other = another_session(rig, 900000)
    rig.keys(f"/resume {other}", "Enter")
    typed = rig.wait_typed(5, timeout=60)
    assert typed[:5] == ["/compact-handoff", "/compact", f"/resume {other}", "/compact-handoff", "/compact"]


def test_in_an_equals_window_a_retry_held_by_a_draft_needs_no_handoff_once_it_is_gone(rig):
    fail_a_compact_after_its_handoff(rig)
    rig.keys("hello")
    rig.wait_log("handoff-held")
    assert rig.typed() == ["/compact-handoff", "/compact"]
    rig.keys(*["BSpace"] * 5)
    assert rig.wait_typed(3)[2] == "/compact"


@pytest.mark.parametrize("window,msgs,asked,first", [
    ("gloss", 300000, False, []), ("gloss", 170000, True, []), ("gloss=", 600000, False, ["/compact-handoff"])],
    ids=["plain window", "asked by Claude Code", "equals window"])
def test_a_compact_that_keeps_failing_backs_off_to_the_longer_wait(rig, window, msgs, asked, first):
    rig.env.update(COMPACTO_COMPACT_COOLDOWN="2", COMPACTO_WEDGE_BACKOFF="60")
    rig.start(window, msgs, compact="fail", daemon=False)
    if asked:
        rig.want(msgs)
    rig.start_daemon()
    rig.wait_log("WEDGED", timeout=60)
    time.sleep(6)                        # past two of the shorter waits
    assert rig.typed() == first + ["/compact"] * 4


def test_a_fork_written_while_the_daemon_holds_an_older_one_is_not_overwritten(rig):
    rig.start("gloss", 100000, daemon=False)
    rig.fork("old-fork")
    rig.start_daemon()
    end = time.time() + 10
    while not rig.signal("resume.busy").exists() and time.time() < end:
        time.sleep(0.05)
    rig.fork("new-fork")                 # the hook's next fork, while the daemon settles before typing the old one
    rig.keys("work", "Enter")
    rig.wait_for("TYPED /resume ")
    assert rig.typed() == ["work", "/resume new-fork"]


@pytest.mark.parametrize("old_hooks", [False, True])
def test_in_an_equals_window_a_fork_a_turn_outlived_after_its_handoff_is_handed_off_afresh(rig, old_hooks):
    rig.start("gloss=", 600000, resume="eat,ok", old_hooks=old_hooks)
    typed = rig.wait_typed(6)
    resumes = [t for t in typed if t.startswith("/resume ")]
    assert typed[:6] == ["/compact-handoff", "/compact", resumes[0], "/compact-handoff", "/compact", resumes[1]]
    assert resumes[0] != resumes[1]
    assert "resume-stale" in rig.daemon_log()


def test_a_draft_in_the_input_box_holds_a_left_compaction(rig):
    rig.start("gloss", 100000, daemon=False, draft="hello")
    rig.want(100000)
    rig.start_daemon()
    time.sleep(3)
    assert rig.typed() == []
    rig.keys(*["BSpace"] * 5)
    rig.wait_for("TYPED /compact")


@pytest.mark.parametrize("client", [False, True], ids=["nobody attached", "another window on screen"])
def test_a_scrolled_pane_nobody_is_viewing_is_scrolled_back_and_handed_off(rig, client):
    rig.start("gloss=", 600000, daemon=False)
    if client:
        rig.other_window()
        rig.attach()
        rig.show_other_window()
    rig.scroll()
    rig.start_daemon()
    rig.wait_for("TYPED /compact-handoff")
    assert not rig.scrolled()
    assert "unscrolled" in rig.daemon_log()


def test_the_window_on_screen_stays_scrolled_with_a_marker_and_hands_off_once_scrolled_back(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.watch_markers()
    rig.attach()
    rig.scroll()
    rig.start_daemon()
    rig.wait_marker("^")
    time.sleep(2)
    assert rig.scrolled() and rig.typed() == []
    assert rig.daemon_log().count("handoff-scrolled") == 1
    rig.keys("-X", "cancel")
    rig.wait_for("TYPED /compact-handoff")
    rig.wait_marker("")
    assert "unscrolled" not in rig.daemon_log()


def test_leaving_a_scrolled_window_lets_its_handoff_run(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.other_window()
    rig.attach()
    rig.scroll()
    rig.start_daemon()
    time.sleep(2)
    assert rig.scrolled() and rig.typed() == []
    rig.show_other_window()
    rig.wait_for("TYPED /compact-handoff")
    assert not rig.scrolled()


def test_a_scrolled_pane_keeps_its_place_until_its_turn_ends(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.keys("work", "Enter")
    rig.wait_for("TYPED work")
    rig.scroll()
    assert int(rig.pane("#{scroll_position}")) > 0
    rig.watch_markers()
    rig.start_daemon()
    rig.wait_marker("^")
    assert rig.scrolled() and rig.typed() == ["work"]
    rig.wait_for("TYPED /compact-handoff")
    assert not rig.scrolled()


def test_a_scrolled_pane_with_a_draft_keeps_its_place(rig):
    rig.start("gloss=", 600000, draft="hello", daemon=False)
    rig.scroll()
    rig.start_daemon()
    time.sleep(3)
    assert rig.scrolled() and rig.typed() == []


@pytest.mark.parametrize("window,msgs,hooked", [("gloss", 600000, True), ("gloss!", 600000, True),
                                                ("gloss=", 300000, True), ("gloss=", 600000, False)],
                         ids=["plain window", "opted out", "under the threshold", "no hooks"])
def test_a_pane_the_daemon_would_not_hand_off_keeps_its_place_and_gets_no_marker(rig, window, msgs, hooked):
    rig.start(window, msgs, hooked=hooked, daemon=False)
    rig.watch_markers()
    rig.scroll()
    rig.start_daemon()
    time.sleep(3)
    assert rig.scrolled() and rig.typed() == []
    assert rig.pane("#{@cc_state}") == ""


def test_a_pane_scrolled_during_its_handoff_is_scrolled_back_for_its_compact(rig):
    rig.start("gloss=", 600000)
    rig.wait_for("TYPED /compact-handoff")
    rig.scroll()
    assert rig.wait_typed(2)[:2] == ["/compact-handoff", "/compact"]


def test_a_mode_that_copy_commands_cannot_leave_is_held_and_logged_once(rig):
    rig.start("gloss=", 600000, daemon=False)
    subprocess.run(rig.tmux + ["choose-tree", "-t", rig.target], check=True)
    assert rig.scrolled()
    rig.start_daemon()
    time.sleep(2)
    assert rig.scrolled() and rig.typed() == []
    log = rig.daemon_log()
    assert log.count("handoff-scrolled") == 1 and "unscrolled" not in log


def test_a_chooser_opened_over_the_scrolled_window_on_screen_keeps_its_marker_and_gets_no_keys(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.watch_markers()
    rig.attach()
    rig.scroll()
    rig.start_daemon()
    rig.wait_marker("^")
    subprocess.run(rig.tmux + ["choose-tree", "-t", rig.target], check=True)
    assert rig.pane("#{pane_in_mode}") == "2"
    time.sleep(3)
    assert rig.pane("#{pane_in_mode} #{pane_mode} #{@cc_state}") == "2 tree-mode ^"
    assert rig.typed() == []
    log = rig.daemon_log()
    assert log.count("handoff-scrolled") == 1 and "handoff-not-typed" not in log


def test_a_chooser_over_a_scrolled_window_nobody_is_viewing_is_held_too(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.watch_markers()
    rig.scroll()
    subprocess.run(rig.tmux + ["choose-tree", "-t", rig.target], check=True)
    rig.start_daemon()
    rig.wait_marker("^")
    time.sleep(2)
    assert rig.pane("#{pane_in_mode} #{pane_mode}") == "2 tree-mode" and rig.typed() == []
    log = rig.daemon_log()
    assert log.count("handoff-scrolled") == 1 and "unscrolled" not in log and "handoff-not-typed" not in log


def test_a_chooser_over_a_scrolled_plain_window_gets_no_compact(rig):
    rig.start("gloss", 600000, daemon=False)
    rig.scroll()
    subprocess.run(rig.tmux + ["choose-tree", "-t", rig.target], check=True)
    rig.start_daemon()
    time.sleep(3)
    assert rig.pane("#{pane_in_mode} #{pane_mode}") == "2 tree-mode" and rig.typed() == []
    assert "fire" not in rig.daemon_log() and not rig.signal("compacting").exists()


def start_daemon_and_expect_held(rig):
    rig.watch_markers()
    rig.start_daemon()
    rig.wait_marker("^")
    time.sleep(2)
    assert rig.scrolled() and rig.typed() == []
    log = rig.daemon_log()
    assert log.count("handoff-scrolled") == 1 and "unscrolled" not in log


def test_a_window_on_screen_also_linked_into_a_detached_session_keeps_its_scroll(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.attach()
    subprocess.run(rig.tmux + ["new-session", "-d", "-s", "other", "cat"], env=rig.env, check=True)
    subprocess.run(rig.tmux + ["link-window", "-s", "t:0", "-t", "other:5"], check=True)
    rig.scroll()
    assert rig.pane("#{session_name} #{window_active} #{session_attached}") == "other 1 0"
    start_daemon_and_expect_held(rig)


def test_a_window_on_screen_in_one_session_of_a_group_keeps_its_scroll(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.other_window()
    subprocess.run(rig.tmux + ["new-session", "-d", "-s", "t2", "-t", "t"], env=rig.env, check=True)
    subprocess.run(rig.tmux + ["select-window", "-t", "t2:9"], check=True)
    rig.attach()
    rig.attach("t2")
    rig.scroll()
    assert rig.pane("#{session_name} #{window_active} #{session_attached}") == "t2 0 1"
    start_daemon_and_expect_held(rig)


def test_a_tmux_that_cannot_count_viewers_holds_a_scrolled_pane(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.tmux_without("window_active_clients")
    rig.scroll()
    start_daemon_and_expect_held(rig)


def test_a_tmux_that_cannot_report_modes_still_gets_its_compact(rig):
    rig.start("gloss", 300000, daemon=False)
    rig.tmux_without("pane_in_mode")
    rig.start_daemon()
    rig.wait_for("TYPED /compact")


def test_the_marker_goes_when_the_window_loses_its_equals(rig):
    rig.start("gloss=", 600000, daemon=False)
    rig.watch_markers()
    rig.attach()
    rig.scroll()
    rig.start_daemon()
    rig.wait_marker("^")
    subprocess.run(rig.tmux + ["rename-window", "-t", rig.target, "gloss"], check=True)
    rig.wait_marker("")
    assert rig.scrolled()


def test_each_scroll_that_holds_a_handoff_back_is_logged_once(rig):
    rig.start("gloss=", 600000, draft="hello", daemon=False)
    rig.attach()
    rig.scroll()
    rig.start_daemon()
    time.sleep(1.5)
    rig.keys("-X", "cancel")
    time.sleep(1)
    rig.scroll()
    time.sleep(1.5)
    assert rig.daemon_log().count("handoff-scrolled") == 2


@pytest.mark.parametrize("window", ["gloss!", "gloss"])
def test_past_force_handoff_at_any_window_hands_off_then_compacts(rig, window):
    rig.start(window, 300000, context=900000)
    typed = rig.wait_typed(3)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    assert "force_handoff_at" in rig.daemon_out.read_text()


def test_under_force_handoff_at_a_bang_window_is_left_alone(rig):
    rig.start("gloss!", 300000, context=790000)
    time.sleep(4)
    assert rig.typed() == []


@pytest.mark.parametrize("window,first", [("gloss!", None), ("gloss", "/compact")])
def test_with_force_handoff_at_off_windows_keep_their_own_rules(rig, window, first):
    (rig.home / ".claude" / "precompact.conf").write_text(f"auto_compact_at={THRESH}\nauto_resume=1\nforce_handoff_at=0\n")
    rig.start(window, 300000, context=900000)
    time.sleep(4)
    assert rig.typed()[:1] == ([first] if first else [])


@pytest.mark.parametrize("window,compacts", [("gloss", True), ("gloss!", False), ("gloss=", False)],
                         ids=["plain window", "opted out", "equals window"])
def test_past_force_handoff_at_a_handoff_that_never_starts_leaves_the_pane_to_its_windows_rule(rig, window, compacts):
    rig.start(window, 900000, handoff="ignore")
    if compacts:
        typed = rig.wait_typed(3)
        assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    else:
        rig.wait_log("never started")
        time.sleep(3)
        assert rig.typed() == ["/compact-handoff"]
    assert "never started" in rig.daemon_log()


def test_past_force_handoff_at_claude_codes_own_compaction_runs_when_the_handoff_never_starts(rig):
    rig.start("gloss", 100000, context=900000, handoff="ignore", daemon=False)
    rig.want(900000)
    rig.start_daemon()
    typed = rig.wait_typed(3)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    assert ", asked by Claude Code" in rig.daemon_log()


def test_a_session_whose_handoff_never_started_is_not_reminded_or_forced_again(rig):
    rig.env["COMPACTO_COMPACT_COOLDOWN"] = "1"
    rig.start("gloss!", 300000, context=900000, handoff="ignore")
    rig.wait_log("never started")
    rig.keys("toolturn", "Enter")
    rig.wait_for("IDLE")
    rig.keys("turn", "Enter")
    rig.wait_for("AUTO_COMPACT_BLOCKED")
    time.sleep(4)
    assert rig.typed() == ["/compact-handoff", "toolturn", "turn"]
    assert not [e for e in rig.events() if e.startswith("REMINDED")]
    assert "AUTO_COMPACT_BLOCKED precompact: '!' in the tmux window name opts this session out of auto-compaction" \
        in rig.events()


def test_a_handoff_that_never_started_in_another_session_does_not_count(rig):
    rig.start("gloss!", 300000, context=900000, daemon=False)
    rig.signal("nohandoff").write_text(f"{uuid.uuid4()}\n")
    rig.start_daemon()
    typed = rig.wait_typed(3)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")


def test_past_force_handoff_at_a_session_without_the_hooks_keeps_its_windows_rule(rig):
    rig.start("gloss", 900000, hooked=False)
    typed = rig.wait_typed(2, timeout=15)
    assert typed[:1] == ["/compact"] and typed[1].startswith("/resume ")


@pytest.mark.parametrize("runs,owed", [("its source", True), ("the copy", True), ("another session", False)])
def test_a_slim_copy_is_handed_off_only_while_the_pane_runs_it_or_its_source(rig, runs, owed):
    rig.start("gloss!", 1000, daemon=False)
    current = rig.signal("hooked").read_text().split("\n")[0]
    other, copy = str(uuid.uuid4()), str(uuid.uuid4())
    source, copy = {"its source": (current, copy), "the copy": (other, current), "another session": (other, copy)}[runs]
    rig.signal("slim").write_text(f"{source}\t{copy}\n")
    rig.start_daemon()
    if owed:
        assert rig.wait_typed(2)[:2] == ["/compact-handoff", "/compact"]
    else:
        time.sleep(4)
        assert rig.typed() == [] and rig.signal("slim").exists()


def test_a_handoff_typed_by_hand_is_not_doubled_while_its_turn_ends(rig):
    rig.start("gloss=", 600000, handoff="lateidle", daemon=False)
    rig.keys("/compact-handoff", "Enter")
    rig.wait_for("IDLE_BEFORE_STOP")
    rig.start_daemon()
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:2] == ["/compact-handoff", "/compact"]
    assert "handoff-sent" not in rig.daemon_log()


def start_turn_then_daemon(rig, turn):
    """The daemon would hand off an idle pane past force_handoff_at at once, so it starts once the turn is under way."""
    rig.keys(turn, "Enter")
    rig.wait_for(f"TYPED {turn}")
    rig.start_daemon()


def test_a_handoff_claude_runs_itself_is_followed_by_compact_not_a_second_one(rig):
    rig.start("gloss!", 300000, context=900000, daemon=False)
    start_turn_then_daemon(rig, "skillturn")
    rig.wait_for("COMPACTED", timeout=30)
    assert rig.typed()[:2] == ["skillturn", "/compact"]
    assert "handoff-sent" not in rig.daemon_log()


def test_past_force_handoff_at_claude_is_reminded_mid_turn_and_handed_off_after(rig):
    rig.start("gloss!", 300000, context=900000, daemon=False)
    start_turn_then_daemon(rig, "toolturn")
    rig.wait_for("REMINDED", timeout=10)
    assert "900k" in next(e for e in rig.events() if e.startswith("REMINDED"))
    typed = rig.wait_typed(4)
    assert typed[:3] == ["toolturn", "/compact-handoff", "/compact"]


def test_a_handoff_refused_at_the_context_limit_runs_in_a_slim_copy(rig):
    rig.stuck()
    rig.start("gloss", 300000, context=974000, limit="yes,no")
    typed = rig.wait_typed(5, timeout=60)
    assert typed[0] == "/compact-handoff" and typed[1].startswith("/resume ")
    assert typed[2:4] == ["/compact-handoff", "/compact"] and typed[4].startswith("/resume ")
    slim = typed[1].split()[1]
    assert (rig.transcript.parent / f"{slim}.jsonl").exists() and typed[4] != typed[1]
    log = rig.daemon_log()
    assert "limit-slim" in log and f"limit-resume {rig.target} {slim}" in log
    assert not rig.signal("slim").exists()


def test_a_slim_copy_refused_at_the_limit_too_is_left_alone(rig):
    rig.stuck()
    rig.start("gloss=", 600000, context=974000, limit="yes")
    end = time.time() + 60
    while "limit-wedged" not in rig.daemon_log() and time.time() < end:
        time.sleep(0.2)
    rig.signal("ctx").write_text(f"{rig.target}\t974000\t600000\n")   # past force_handoff_at too, which mustn't undo the wedge
    time.sleep(4)
    typed = rig.typed()
    assert typed[0] == "/compact-handoff" and typed[1].startswith("/resume ") and typed[2:] == ["/compact-handoff"]
    log = rig.daemon_log()
    assert log.count("limit-wedged") == 1 and log.count("limit-slim") == 1


def test_after_a_wedge_its_source_session_is_not_sent_back_to_the_refused_copy(rig):
    rig.stuck()
    rig.start("gloss", 300000, context=974000, limit="yes", daemon=False)
    rig.keys("/compact-handoff", "Enter")
    rig.wait_for("REFUSED")
    source = rig.signal("handoff").read_text().split("\t")[1]
    copy = "00000000-0000-4000-8000-000000000000"
    (rig.transcript.parent / f"{copy}.jsonl").write_text("")
    rig.signal("slim").write_text(f"{source}\t{copy}\twedged\n")
    rig.start_daemon()
    time.sleep(5)
    assert not [t for t in rig.typed() if t.startswith("/resume")]


@pytest.mark.parametrize("python", [None, "false"], ids=["no such Python", "a Python that can't open it"])
def test_the_daemon_says_when_it_cannot_run_slim_fork(rig, python):
    rig.env["COMPACTO_PYTHON"] = python or str(rig.home / "no-python")
    rig.start_daemon()
    end = time.time() + 10
    while "stays stuck" not in rig.daemon_out.read_text() and time.time() < end:
        time.sleep(0.2)
    assert "a handoff refused at the context limit stays stuck" in rig.daemon_out.read_text()


def test_a_waiting_dialog_keeps_its_marker_in_a_scrolled_window(rig):
    rig.start("gloss=", 600000, dialog=True, daemon=False)
    rig.watch_markers()
    rig.attach()
    rig.start_daemon()
    rig.wait_marker("?")
    rig.scroll()
    time.sleep(2)
    assert "handoff-scrolled" in rig.daemon_log()
    assert rig.pane("#{@cc_state}") == "?" and rig.typed() == []


SID = "5b1f3c2e-8d4a-4e6b-9c0d-1a2b3c4d5e6f"


def stops(rig, grace=1, wait=60, gap=1, tries=3):
    rig.env.update(COMPACTO_FORCE_STOP_GRACE=str(grace), COMPACTO_FORCE_STOP_WAIT=str(wait),
                   COMPACTO_FORCE_STOP_GAP=str(gap), COMPACTO_FORCE_STOP_TRIES=str(tries))


def test_past_force_handoff_at_a_turn_that_runs_on_is_stopped_with_esc_then_handed_off(rig):
    stops(rig, grace=3)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60)
    typed = rig.wait_typed(3, timeout=40)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    assert rig.events().count("ESC") == 1 and "INTERRUPTED" in rig.events()
    # The daemon counts whole seconds, so a 3 s grace can end just over 2 s in.
    assert rig.times("ESC")[0] - rig.times("TURN")[0] > 1.5
    assert f"force-stop {rig.target} ctx=850000 esc 1/3 (Claude was thinking)" in rig.daemon_log()
    assert (f"Esc 1/3 into {rig.target} (Claude was thinking; ctx=850000 >= force_handoff_at 800000)"
            in rig.daemon_out.read_text())
    assert "⏺ fake claude" in rig.signal("keyscreen").read_text()


def test_a_tool_call_that_runs_holds_the_esc_until_its_result_is_in(rig):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, tool=5)
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.times("ESC")[0] >= rig.times("TOOL_DONE")[0]
    log = rig.daemon_log()
    assert f"force-stop-waiting {rig.target} ctx=850000 (a tool call is running)" in log
    assert "esc 1/3 (Claude was thinking)" in log


@pytest.mark.parametrize("older,line,event", [
    ("hooked", "{}\np-before\n", "PostToolUse"), ("forcenote", "{}\tp-before\t850000\n", "Stop")],
    ids=["in its first turn", "in a later turn"])
def test_a_stop_goes_by_the_session_that_runs_not_by_the_one_before_it(rig, older, line, event):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, tool=5, hooked=False, daemon=False)
    before = str(uuid.uuid4())
    refused = {"type": "user", "promptId": "p-compact", "message": {"content": "<command-name>/compact</command-name>"}}
    (rig.transcript.parent / f"{before}.jsonl").write_text(json.dumps(refused) + "\n")
    rig.signal(older).write_text(line.format(before))
    os.utime(rig.signal(older), (time.time() - 60, time.time() - 60))
    rig.start_daemon()
    wait_beat(rig)
    run_hook("handoff.py", {"hook_event_name": event, "session_id": SID, "prompt_id": "p-1",
                            "transcript_path": str(rig.transcript)}, dict(rig.env, TMUX_PANE=rig.target))
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.times("ESC")[0] >= rig.times("TOOL_DONE")[0]


def write_text(rig):
    """Claude's first text of the turn that runs. Returns the time just before."""
    now = time.time()
    with rig.transcript.open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "I'm on it."}]}}) + "\n")
    return now


def test_a_turn_with_nothing_written_yet_gets_no_esc_until_something_is(rig):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, writes_after="60")
    rig.wait_log("Claude hasn't written anything yet", timeout=30)
    time.sleep(4)       # the daemon looks again meanwhile, and logs it only once
    wrote = write_text(rig)
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.times("ESC")[0] >= wrote
    rig.wait_log("esc 1/3 (Claude was thinking)")
    assert rig.daemon_log().count(f"force-stop-waiting {rig.target} ctx=850000 (Claude hasn't written anything yet)") == 1


def test_a_turn_that_starts_writing_late_gets_its_grace_again(rig):
    stops(rig, grace=6)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, writes_after="60")
    rig.wait_log("Claude hasn't written anything yet", timeout=30)
    wrote = write_text(rig)
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.times("ESC")[0] - wrote > 3


def test_a_dialog_over_a_turn_with_nothing_written_yet_still_takes_its_esc(rig):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, turn_dialog=True, writes_after="60")
    rig.wait_log("Claude hasn't written anything yet", timeout=30)
    wrote = write_text(rig)
    rig.wait_for("INTERRUPTED", timeout=30)
    esc = rig.times("ESC")
    assert len(esc) == 2 and esc[0] < wrote <= esc[1] and "DIALOG_CLOSED" in rig.events()


def test_a_message_that_starts_as_the_handoff_ends_is_not_pushed_back_into_the_box(rig):
    stops(rig, grace=1)
    rig.start("gloss=", 600000, context=850000, session=SID, turn=7, turn_typed="can you add that rule", writes_after="6",
              hooked=False, daemon=False)
    finished_handoff(rig, True)
    rig.start_daemon()
    typed = rig.wait_typed(3, timeout=50)
    assert typed[:2] == ["/compact-handoff", "/compact"] and typed[2].startswith("/resume ")
    assert "PUT_BACK" not in rig.events() and "handoff-held" not in rig.daemon_log()


def test_a_message_queued_behind_a_stopped_turn_is_not_pushed_back_into_the_box(rig):
    stops(rig, grace=1, gap=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=8, queued="can you add that rule", writes_after="0,6")
    typed = rig.wait_typed(2, timeout=50)
    assert typed[:2] == ["/compact-handoff", "/compact"]
    assert "INTERRUPTED" in rig.events() and "PUT_BACK" not in rig.events()


def test_a_tool_call_that_runs_past_the_wait_is_stopped_all_the_same(rig):
    stops(rig, grace=1, wait=3)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, tool=-1)
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.times("ESC")[0] - rig.times("TURN")[0] > 2.5
    assert "esc 1/3 (a tool call still ran after 3s)" in rig.daemon_log()


def test_in_git_bash_python_is_given_the_transcript_in_its_windows_form(rig):
    # Git Bash's pwd -W prints the C:/... form; this stand-in prints "W:" for "C:".
    rig.env["BASH_FUNC_pwd%%"] = '() { if [ "${1:-}" = -W ]; then printf "W:%s\\n" "$PWD"; else builtin pwd "$@"; fi; }'
    calls, python = rig.home / "python-calls", rig.home / "python"
    python.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                      f"open({str(calls)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                      "os.execv(sys.executable, [sys.executable] + [a[2:] if a.startswith('W:') else a for a in sys.argv[1:]])\n")
    python.chmod(0o755)
    rig.env["COMPACTO_PYTHON"] = str(python)
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60)
    rig.wait_for("INTERRUPTED", timeout=30)
    checks = [c for c in map(json.loads, calls.read_text().splitlines()) if "no-tool-running" in c]
    assert checks and {c[-1] for c in checks} == {f"W:{rig.transcript}"}


@pytest.mark.parametrize("window,context,skill,conf", [
    ("gloss=", 790000, False, ""), ("gloss!", 850000, True, ""), ("gloss!", 850000, False, "force_stop=0\n")],
    ids=["under force_handoff_at", "the turn runs its own handoff", "force_stop off"])
def test_a_turn_that_is_not_due_a_stop_runs_to_its_end(rig, window, context, skill, conf):
    stops(rig, grace=0)
    (rig.home / ".claude" / "precompact.conf").write_text(f"auto_compact_at={THRESH}\nauto_resume=1\n{conf}")
    rig.start(window, 600000, context=context, session=SID, turn=5, turn_skill=skill)
    first = "/compact" if skill else "/compact-handoff"
    assert rig.wait_typed(1, timeout=20)[:1] == [first]
    assert "ESC" not in rig.events() and rig.times(f"TYPED {first}")[0] > rig.times("IDLE")[0]


def test_escs_come_a_gap_apart_and_stop_after_the_tries(rig):
    stops(rig, grace=0, gap=2, tries=3)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=12, deaf=True)
    rig.wait_for("IDLE", timeout=30)
    t = rig.times("ESC")
    assert len(t) == 3 and all(b - a > 1.9 for a, b in zip(t, t[1:]))
    assert rig.daemon_log().count(f"force-stop-failed {rig.target} ctx=850000 (still busy after 3 Escs)") == 1
    assert rig.daemon_out.read_text().count("is still busy after 3 Escs; its turn is left to run") == 1


def test_a_dialog_over_a_turn_is_closed_first_then_the_turn_stopped(rig):
    stops(rig, grace=1, gap=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, turn_dialog=True)
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.events().count("ESC") == 2 and "DIALOG_CLOSED" in rig.events()
    t = rig.times("ESC")
    assert t[1] - t[0] > 0.9
    log = rig.daemon_log()
    assert "esc 1/3 (a dialog)" in log and "esc 2/3 (Claude was thinking)" in log


def test_a_handoff_queued_behind_the_turn_runs_once_the_esc_stops_it(rig):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, queued="/compact-handoff", daemon=False)
    sent = rig.signal("handoffsent")
    sent.touch()
    os.utime(sent, (time.time() - 3600, time.time() - 3600))
    rig.start_daemon()
    rig.wait_for("COMPACTED", timeout=40)
    assert "RAN_QUEUED /compact-handoff" in rig.events() and rig.typed()[:1] == ["/compact"]
    assert "handoff-failed" not in rig.daemon_log()


def finished_handoff(rig, typed_by_daemon):
    """A handoff of session SID that ended 20 s ago, with no turn ended since."""
    now = int(time.time())
    if typed_by_daemon:
        sent = rig.signal("handoffsent")
        sent.touch()
        os.utime(sent, (now - 40, now - 40))
    rig.signal("handoff").write_text(f"done\t{SID}\tp-handoff\t{now - 30}\t{now - 20}\n")
    rig.signal("hooked").write_text(f"{SID}\np-handoff\n")


@pytest.mark.parametrize("typed_by_daemon", [True, False], ids=["typed by the daemon", "typed by hand"])
def test_a_turn_stopped_after_a_finished_handoff_brings_a_fresh_handoff(rig, typed_by_daemon):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, hooked=False, daemon=False)
    finished_handoff(rig, typed_by_daemon)
    rig.start_daemon()
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.wait_typed(2, timeout=30)[:2] == ["/compact-handoff", "/compact"]


def test_an_esc_that_refuses_a_call_after_a_finished_handoff_brings_a_fresh_handoff(rig):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, tool=-1, turn_dialog=True, permission=True,
              hooked=False, daemon=False)
    finished_handoff(rig, True)
    rig.start_daemon()
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.wait_typed(2, timeout=30)[:2] == ["/compact-handoff", "/compact"]
    assert rig.events().count("ESC") == 1 and "esc 1/3 (a dialog)" in rig.daemon_log()


def test_the_handoffs_own_turn_kept_going_by_a_stop_hook_is_stopped_then_compacted(rig):
    stops(rig, grace=1)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, turn_prompt="p-handoff", hooked=False,
              daemon=False)
    finished_handoff(rig, True)
    rig.start_daemon()
    rig.wait_for("INTERRUPTED", timeout=30)
    typed = rig.wait_typed(2, timeout=30)
    assert typed[0] == "/compact" and typed[1].startswith("/resume ")


def test_a_stopped_turn_that_cant_be_told_from_the_handoffs_brings_a_fresh_handoff(rig):
    stops(rig, grace=1, wait=1)
    rig.start("gloss!", 300000, context=850000, turn=60, turn_prompt="p-handoff", hooked=False, daemon=False)
    finished_handoff(rig, True)
    rig.start_daemon()
    rig.wait_for("INTERRUPTED", timeout=30)
    assert rig.wait_typed(2, timeout=30)[:2] == ["/compact-handoff", "/compact"]


def test_a_dialog_left_over_a_session_at_the_limit_is_closed_so_its_slim_copy_can_run(rig):
    stops(rig, grace=1)
    rig.stuck()
    rig.start("gloss", 300000, context=974000, limit="yes,no", raw=True, stale_dialog=True)
    typed = rig.wait_typed(2, timeout=60)
    assert typed[0] == "/compact-handoff" and typed[1].startswith("/resume ")
    assert "DIALOG_CLOSED" in rig.events()
    rig.wait_log(f"limit-resume {rig.target}")
    assert "(a dialog over a session at the context limit)" in rig.daemon_log()


def test_a_wait_that_is_not_a_number_falls_back_to_its_default(rig):
    stops(rig, grace=0)
    rig.env["COMPACTO_FORCE_STOP_WAIT"] = "5m"
    rig.start("gloss!", 300000, context=850000, session=SID, turn=8, tool=-1)
    rig.wait_for("IDLE", timeout=20)
    assert "ESC" not in rig.events() and rig.daemon.poll() is None
    assert f"force-stop-waiting {rig.target} ctx=850000 (a tool call is running)" in rig.daemon_log()


def test_tries_that_are_not_a_number_fall_back_to_five(rig):
    stops(rig, grace=0, gap=1)
    rig.env["COMPACTO_FORCE_STOP_TRIES"] = "x"
    rig.start("gloss!", 300000, context=850000, session=SID, turn=16, deaf=True)
    rig.wait_for("IDLE", timeout=30)
    assert rig.events().count("ESC") == 5 and "(still busy after 5 Escs)" in rig.daemon_log()


def test_a_session_whose_handoff_never_started_gets_no_esc(rig):
    stops(rig, grace=0)
    rig.start("gloss=", 600000, context=850000, session=SID, turn=8, daemon=False)
    rig.signal("nohandoff").write_text(SID + "\n")
    rig.start_daemon()
    rig.wait_for("IDLE", timeout=20)
    assert "ESC" not in rig.events()


def test_a_dialog_over_a_running_handoff_stays_until_the_handoff_ends(rig):
    stops(rig, grace=0)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=8, turn_skill=True, turn_dialog=True)
    assert rig.wait_typed(1, timeout=30)[:1] == ["/compact"]
    ev = rig.events()
    assert ev.count("ESC") == 1 and ev.index("IDLE") < ev.index("ESC") < ev.index("DIALOG_CLOSED")
    assert "esc 1/3 (a dialog)" in rig.daemon_log()


@pytest.mark.parametrize("spinner", ["Compacting conversation", "Running PreCompact hooks"],
                         ids=["Claude Code's own", "the plugin's hook"])
def test_a_compaction_that_runs_past_force_handoff_at_is_not_stopped(rig, spinner):
    stops(rig, grace=0)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=5, compacting=spinner)
    rig.wait_for("IDLE", timeout=20)
    assert "ESC" not in rig.events()


@pytest.mark.parametrize("note", ["⏺ Compacting conversation runs the hook",
                                  "⏺ Running PreCompact hooks… took 2m"])
def test_a_turn_whose_text_mentions_a_compaction_is_still_stopped(rig, note):
    stops(rig, grace=0)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=60, note=note)
    rig.wait_for("INTERRUPTED", timeout=20)


def test_a_scrolled_pane_gets_no_esc(rig):
    stops(rig, grace=0)
    rig.start("gloss!", 300000, context=850000, session=SID, turn=8, daemon=False)
    rig.scroll()
    rig.start_daemon()
    time.sleep(4)
    assert rig.scrolled() and "force-stop" not in rig.daemon_log()
