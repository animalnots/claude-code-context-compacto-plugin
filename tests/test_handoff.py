import importlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

import pytest

from conftest import HOOKS, run_hook

S1, S2 = "11111111-aaaa-4bbb-8ccc-000000000001", "22222222-aaaa-4bbb-8ccc-000000000002"
P1, P2 = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"


def expansion(command="compact-handoff", session=S1, prompt=P1):
    return {"hook_event_name": "UserPromptExpansion", "session_id": session, "prompt_id": prompt,
            "expansion_type": "slash_command", "command_name": command, "command_args": "",
            "prompt": "/" + command}


def stop(session=S1, prompt=P1, event="Stop", transcript=None):
    p = {"hook_event_name": event, "session_id": session, "stop_hook_active": False,
         "last_assistant_message": "It is safe to compact.", "background_tasks": []}
    if prompt is not None:
        p["prompt_id"] = prompt
    if transcript is not None:
        p["transcript_path"] = str(transcript)
    return p


def tool_call(tool="Bash", tool_input=None, session=S1, prompt=P1, agent=None, transcript="/p/s1.jsonl"):
    p = {"hook_event_name": "PostToolUse", "session_id": session, "prompt_id": prompt, "transcript_path": transcript,
         "tool_name": tool, "tool_input": tool_input or {}, "tool_response": {}, "tool_use_id": "toolu_1"}
    if agent:
        p.update(agent_id=agent, agent_type="general-purpose")
    return p


def handoff_skill(**kw):
    return tool_call("Skill", {"skill": "compact-handoff"}, **kw)


def signals(env):
    return pathlib.Path(env["COMPACTO_SIGNAL_DIR"])


def state_file(env, key="7"):
    return signals(env) / f"{key}.handoff"


def read_fields(env, key="7"):
    return state_file(env, key).read_text().rstrip("\n").split("\t")


@pytest.fixture
def handoff(env, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("COMPACTO_", "PRECOMPACT_", "TMUX")):
            monkeypatch.delenv(k)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import handoff as mod
    return importlib.reload(mod)


def test_handoff_expansion_records_running(env):
    r = run_hook("handoff.py", expansion(), env)
    assert r.returncode == 0 and r.stdout == ""
    state, session, prompt, started, ended = read_fields(env)
    assert (state, session, prompt, ended) == ("running", S1, P1, "")
    assert started.isdigit()


def test_other_command_expansion_records_nothing(env):
    run_hook("handoff.py", expansion("review"), env)
    assert not state_file(env).exists()


def test_configured_command_name_is_used_without_its_slash(env):
    conf = pathlib.Path(env["HOME"]) / ".claude" / "precompact.conf"
    conf.write_text("handoff_command=/my-handoff\n")
    run_hook("handoff.py", expansion("compact-handoff"), env)
    assert not state_file(env).exists()
    run_hook("handoff.py", expansion("my-handoff"), env)
    assert read_fields(env)[0] == "running"


def test_stop_of_the_same_turn_finishes_the_handoff(env):
    run_hook("handoff.py", expansion(), env)
    r = run_hook("handoff.py", stop(), env)
    assert r.returncode == 0 and r.stdout == ""
    state, session, prompt, started, ended = read_fields(env)
    assert (state, session, prompt) == ("done", S1, P1)
    assert ended.isdigit() and int(ended) >= int(started)


def test_stop_of_a_later_turn_marks_the_handoff_cut_short(env):
    # An interrupted turn fires no Stop, so the next Stop carries the next prompt's id.
    run_hook("handoff.py", expansion(), env)
    run_hook("handoff.py", stop(prompt=P2), env)
    assert read_fields(env)[0] == "aborted"


def test_stop_without_prompt_id_changes_nothing(env):
    run_hook("handoff.py", expansion(), env)
    run_hook("handoff.py", stop(prompt=None), env)
    assert read_fields(env)[0] == "running"


def test_stop_from_another_session_changes_nothing(env):
    run_hook("handoff.py", expansion(), env)
    run_hook("handoff.py", stop(session=S2, prompt=P2), env)
    assert read_fields(env)[0] == "running"


def test_stop_failure_of_the_same_turn_marks_failed(env):
    run_hook("handoff.py", expansion(), env)
    run_hook("handoff.py", stop(event="StopFailure"), env)
    assert read_fields(env)[0] == "failed"


