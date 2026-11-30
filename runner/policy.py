"""N4: what a run may do without the operator.

Three answers for a tool call: allow, deny (with a reason the run sees), or
ask (an approval waits on the web page). Pure functions, so the rules are
tested without a live session.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Decision:
    action: str          # allow | deny | ask
    reason: str = ""


ALLOW = Decision("allow")

# Never, on any path (rule-dev-branch.md rule 2, rule 5).
_PUSH = re.compile(r"\bgit\b(?:\s+-C\s+\S+)?(?:\s+-c\s+\S+)*\s+push\b")
_MAIN_REF = re.compile(r"(?:^|[\s:+])(?:refs/heads/)?main(?:$|\s)")
_FORCE = re.compile(r"(?:^|\s)(?:-f|--force|--force-with-lease(?:=\S+)?|--mirror|--delete|-d)(?:$|\s)|\s\+\S+")
_WF_BRANCH = re.compile(r"(?:^|\s)(?:-u\s+|--set-upstream\s+)?origin\s+(?:HEAD:)?(?:refs/heads/)?wf-[a-z0-9.-]+\s*$")

# Held for the operator: outward, destructive or privileged.
_ASK = [
    (re.compile(r"\bsudo\b|\bsu\s+-"), "privileged command"),
    (re.compile(r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r)\b[^|;&]*\s(/|~|\$HOME)"), "recursive delete of an absolute path"),
    (re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f|branch\s+-D|tag\b(?!\s+-l)|rebase\b)"), "history- or tree-destroying git command"),
    (re.compile(r"\bgh\s+(pr\s+merge|release|repo\s+(delete|create|edit))"), "GitHub write"),
    (re.compile(r"(curl|wget)[^|]*\|\s*(ba|z)?sh\b"), "pipe from the network into a shell"),
    (re.compile(r"\bsystemctl\b(?!\s+(--user\s+)?(status|is-active|show|cat|list))"), "service control"),
    (re.compile(r"\b(shutdown|reboot|mkfs|dd\s+if=)"), "host-level command"),
]


def bash_decision(command: str) -> Decision:
    cmd = " ".join(command.split())
    for part in re.split(r"\s*(?:&&|\|\||;|\n)\s*", cmd):
        if not _PUSH.search(part):
            continue
        tail = part[_PUSH.search(part).end():]
        if _MAIN_REF.search(" " + tail + " "):
            return Decision("deny", "a push to main is refused on every path (rule-dev-branch.md rule 2); "
                                    "merging dev into main is the operator's")
        if _FORCE.search(" " + tail):
            return Decision("deny", "force pushes, deletes and history rewrites on a remote are refused "
                                    "(rule-dev-branch.md rule 5)")
        if _WF_BRANCH.search(" " + tail.strip()):
            continue                       # the milestone's own work branch: a backup push
        return Decision("ask", "push to a branch other than the milestone's wf-* branch")
    for rx, why in _ASK:
        if rx.search(cmd):
            return Decision("ask", why)
    return ALLOW


def tool_decision(tool: str, inp: dict[str, Any]) -> Decision:
    if tool == "Bash":
        return bash_decision(str(inp.get("command", "")))
    if tool == "AskUserQuestion":
        return Decision("deny", "No interactive question UI here. Write the question as plain text in your "
                                "reply and end the turn; the operator answers through the runner's prompt box.")
    if tool in ("EnterWorktree", "ExitWorktree"):
        return Decision("deny", "This session already runs in the milestone's worktree; do not create or "
                                "leave a worktree.")
    return ALLOW


def describe(tool: str, inp: dict[str, Any]) -> str:
    if tool == "Bash":
        return str(inp.get("command", ""))
    for k in ("file_path", "path", "pattern", "url", "query"):
        if k in inp:
            return f"{k}={inp[k]}"
    try:
        return shlex.join(f"{k}={v}" for k, v in list(inp.items())[:4])
    except Exception:
        return str(inp)[:300]


_DEV_PUSH = re.compile(r"\bgit\b(?:\s+-C\s+\S+)?\s+push\s+(?:-u\s+|--set-upstream\s+)?origin\s+(?:HEAD:)?(?:refs/heads/)?dev\s*$")


def auto_gate_allows(tool: str, inp: dict[str, Any]) -> bool:
    """Under auto gate, the held calls that are the milestone's own landing
    (rule-dev-branch.md: merge the work branch into dev, push dev) go
    through. Everything else the policy holds still waits: host-level and
    destructive commands are not operator decisions in an order."""
    if tool != "Bash":
        return False
    cmd = " ".join(str(inp.get("command", "")).split())
    parts = [p for p in re.split(r"\s*(?:&&|;|\n)\s*", cmd) if p]
    held = [p for p in parts if bash_decision(p).action != "allow"]
    return bool(held) and all(_DEV_PUSH.search(p) and bash_decision(p).action == "ask" for p in held)
