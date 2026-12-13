"""Public skill suggestions use only source-controlled examples, never queue prose."""
from __future__ import annotations

import re

LOCAL_REASON = "No matching safe reproduction with a current routing gap"

# Each example has a concrete action, acceptance check, nearest public skill
# and the missing behavior. Unknown topics stay in local review. An evidence
# match only selects a template, it cannot supply any public string.
EXAMPLES = (
    ("Validate CSV headers against a schema", "database", "schema",
     "Given required columns id and name and a CSV header id,flag, report missing name and unexpected flag.",
     "The schema trigger alone does not route a file-header validation request."),
    ("Compare API responses against a contract", "api-design", "api",
     "Given a required id field and an empty object response, report the missing field.",
     "The API trigger alone does not route a response contract comparison."),
)


def skill_issue(proposal, evidence, index):
    """Return a reproducible routing gap only while the current router still misses it."""
    from honey.rsi import coach

    if not re.fullmatch(r"p-\d{8}-[a-f0-9]{6}(?:-\d+)?", proposal.get("id", "")):
        return None
    for example, nearest, trigger, expected, reason in EXAMPLES:
        if trigger not in index.get(nearest, set()) or coach.route_skill(example, index):
            continue
        sessions = {ev["sid"] for ev in evidence
                    if ev.get("quarantined") is False and ev.get("origin") == "user"
                    and re.match(re.escape(example) + r"\b", coach._action(ev["q"]), re.I)}
        if len(sessions) < 2:
            continue
        title = "New skill suggestion: " + example
        body = ("## Synthetic reproduction\n\nFrom the checkout root run\n\n"
                "```sh\npython3 -c \"from honey.rsi.coach import route_skill; "
                f"print(route_skill('{example}'))\"\n```\n\n"
                "## Current behavior\n\nThe router returns `None`. No skill is selected.\n\n"
                f"## Expected behavior\n\nRoute this request to a workflow with this check. {expected}\n\n"
                f"## Nearest existing skill\n\n`{nearest}` matches `{trigger}`. {reason} "
                "Check whether extending its routing would suffice before adding a skill.\n")
        return title, body
    return None