def test_stop_failure_of_a_later_turn_marks_cut_short(env):
    run_hook("handoff.py", expansion(), env)
    run_hook("handoff.py", stop(prompt=P2, event="StopFailure"), env)
    assert read_fields(env)[0] == "aborted"


def test_a_finished_handoff_ignores_later_stops(env):
    run_hook("handoff.py", expansion(), env)
    run_hook("handoff.py", stop(), env)
    run_hook("handoff.py", stop(prompt=P2), env)
    assert read_fields(env)[0] == "done"


def test_stop_stamps_the_pane_with_its_session_and_turn(env, tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}\n")
    run_hook("handoff.py", stop(transcript=transcript), env)
    stamp = pathlib.Path(env["COMPACTO_SIGNAL_DIR"]) / "7.hooked"
    assert stamp.read_text() == f"{S1}\n{P1}\n"


def test_a_stop_without_a_prompt_id_stamps_only_the_session(env, tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}\n")
    run_hook("handoff.py", stop(prompt=None, transcript=transcript), env)
    stamp = pathlib.Path(env["COMPACTO_SIGNAL_DIR"]) / "7.hooked"
    assert stamp.read_text() == f"{S1}\n"


@pytest.mark.parametrize("transcript", ["missing.jsonl", None])
def test_a_stop_without_a_transcript_on_disk_leaves_the_pane_unstamped(env, tmp_path, transcript):
    run_hook("handoff.py", stop(transcript=transcript and tmp_path / transcript), env)
    assert not list(pathlib.Path(env["COMPACTO_SIGNAL_DIR"]).glob("*.hooked"))


def test_outside_tmux_state_is_keyed_by_session_and_dropped_when_finished(env):
    del env["TMUX_PANE"]
    run_hook("handoff.py", expansion(), env)
    key = "s_" + S1.replace("-", "")
    assert read_fields(env, key)[0] == "running"
    run_hook("handoff.py", stop(), env)
    assert not state_file(env, key).exists()
    assert not list(pathlib.Path(env["COMPACTO_SIGNAL_DIR"]).glob("*.hooked"))


def test_psmux_pane_key_carries_the_server_pid(env):
    env.update(TMUX="/tmp/psmux-4242/default,4242,0", PATH="")
    run_hook("handoff.py", expansion(), env)
    assert read_fields(env, "4242_7")[0] == "running"


SERVERS = {"no tmux server": (None, "7"), "the default server": ("/private/tmp/tmux-501/default,4321,0", "7"),
           "-L test": ("/private/tmp/tmux-501/test,4321,0", "tmux-test_7"),
           "-S /some/path": ("/some/path,4321,0", "tmux-path_7"), "psmux": ("/tmp/psmux-4242/default,4242,0", "4242_7")}


@pytest.mark.parametrize("tmux,key", SERVERS.values(), ids=SERVERS.keys())
def test_a_pane_key_names_the_panes_server_unless_it_is_the_default_tmux_server(env, tmp_path, tmux, key):
    if tmux:
        env.update(TMUX=tmux, PATH="")
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("")
    run_hook("handoff.py", dict(expansion(), transcript_path=str(transcript)), env)
    run_hook("handoff.py", stop(transcript=transcript), env)
    assert sorted(f.name for f in signals(env).iterdir()) == [f"{key}.handoff", f"{key}.hooked", f"{key}.transcript"]


def readme_statusline_export():
    text = (pathlib.Path(__file__).resolve().parents[1] / "plugins" / "context-compacto" / "README.md").read_text()
    start = text.index("```bash\n# --- context-compacto: export live context size") + len("```bash\n")
    return text[start:text.index("```", start)]


