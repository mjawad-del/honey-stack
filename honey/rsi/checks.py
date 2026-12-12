"""Link a learning to a measured regression, correction and near miss.

Run only the argument vector explicitly supplied by the caller. No command text,
working directory or test output is replayed from a learning or stored on disk.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess

from honey import paths, tasks, verification
from honey.hashing import sha256
from honey.rsi import curate, store, text

PHASES = ("before", "after", "control")


def proven(b: dict, level: str) -> bool:
    rec = b.get("check")
    if (not isinstance(rec, dict) or rec.get("source") != "rsi-check-v1" or rec.get("level") != level
            or rec.get("version") != curate.evidence_version(b)):
        return False
    for phase in PHASES:
        row = rec.get(phase)
        if not isinstance(row, dict) or type(row.get("exit_code")) is not int or row["exit_code"] != int(phase == "before"):
            return False
        if any(not isinstance(row.get(k), str) or not re.fullmatch(r"[a-f0-9]{64}", row[k])
               for k in ("fingerprint", "snapshot")):
            return False
    before, after, control = (rec[p] for p in PHASES)
    return (before["fingerprint"] == after["fingerprint"] != control["fingerprint"]
            and before["snapshot"] != after["snapshot"] == control["snapshot"])


def run(bid: str, phase: str, level: str, argv: list) -> int:
    if not tasks.check_argv(argv):
        raise ValueError("supply an explicit test or lint command after --")
    cwd = os.path.realpath(os.getcwd())
    project = paths.project_slug(cwd)
    workspace = sha256(os.fsencode(os.path.normcase(cwd))).hexdigest()
    fingerprint = sha256(shlex.join(argv).encode()).hexdigest()
    # Serialize this rule's trials without blocking the ledger during a test.
    with store.session_lock(paths.path("state", "checks", sha256(bid.encode()).hexdigest())):
        first = verification.snapshot(cwd)
        with store.lock():
            rows = curate.load()
            b = next((r for r in rows if r.get("id") == bid), None)
            if not b or b["status"] not in ("active", "candidate", "proposed"):
                raise ValueError("select a current learning")
            if b["scope"].startswith("project:") and b["scope"] != "project:" + project:
                raise ValueError("learning belongs to a different project")
            current = dict(source="rsi-check-v1", workspace=workspace, version=curate.evidence_version(b), level=level)
            rec = b.get("check")
            if phase != "before":
                if not isinstance(rec, dict) or any(rec.get(k) != v for k, v in current.items()) or not rec.get("before"):
                    raise ValueError("run the failing before check for this rule in this workspace first")
                current["before"] = rec["before"]
                if phase == "after":
                    if fingerprint != rec["before"]["fingerprint"] or first == rec["before"]["snapshot"]:
                        raise ValueError("repeat the original command after changing the source")
                elif (not rec.get("after") or rec["after"]["snapshot"] != first
                      or fingerprint == rec["after"]["fingerprint"]):
                    raise ValueError("run a different control on the same corrected source")
                else:
                    current["after"] = rec["after"]
            # Even an interrupted rerun invalidates the old result.
            b["check"] = current
            b["enforcer"] = dict(curate.enforcer(b), level=level, applied="prose")
            curate.save(rows)
        code = subprocess.run(argv, cwd=cwd, timeout=900).returncode
        if code != int(phase == "before") or first != verification.snapshot(cwd):
            raise ValueError(f"{phase} exit {code}, expected {int(phase == 'before')} and unchanged source")
        with store.lock():
            rows = curate.load()
            b = next((r for r in rows if r.get("id") == bid), None)
            if (not b or b["status"] not in ("active", "candidate", "proposed") or b.get("check") != current
                    or curate.evidence_version(b) != current["version"] or b.get("enforcer", {}).get("level") != level):
                raise ValueError("learning changed during the check")
            b["check"][phase] = dict(exit_code=code, fingerprint=fingerprint, snapshot=first, ts=text.now())
            b["enforcer"] = curate.enforcer(b)
            curate.save(rows)
        print(f"{bid} {phase} measured exit {code} ({b['enforcer']['applied']})")
        return 0
