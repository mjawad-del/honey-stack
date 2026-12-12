"""Recover Codex shell exit codes from the session transcript.

Codex's PostToolUse payload for a shell call carries only the output text. The rollout
transcript records the finished ``CommandExecution`` item, keyed by the same id as the
hook's ``tool_use_id``, with its ``exit_code``. Only the transcript tail is read.
"""
from __future__ import annotations

import json
import os

TAIL_BYTES = (256 << 10, 4 << 20)  # widen once if an id is older than the first window
PENDING_MAX = 24


def lookup(transcript_path, ids) -> dict:
    """{call_id: (exit_code or None, failed)} for finished commands found in the transcript."""
    wanted = {i for i in ids if isinstance(i, str) and i}
    if not wanted or not isinstance(transcript_path, str) or not transcript_path:
        return {}
    try:
        size = os.path.getsize(transcript_path)
    except OSError:
        return {}
    found = {}
    for window in TAIL_BYTES:
        try:
            with open(transcript_path, 'rb') as f:
                f.seek(max(0, size - window))
                chunk = f.read(window)
        except OSError:
            return found
        for line in chunk.split(b'\n'):
            if b'CommandExecution' not in line or not any(i.encode() in line for i in wanted - found.keys()):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            item = ((row.get('payload') or {}).get('item') or {}) if isinstance(row, dict) else {}
            if not isinstance(item, dict) or item.get('type') != 'CommandExecution' or item.get('id') not in wanted:
                continue
            code = item.get('exit_code')
            status = item.get('status')
            if type(code) is int:
                found[item['id']] = (code, code != 0)
            elif status in ('failed', 'declined', 'cancelled', 'canceled', 'timed_out'):
                found[item['id']] = (None, True)
        if wanted <= found.keys() or window >= size:
            break
    return found


def _unknown(event) -> bool:
    return (event.get('kind') == 'shell' and event.get('exit_code') is None and not event.get('error')
            and bool(event.get('call_id')))


def defer(ctx, event) -> bool:
    """Hold a Codex shell event without an exit code until the transcript shows how it ended."""
    if ctx.agent != 'codex' or not _unknown(event):
        return False
    # Attempt IDs carry the order. A delayed transcript must not hold back an edit or a known result.
    transcript = ctx.payload.get('transcript_path') or ctx.state.get('transcript_path')
    if not isinstance(transcript, str) or not transcript:
        return False
    ctx.state['transcript_path'] = transcript
    pending = ctx.state.setdefault('pending_exec', [])
    pending.append(event)
    ctx.dirty = True
    return True


def resolve(ctx, final=False):
    """Yield held events in arrival order with any recovered exit code.

    Stops at the first unresolved event unless ``final`` (end of turn), so evidence is
    never recorded out of order; a final flush releases the rest as unknown.
    """
    pending = ctx.state.get('pending_exec') or []
    if not pending:
        return []
    unknown = [e.get('call_id') for e in pending if _unknown(e)]
    transcript = ctx.payload.get('transcript_path') or ctx.state.get('transcript_path')
    found = lookup(transcript, unknown) if unknown else {}
    out = []
    while pending:
        event = pending[0]
        hit = found.get(event.get('call_id')) if _unknown(event) else None
        if hit is None and _unknown(event) and not final and len(pending) <= PENDING_MAX:
            break
        pending.pop(0)
        if hit is not None:
            code, failed = hit
            event = dict(event, exit_code=None if failed and code is None else code, completed=True,
                         failed=failed, error=bool(failed and code is None))
        out.append(event)
    if not pending:
        ctx.state.pop('pending_exec', None)
    ctx.dirty = True
    return out