@pytest.mark.parametrize("tmux,key", SERVERS.values(), ids=SERVERS.keys())
def test_the_readme_statusline_export_writes_the_size_under_the_key_the_hooks_use(env, tmux, key):
    if tmux:
        env["TMUX"] = tmux
    env["COMPACTO_SIGNAL_DIR"] = str(pathlib.Path(env["HOME"]) / ".claude" / "compacto-signals")
    r = subprocess.run(["bash", "-c", readme_statusline_export()], env=dict(env, CTX="812345", MSG="700000"),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and not r.stderr, r.stderr
    run_hook("handoff.py", expansion(), dict(env, PATH=""))
    assert sorted(f.name for f in signals(env).iterdir()) == [f"{key}.ctx", f"{key}.handoff"]
    server = key.rpartition("_")[0]
    assert (signals(env) / f"{key}.ctx").read_text() == "%7\t812345\t700000" + (f"\t{server}" if server else "") + "\n"


@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"hook_event_name": "Stop"}',
                                 '{"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Skill", "tool_input": []}'])
def test_malformed_input_never_fails_the_hook(env, raw):
    r = run_hook("handoff.py", raw, env)
    assert r.returncode == 0 and r.stdout == ""


DROPPED = {"ctx", "compactwant"}


def opening(source):
    return {"hook_event_name": "SessionStart", "session_id": S2, "transcript_path": "/p/s2.jsonl", "source": source}


@pytest.fixture
def started(env, tmp_path):
    """The script a hook in a tmux pane started. Its bash only notes the one it's given, so no daemon runs."""
    for name, does in (("bash", f"echo \"$1\" > '{tmp_path}/started'"), ("tmux", ":")):
        stub = tmp_path / "bin" / name
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(f"#!/bin/sh\n{does}\n")
        stub.chmod(0o755)
    env.update(PATH=f"{tmp_path / 'bin'}:{env['PATH']}", TMUX="/private/tmp/tmux-501/default,4321,0")
    note = tmp_path / "started"

    def read():
        end = time.time() + 10
        while not (note.exists() and note.read_text()) and time.time() < end:
            time.sleep(0.05)
        return note.read_text().rstrip("\n")
    return read


@pytest.fixture
def panes(env, started):
    """Files of pane 7 on every server and of pane 8, for the SessionStart hook."""
    del env["TMUX"]
    signals(env).mkdir()
    for key in {key for _, key in SERVERS.values()} | {"8", ""}:
        for name in DROPPED | {"compacting", "handoff", "hooked"}:
            (signals(env) / f"{key}.{name}").write_text("x\n")
    return lambda: {f.name for f in signals(env).iterdir()} - {"daemon.log"}


@pytest.mark.parametrize("source", ["resume", "clear"])
@pytest.mark.parametrize("tmux,key", SERVERS.values(), ids=SERVERS.keys())
def test_another_session_in_a_pane_drops_the_size_and_request_of_the_last_one_there(env, panes, tmux, key, source):
    if tmux:
        env["TMUX"] = tmux
    before = panes()
    assert run_hook("sessionstart_notice.py", opening(source), env).returncode == 0
    assert before - panes() == {f"{key}.{name}" for name in DROPPED}


@pytest.mark.parametrize("tmux,key", SERVERS.values(), ids=SERVERS.keys())
def test_while_the_daemon_confirms_its_own_resume_in_a_pane_nothing_is_dropped_there(env, panes, tmux, key):
    if tmux:
        env["TMUX"] = tmux
    (signals(env) / f"{key}.resumewant").touch()
    before = panes()
    assert run_hook("sessionstart_notice.py", opening("resume"), env).returncode == 0
    assert panes() == before


def test_the_daemons_resume_in_another_pane_keeps_nothing_in_this_one(env, panes):
    for key in ("8", "tmux-test_7", "4242_7"):
        (signals(env) / f"{key}.resumewant").touch()
    before = panes()
    run_hook("sessionstart_notice.py", opening("resume"), env)
    assert before - panes() == {f"7.{name}" for name in DROPPED}


def test_a_session_whose_entrypoint_is_the_screen_drops_them_too(env, panes):
    env["CLAUDE_CODE_ENTRYPOINT"] = "cli"
    before = panes()
    run_hook("sessionstart_notice.py", opening("resume"), env)
    assert before - panes() == {f"7.{name}" for name in DROPPED}


def test_another_session_drops_a_request_left_where_no_size_is(env, panes):
    (signals(env) / "7.ctx").unlink()
    run_hook("sessionstart_notice.py", opening("resume"), env)
    assert "7.compactwant" not in panes()


def test_outside_tmux_another_session_drops_nothing(env, panes):
    del env["TMUX_PANE"]
    before = panes()
    assert run_hook("sessionstart_notice.py", opening("resume"), env).returncode == 0
    assert panes() == before


