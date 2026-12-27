import json
import os
import pathlib
import re
import subprocess
import sys
import textwrap

import pytest

HOOKS = pathlib.Path(__file__).resolve().parents[1] / "plugins" / "context-compacto" / "hooks"
sys.path.insert(0, str(HOOKS))


@pytest.fixture
def env(tmp_path):
    """Hook environment aimed at temp dirs: never the real signal dir or precompact.conf."""
    e = {k: v for k, v in os.environ.items()
         if not k.startswith(("COMPACTO_", "PRECOMPACT_", "TMUX", "CLAUDE_"))}
    e["HOME"] = str(tmp_path / "home")
    e["COMPACTO_SIGNAL_DIR"] = str(tmp_path / "signals")
    e["TMUX_PANE"] = "%7"
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    return e


def run_hook(script, payload, env, args=()):
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, str(HOOKS / script), *args], input=raw,
                          capture_output=True, text=True, env=env, timeout=60)


def drawn(said, width=115):
    """The lines Claude Code draws under a /compact the hook blocked with these words, wrapped at the pane's width."""
    first, *rest = textwrap.wrap(f"Compaction blocked by PreCompact hook: {said}", width)
    return [f"  ⎿ \u00a0{first}", *("     " + line for line in rest)]


def read_compact(tmp_path, screen, locale="C"):
    """How the daemon reads the newest /compact on a pane's screen: "failed", "pending", or "" for neither."""
    daemon = (HOOKS / "compacto-resume-daemon.sh").read_text()
    checks = [re.search(rf"^{name}\(\) \{{.*?^\}}", daemon, re.S | re.M).group(0)
              for name in ("compact_failed", "pane_pending_compact")]
    shown = tmp_path / "screen"
    shown.write_text("\n".join(screen) + "\n")
    script = "\n".join(['shown() { cat "$SCREEN"; }', "TMUX_CMD=shown", *checks,
                        "compact_failed %0 && echo failed", "pane_pending_compact %0 && echo pending"])
    r = subprocess.run(["bash", "-c", script], env=dict(os.environ, LC_ALL=locale, SCREEN=str(shown)),
                       capture_output=True, text=True)
    assert r.stderr == ""
    return " ".join(r.stdout.split())
