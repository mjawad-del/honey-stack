"""honey CLI: hook | rsi | install | uninstall | doctor | sync | statusline."""
from __future__ import annotations

import json
import os
import sys


def statusline() -> int:
    """Claude statusLine command: [HONEY] badge plus pending RSI review count."""
    from honey import modes, paths
    from honey.rsi import review, store
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    st = store.read_json(paths.path("state", "sessions", paths.session_key("claude", payload.get("session_id", "")) + ".json"), {}) or {}
    if not isinstance(st, dict):
        st = {}
    if st.get("off"):
        badge = "[HONEY off]"
    else:
        badge = "[HONEY:" + modes.selected(st, modes.defaults()["mode"]) + "]"
    n = len(review.pending())
    print(badge + (f" rsi:{n}" if n else ""))
    return 0


def main(argv: list) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252, which cannot print the indicator
        if (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if not argv or argv[0] in ("-h", "--help"):
        print("""usage: honey COMMAND [OPTIONS]

  status [--agent HOST] [--session ID] [--json]   Inspect one session offline
  delusional on|off|auto|status                   Control its saved overlay
  task set|status|verify|run                      Declare scope and record evidence
  task checkpoint|checkpoints|resume|handoff      Save scope or prepare a handoff
  run start|next|status|handoff                   Coordinate workspace steps and checks
  experiment compare FILE FILE [FILE ...]         Rank comparable acceptance reports

  install · uninstall · update · autoupdate · sync · doctor
  bootstrap --agent claude|codex · hook --agent claude|codex · statusline
  ship -m SUBJECT [--pr] [paths…] · rsi … · --version""")
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == 'bootstrap':
        from honey import activation
        return activation.main(rest)
    if cmd in ("--version", "-V", "version"):
        from honey import __version__
        print(f"honey-stack {__version__}")
        return 0
    if cmd in ("status", "delusional"):
        from honey import status
        return status.main(cmd, rest)
    if cmd == "hook":
        agent = rest[rest.index("--agent") + 1] if "--agent" in rest else ("codex" if os.environ.get("PLUGIN_DATA") else "claude")
        from honey import dispatch
        return dispatch.run(agent)
    if cmd == "rsi":
        from honey.rsi import cli as rsi_cli
        return rsi_cli.main(rest)
    if cmd == "delta":
        from honey import retired
        return retired.delta(rest)
    if cmd == "experiment":
        from honey import experiment
        return experiment.main(rest)
    if cmd == "statusline":
        return statusline()
    if cmd == "autoupdate":
        import argparse
        from honey import autoupdate
        parser = argparse.ArgumentParser(prog="honey autoupdate")
        parser.add_argument("--now", action="store_true", help="check immediately instead of waiting for the hourly interval")
        args = parser.parse_args(rest)
        print(json.dumps(autoupdate.run(force=True) if args.now else autoupdate.run()))
        return 0
    if cmd in ("install", "uninstall", "sync", "update"):
        from honey import install
        return install.main(cmd, rest)
    if cmd == "doctor":
        from honey import doctor
        return doctor.main(rest)
    if cmd == "ship":
        from honey import ship
        return ship.main(rest)
    if cmd == "task":
        from honey import tasks
        return tasks.main(rest)
    if cmd == "run":
        from honey import run
        return run.main(rest)
    print(f"unknown command {cmd}", file=sys.stderr)
    return 2