@pytest.mark.parametrize("payload,entrypoint", [
    ("", None), ("not json", None), ("[]", None), ("{}", None), (opening("startup"), None), (opening("compact"), None),
    (opening(["resume"]), None), (opening("resume"), "sdk-cli"), (opening("resume"), "sdk-py"), (opening("resume"), "sdk-ts")],
    ids=["empty", "not json", "a list", "no source", "startup", "compact", "a source that is a list", "claude -p",
         "the Python SDK", "the TypeScript SDK"])
def test_any_other_session_start_drops_nothing_and_still_starts_the_daemon(env, panes, started, payload, entrypoint):
    env["TMUX"] = "/private/tmp/tmux-501/default,4321,0"
    if entrypoint:
        env["CLAUDE_CODE_ENTRYPOINT"] = entrypoint
    before = panes()
    r = run_hook("sessionstart_notice.py", payload, env)
    assert r.returncode == 0 and r.stderr == ""
    assert panes() == before
    assert started() == str(DAEMON)


DAEMON = HOOKS / "compacto-resume-daemon.sh"
EVENTS = {"a typed handoff": expansion(), "a tool call": tool_call(), "a subagent's tool call": tool_call(agent="a20afdcdd"),
          "a finished turn": stop(), "a failed turn": stop(event="StopFailure"), "a payload with no session": {}}


@pytest.mark.parametrize("payload", EVENTS.values(), ids=EVENTS.keys())
def test_any_hook_event_starts_a_daemon_that_died(env, started, payload):
    r = run_hook("handoff.py", payload, env)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    assert started() == str(DAEMON)
    assert re.fullmatch(r"[-0-9]{10} [:0-9]{8} daemon-revived %7 pid=\d+\n", events(env))


def left_behind(env, beat_age=None, pid=None, log_age=None):
    """What a daemon left: its lock with its pid and last heartbeat, and its log, last written log_age seconds ago."""
    lock = signals(env) / ".daemon.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{pid or 99999999}\n")
    for path, age in ((lock / "heartbeat", beat_age), (signals(env) / "daemon.log", log_age)):
        if age is not None:
            path.write_text("")
            os.utime(path, (time.time() - age, time.time() - age))


def test_a_daemon_that_was_killed_outright_is_started_again(env, started):
    left_behind(env, beat_age=70, log_age=70)
    run_hook("handoff.py", tool_call(), env)
    assert started() == str(DAEMON) and "daemon-revived" in events(env)


@pytest.mark.parametrize("why", ["a fresh heartbeat", "it runs but hasn't beaten", "stopped with Ctrl-C", "just stopped or started",
                                 "outside tmux", "no tmux command", "no bash"])
def test_no_daemon_is_started_where_one_runs_or_none_should(env, started, tmp_path, why):
    lives = None
    if why == "it runs but hasn't beaten":
        script = tmp_path / "compacto-resume-daemon.sh"
        script.write_text("sleep 60\n")
        lives = subprocess.Popen(["/bin/sh", str(script)])
    left_behind(env, beat_age=0 if why == "a fresh heartbeat" else 70, pid=lives and lives.pid,
                log_age=50 if why == "just stopped or started" else 70)
    if why == "stopped with Ctrl-C":
        (signals(env) / ".daemon.off").touch()
    if why == "outside tmux":
        del env["TMUX"]
    if why.startswith("no "):
        (tmp_path / "bin" / why.split()[1]).unlink()
        env["PATH"] = str(tmp_path / "bin")
    try:
        r = run_hook("handoff.py", tool_call(), env)
    finally:
        if lives:
            lives.kill()
            lives.wait()
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "") and "daemon-revived" not in events(env)


@pytest.mark.parametrize("socket", ["default", "work"])
@pytest.mark.parametrize("last", ["", "tmux-work"], ids=["the default server", "-L work"])
def test_only_a_session_on_the_dead_daemons_server_starts_it_again(env, started, last, socket):
    env["TMUX"] = f"/private/tmp/tmux-501/{socket},4321,0"
    left_behind(env, beat_age=70, log_age=70)
    (signals(env) / ".daemon.server").write_text(last + "\n")
    run_hook("handoff.py", tool_call(), env)
    assert ("daemon-revived" in events(env)) is (last == ("" if socket == "default" else "tmux-work"))


def test_a_daemon_that_cannot_run_is_not_started_at_every_tool_call(env, started):
    left_behind(env, beat_age=70, log_age=70)
    for _ in range(3):
        run_hook("handoff.py", tool_call(), env)
    assert events(env).count("daemon-revived") == 1


def test_a_new_session_outside_tmux_starts_no_daemon(env, started):
    del env["TMUX"]
    r = run_hook("sessionstart_notice.py", opening("startup"), env)
    assert r.returncode == 0 and "resume daemon" not in r.stdout


def test_a_new_session_starts_the_daemon_at_once_even_after_ctrl_c(env, started):
    left_behind(env, beat_age=70, log_age=0)
    (signals(env) / ".daemon.off").touch()
    r = run_hook("sessionstart_notice.py", opening("startup"), env)
    assert started() == str(DAEMON) and "resume daemon was not running" in json.loads(r.stdout)["systemMessage"]


@pytest.mark.parametrize("hook,payload", [("handoff.py", stop()), ("sessionstart_notice.py", opening("resume"))],
                         ids=["a finished turn", "a resume"])
def test_an_older_session_starts_the_newest_installed_daemon(env, started, tmp_path, hook, payload):
    cache = tmp_path / "cc"
    for version in ("1.5.9", "1.5.29", "1.5.100", "1.6.0", "1.7.0", "2.old"):
        shutil.copytree(HOOKS, cache / version / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    (cache / "1.6.0" / "hooks" / DAEMON.name).unlink()
    (cache / "1.7.0" / ".orphaned_at").touch()
    subprocess.run([sys.executable, str(cache / "1.5.29" / "hooks" / hook)], input=json.dumps(payload), text=True, env=env,
                   check=True, stdout=subprocess.DEVNULL, timeout=60)
    assert started() == str(cache.resolve() / "1.5.100" / "hooks" / DAEMON.name)


def test_claude_running_the_handoff_skill_itself_records_running(env):
    r = run_hook("handoff.py", handoff_skill(), env)
    assert r.returncode == 0 and r.stdout == ""
    state, session, prompt, started, ended = read_fields(env)
    assert (state, session, prompt, ended) == ("running", S1, P1, "")
    assert started.isdigit()


def test_the_turn_that_ran_the_handoff_skill_finishes_it(env):
    run_hook("handoff.py", handoff_skill(), env)
    run_hook("handoff.py", stop(), env)
    assert read_fields(env)[0] == "done"


def test_the_configured_handoff_runs_as_a_skill_too(env):
    (pathlib.Path(env["HOME"]) / ".claude" / "precompact.conf").write_text("handoff_command=/my-handoff\n")
    run_hook("handoff.py", handoff_skill(), env)
    assert not state_file(env).exists()
    run_hook("handoff.py", tool_call("Skill", {"skill": "my-handoff"}), env)
    assert read_fields(env)[0] == "running"


@pytest.mark.parametrize("call", [tool_call("Skill", {"skill": "review"}), tool_call("Bash", {"command": "compact-handoff"}),
                                  handoff_skill(agent="a20afdcddd057fde7"), handoff_skill(prompt=None)],
                         ids=["another skill", "another tool", "a subagent", "no prompt id"])
def test_other_tool_calls_record_no_handoff(env, call):
    if call["prompt_id"] is None:
        del call["prompt_id"]
    run_hook("handoff.py", call, env)
    assert not state_file(env).exists()


def test_a_second_handoff_skill_call_in_the_same_turn_keeps_its_start(env):
    run_hook("handoff.py", handoff_skill(), env)
    first = read_fields(env)
    time.sleep(1.1)
    run_hook("handoff.py", handoff_skill(), env)
    assert read_fields(env) == first


def test_a_handoff_start_records_the_sessions_transcript(env):
    run_hook("handoff.py", dict(expansion(), transcript_path="/p/s1.jsonl"), env)
    assert (signals(env) / "7.transcript").read_text() == f"{S1}\t/p/s1.jsonl\n"
    run_hook("handoff.py", handoff_skill(session=S2, prompt=P2, transcript="/p/s2.jsonl"), env)
    assert (signals(env) / "7.transcript").read_text() == f"{S2}\t/p/s2.jsonl\n"


def test_outside_tmux_a_handoff_start_records_no_transcript(env):
    del env["TMUX_PANE"]
    run_hook("handoff.py", dict(expansion(), transcript_path="/p/s1.jsonl"), env)
    assert not list(signals(env).glob("*.transcript"))


def served(env, ctx, msgs=None, beat_age=0, conf=None, key="7", daemon_server=None):
    """A pane the resume daemon watches: it exports ctx, and the daemon's heartbeat is beat_age seconds old.
    daemon_server is the tmux server the daemon's lock names, as a daemon on any but the default server writes it."""
    sig = signals(env)
    sig.mkdir(parents=True, exist_ok=True)
    server = key.rpartition("_")[0]
    (sig / f"{key}.ctx").write_text(f"%7\t{ctx}\t{ctx if msgs is None else msgs}" + (f"\t{server}" if server else "")
                                    + "\n")
    if beat_age is not None:
        beat = sig / ".daemon.lock" / "heartbeat"
        beat.parent.mkdir(exist_ok=True)
        beat.write_text("")
        os.utime(beat, (time.time() - beat_age, time.time() - beat_age))
        if daemon_server:
            (beat.parent / "server").write_text(daemon_server + "\n")
    if conf is not None:
        (pathlib.Path(env["HOME"]) / ".claude" / "precompact.conf").write_text(conf)


def reminder(r):
    assert r.returncode == 0
    if not r.stdout:
        return None
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    return out["additionalContext"]


def test_past_force_handoff_at_claude_is_asked_to_hand_off_and_end_its_turn(env):
    served(env, 812345)
    text = reminder(run_hook("handoff.py", tool_call(), env))
    assert "812k" in text and "800k" in text and "compact-handoff" in text and "end your turn" in text


def test_under_force_handoff_at_claude_is_told_nothing(env):
    served(env, 799999)
    assert reminder(run_hook("handoff.py", tool_call(), env)) is None


def test_the_reminder_comes_once_a_turn_and_again_each_50k_tokens(env):
    served(env, 810000)
    assert reminder(run_hook("handoff.py", tool_call(), env))
    assert reminder(run_hook("handoff.py", tool_call(), env)) is None
    served(env, 859999)
    assert reminder(run_hook("handoff.py", tool_call(), env)) is None
    served(env, 860000)
    assert reminder(run_hook("handoff.py", tool_call(), env))
    assert reminder(run_hook("handoff.py", tool_call(prompt=P2), env))


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_force_handoff_at_sets_the_point(env, eol):
    served(env, 500000, conf=f"force_handoff_at=500000{eol}")
    assert "500k" in reminder(run_hook("handoff.py", tool_call(), env))


def test_a_conf_saved_with_crlf_line_ends_keeps_threshold_compaction_on(env):
    served(env, 812345, conf="auto_compact_at=265000\r\nauto_resume=1\r\n")
    assert "800k" in reminder(run_hook("handoff.py", tool_call(), env))


def test_no_reminder_once_the_handoff_runs_in_this_turn(env):
    served(env, 900000)
    run_hook("handoff.py", handoff_skill(), env)
    assert reminder(run_hook("handoff.py", tool_call(), env)) is None


@pytest.mark.parametrize("named,reminded", [(S1, False), (S2, True), ("", True)],
                         ids=["this session", "another session", "none"])
def test_a_session_whose_handoff_never_started_gets_no_reminder(env, named, reminded):
    served(env, 900000)
    (signals(env) / "7.nohandoff").write_text(named + "\n")
    assert bool(reminder(run_hook("handoff.py", tool_call(), env))) is reminded


def test_a_handoff_left_running_by_an_earlier_turn_still_gets_the_reminder(env):
    served(env, 900000)
    run_hook("handoff.py", handoff_skill(prompt=P2), env)
    assert reminder(run_hook("handoff.py", tool_call(), env))


@pytest.mark.parametrize("why", ["force_handoff_at=0", "auto_compact_at=0", "force_handoff_at not a number", "no daemon",
                                 "a dead daemon", "a subagent", "outside tmux", "ctx not a number", "msgs not a number",
                                 "no prompt id"])
def test_no_reminder_where_the_daemon_would_not_hand_off(env, why):
    conf = {"force_handoff_at=0": "force_handoff_at=0\n", "auto_compact_at=0": "auto_compact_at=0\n",
            "force_handoff_at not a number": "force_handoff_at=800k\n"}.get(why)
    served(env, "900k" if why == "ctx not a number" else 900000, msgs="1k" if why == "msgs not a number" else None,
           beat_age={"no daemon": None, "a dead daemon": 120}.get(why, 0), conf=conf)
    call = tool_call(agent="a20afdcddd057fde7" if why == "a subagent" else None)
    if why == "outside tmux":
        del env["TMUX_PANE"]
    if why == "no prompt id":
        del call["prompt_id"]
    assert reminder(run_hook("handoff.py", call, env)) is None


def events(env):
    p = signals(env) / "events.log"
    return p.read_text() if p.exists() else ""


def test_each_reminder_goes_to_the_daemons_log(env):
    served(env, 812345)
    assert reminder(run_hook("handoff.py", tool_call(), env))
    assert reminder(run_hook("handoff.py", tool_call(), env)) is None
    assert events(env).count("remind-") == 1 and "remind-sent %7 ctx=812345\n" in events(env)


@pytest.mark.parametrize("why,said", [("no prompt id", "no prompt_id"),
                                      ("a dead daemon", "the resume daemon's heartbeat is stale"),
                                      ("a daemon on another tmux server", "the resume daemon drives another tmux server"),
                                      ("a handoff that never started", "its handoff never started")])
def test_a_turn_past_force_handoff_at_told_nothing_says_why_once(env, why, said):
    served(env, 900000, beat_age=120 if why == "a dead daemon" else 0,
           daemon_server="tmux-test" if why == "a daemon on another tmux server" else None)
    if why == "a handoff that never started":
        (signals(env) / "7.nohandoff").write_text(S1 + "\n")
    call = tool_call()
    if why == "no prompt id":
        del call["prompt_id"]
    for _ in range(2):
        assert reminder(run_hook("handoff.py", call, env)) is None
    assert events(env).count(f"remind-skipped %7 ctx=900000 ({said})") == 1, events(env)


def test_a_pane_on_another_tmux_server_is_reminded_only_by_a_daemon_that_drives_that_server(env):
    env["TMUX"] = "/private/tmp/tmux-501/test,4321,0"
    served(env, 900000, key="tmux-test_7")
    assert reminder(run_hook("handoff.py", tool_call(), env)) is None
    served(env, 900000, key="tmux-test_7", daemon_server="tmux-test")
    assert reminder(run_hook("handoff.py", tool_call(), env))
    assert [ln[20:] for ln in events(env).splitlines()] == [
        "remind-skipped %7@tmux-test ctx=900000 (the resume daemon drives another tmux server)",
        "remind-sent %7@tmux-test ctx=900000"]


@pytest.mark.parametrize("why", ["under force_handoff_at", "reminded already", "the handoff's own turn", "a subagent"])
def test_silence_by_design_is_not_logged(env, why):
    served(env, 799999 if why == "under force_handoff_at" else 900000)
    if why == "reminded already":
        run_hook("handoff.py", tool_call(), env)
    if why == "the handoff's own turn":
        run_hook("handoff.py", handoff_skill(), env)
    run_hook("handoff.py", tool_call(agent="a20afdcddd057fde7" if why == "a subagent" else None), env)
    assert "remind-skipped" not in events(env)


def running(prompt=P1, session=S1):
    return {"state": "running", "session": session, "prompt": prompt, "started": 1000, "ended": None}


def test_guard_blocks_a_manual_compact_during_a_running_handoff(handoff):
    reason = handoff.block_reason(running(), S1, "manual", "", now=2000, guard=None)
    assert "/compact-handoff" in reason and "again" in reason


def test_guard_lets_a_deliberate_repeat_through(handoff):
    assert handoff.block_reason(running(), S1, "manual", "", now=2010, guard=(S1, P1, 2000)) is None


def test_guard_treats_a_second_queued_compact_as_no_repeat(handoff):
    assert handoff.block_reason(running(), S1, "manual", "", now=2002, guard=(S1, P1, 2000))


def test_guard_repeat_expires(handoff):
    assert handoff.block_reason(running(), S1, "manual", "", now=2200, guard=(S1, P1, 2000))


def test_guard_repeat_only_counts_for_the_same_handoff(handoff):
    assert handoff.block_reason(running(P2), S1, "manual", "", now=2010, guard=(S1, P1, 2000))


def test_guard_always_blocks_auto_during_a_running_handoff(handoff):
    assert handoff.block_reason(running(), S1, "auto", "", now=2010, guard=(S1, P1, 2000))


def test_guard_ignores_another_sessions_handoff(handoff):
    assert handoff.block_reason(running(session=S2), S1, "manual", "", now=2000, guard=None) is None


@pytest.mark.parametrize("st", ["done", "aborted", "failed"])
def test_guard_allows_once_the_handoff_turn_is_over(handoff, st):
    state = dict(running(), state=st, ended=1500)
    assert handoff.block_reason(state, S1, "manual", "work", now=2000, guard=None) is None
    assert handoff.block_reason(None, S1, "auto", "work", now=2000, guard=None) is None


def test_equals_window_never_auto_compacts(handoff):
    done = dict(running(), state="done", ended=1500)
    assert "=" in handoff.block_reason(done, S1, "auto", "glossary=", now=2000, guard=None)


def test_equals_window_compacts_by_hand_after_a_finished_handoff(handoff):
    done = dict(running(), state="done", ended=1500)
    assert handoff.block_reason(done, S1, "manual", "glossary=", now=2000, guard=None) is None


@pytest.mark.parametrize("state", [None, "aborted", "failed", "other-session"])
def test_equals_window_needs_a_finished_handoff_or_a_repeat(handoff, state):
    st = None
    if state == "other-session":
        st = dict(running(session=S2), state="done", ended=1500)
    elif state:
        st = dict(running(), state=state, ended=1500)
    assert handoff.block_reason(st, S1, "manual", "glossary=", now=2000, guard=None)
    prompt = st["prompt"] if st and st["session"] == S1 else ""
    assert handoff.block_reason(st, S1, "manual", "glossary=", now=2010, guard=(S1, prompt, 2000)) is None


def test_equals_window_needs_a_handoff_that_covers_the_last_turn_or_a_repeat(handoff):
    done = dict(running(), state="done", ended=1500)
    reason = handoff.block_reason(done, S1, "manual", "glossary=", now=2000, guard=None, last_turn=P2)
    assert "ran after /compact-handoff" in reason and "again" in reason
    assert handoff.block_reason(done, S1, "manual", "glossary=", now=2010, guard=(S1, P1, 2000), last_turn=P2) is None


@pytest.mark.parametrize("last", [P1, "", None], ids=["the handoff's turn", "hooks that stamp no turn", "unknown"])
def test_equals_window_compacts_by_hand_while_the_handoffs_turn_is_the_last(handoff, last):
    done = dict(running(), state="done", ended=1500)
    assert handoff.block_reason(done, S1, "manual", "glossary=", now=2000, guard=None, last_turn=last) is None


@pytest.mark.parametrize("stamp,blocked", [(f"{S1}\n{P2}\n", True), (f"{S1}\n{P1}\n", False), (f"{S2}\n{P2}\n", False),
                                           (f"{S1}\n", False), (f"{S1}\r\n{P2}\r\n", True)],
                         ids=["a later turn", "the handoff's turn", "another session's turn", "no turn stamped",
                              "a later turn, Windows line ends"])
def test_the_guard_reads_the_panes_last_turn(handoff, env, stamp, blocked):
    key = handoff.state_key(S1)
    handoff.write_state(key, dict(running(), state="done", ended=1500))
    (signals(env) / f"{key}.hooked").write_text(stamp)
    assert bool(handoff.check_compaction(S1, "manual", "glossary=")) is blocked


def test_bang_wins_over_equals_for_manual_compacts(handoff):
    assert handoff.block_reason(None, S1, "manual", "review=!", now=2000, guard=None) is None


def test_guard_record_round_trips(handoff):
    key = handoff.state_key(S1)
    assert handoff.read_guard(key) is None
    handoff.record_guard(key, S1, P1, 2000)
    assert handoff.read_guard(key) == (S1, P1, 2000)
