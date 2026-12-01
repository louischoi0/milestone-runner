"""N4: what a run may do without the operator.

Three answers for a tool call: allow, deny (with a reason the run sees), or
ask (an approval waits on the web page). Pure functions, so the rules are
tested without a live session.
"""

from __future__ import annotations

import re
from pathlib import Path
import shlex
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class Decision:
    action: str          # allow | deny | ask
    reason: str = ""


ALLOW = Decision("allow")

# Never, on any path (rule-dev-branch.md rule 2, rule 5).
# The four patterns below judge a push by its text. They are the fallback for
# a command the lexer cannot read (_legacy_push_decision); a command it can
# read is judged word by word (_judge_push).
_PUSH = re.compile(r"\bgit\b(?:\s+-C\s+\S+)?(?:\s+-c\s+\S+)*\s+push\b")
_MAIN_REF = re.compile(r"(?:^|[\s:+])(?:refs/heads/)?main(?:$|\s)")
_FORCE = re.compile(r"(?:^|\s)(?:-f|--force|--force-with-lease(?:=\S+)?|--mirror|--delete|-d)(?:$|\s)|\s\+\S+")
_WF_BRANCH = re.compile(r"(?:^|\s)(?:-u\s+|--set-upstream\s+)?origin\s+(?:HEAD:)?(?:refs/heads/)?wf-[a-z0-9.-]+\s*$")

_DEV_PUSH_TAIL = re.compile(r"^(?:-u\s+|--set-upstream\s+)?origin\s+(?:HEAD:)?(?:refs/heads/)?dev$")

PUSH_FALLBACK = ("Keep the work local instead: merge the work branch into the local `dev` (or leave the "
                 "worktree and its branch as they are), record it with `msync <id> note`, and continue.")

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


# Best-effort guard for the server-side API key: a session runs as the same OS
# user as the runner, so these refusals reduce, not remove, what an injected
# instruction could reach (the CLI child's environment, the key file).
_SECRET_READ = re.compile(
    r"ANTHROPIC_(API_KEY|AUTH_TOKEN)|anthropic\.key|milestone-runner|/proc/[^\s/]*/(environ|cmdline)|"
    r"(?:^|[;&|(]\s*)(?:env|printenv|export\s+-p|declare\s+-[a-z]*x|set)\s*(?:$|[|;&>)])")
_SECRET_PATH = re.compile(r"anthropic\.key|milestone-runner|/proc/[^/]+/environ|\.credentials\.json")
_SECRET_WHY = ("the runner's credentials and environment are not available to a session; "
               "work with what the order needs")


# A heredoc body is data written to a file or fed to a program, not a command:
# source text such as "a crash is not a shutdown" must not trip the _ASK words.
# A body fed to a shell or an interpreter is code and stays in the check.
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n.*?(?:\n[ \t]*\2[ \t]*(?=\n|$)|\Z)",
                      re.S)
_RUNS_BODY = re.compile(r"\b(?:ba|z|da|k|c)?sh\b|\bsudo\b|\beval\b|\bxargs\b|\bsource\b|"
                        r"\b(?:python[0-9.]*|perl|ruby|node|php|lua|awk|sqlite3|psql|sqlplus)\b")


def strip_heredoc_bodies(command: str) -> str:
    def cut(m: re.Match) -> str:
        head = command[:m.start()].rsplit("\n", 1)[-1] + command[m.start():m.start() + 40].split("\n", 1)[0]
        return m.group(0) if _RUNS_BODY.search(head) else "<<" + m.group(2) + " (body omitted)\n"
    return _HEREDOC.sub(cut, command)


_DENY_MAIN = Decision("deny", "a push to main is refused on every path (rule-dev-branch.md rule 2); "
                              "merging dev into main is the operator's")
_DENY_FORCE = Decision("deny", "force pushes, deletes and history rewrites on a remote are refused "
                               "(rule-dev-branch.md rule 5)")
# Never wait on an operator for a push: refuse with the local fallback so the run continues.
_DENY_PUSH = Decision("deny", "this push is not allowed; do not wait for approval. " + PUSH_FALLBACK)


def _legacy_push_decision(command: str) -> Optional[Decision]:
    """The push rules over the command's text, for a command the lexer could
    not read. It refuses more than it should (a flag, a redirection or a
    quoted mention of a push), never less."""
    cmd = " ".join(command.split())
    for part in re.split(r"\s*(?:&&|\|\||;|\n)\s*", cmd):
        if not _PUSH.search(part):
            continue
        tail = part[_PUSH.search(part).end():]
        if _MAIN_REF.search(" " + tail + " "):
            return _DENY_MAIN
        if _FORCE.search(" " + tail):
            return _DENY_FORCE
        if _WF_BRANCH.search(" " + tail.strip()) or _DEV_PUSH_TAIL.search(tail.strip()):
            continue
        return _DENY_PUSH
    return None


@dataclass(frozen=True)
class Word:
    text: str            # the word with its quotes removed
    quoted: bool         # any part of it was inside quotes
    live: str = ""       # its double-quoted parts, where `$(...)` and backticks still run


_SEPARATORS = "\n;&|()`"


def lex(command: str) -> list[list[Word]]:
    """Splits a shell command into simple commands, each a list of words.
    Quotes group and are removed; `&&`, `||`, `;`, `|`, `&`, a newline, a
    parenthesis and a backtick end a command; a redirection and its target
    are dropped, as is a comment. Raises ValueError on an unclosed quote.
    It expands nothing: `$x` stays `$x`."""
    segments: list[list[Word]] = []
    words: list[Word] = []
    buf: list[str] = []
    live: list[str] = []
    started = quoted = skip_next = False
    i, n = 0, len(command)

    def end_word() -> None:
        nonlocal started, quoted, skip_next
        if started:
            if skip_next:
                skip_next = False
            else:
                words.append(Word("".join(buf), quoted, "".join(live)))
        buf.clear()
        live.clear()
        started = quoted = False

    def end_segment() -> None:
        nonlocal words, skip_next
        end_word()
        skip_next = False
        if words:
            segments.append(words)
        words = []

    while i < n:
        c = command[i]
        if c == "\\":
            if i + 1 < n and command[i + 1] == "\n":
                i += 2
                continue
            if i + 1 < n:
                buf.append(command[i + 1])
                started = True
            i += 2
        elif c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                raise ValueError("unclosed single quote")
            buf.append(command[i + 1:j])
            started = quoted = True
            i = j + 1
        elif c == '"':
            j = i + 1
            while j < n and command[j] != '"':
                if command[j] == "\\" and j + 1 < n and command[j + 1] in '"\\$`\n':
                    if command[j + 1] != "\n":
                        buf.append(command[j + 1])
                    j += 2
                else:
                    buf.append(command[j])
                    live.append(command[j])
                    j += 1
            if j >= n:
                raise ValueError("unclosed double quote")
            live.append(" ")
            started = quoted = True
            i = j + 1
        elif c == "#" and not started:
            j = command.find("\n", i)
            i = n if j < 0 else j
        elif c in "<>" or (c == "&" and i + 1 < n and command[i + 1] == ">"):
            if started and not quoted and "".join(buf).isdigit():      # the descriptor of `2>`
                buf.clear()
                started = False
            end_word()
            while i < n and command[i] in "<>&":
                i += 1
            skip_next = True                                           # the redirection's target
        elif c in _SEPARATORS:
            end_segment()
            i += 1
        elif c.isspace():
            end_word()
            i += 1
        else:
            buf.append(c)
            started = True
            i += 1
    end_segment()
    return segments


# Flags that change nothing about where a push goes or what it replaces.
_PUSH_FLAGS_OK = frozenset({"--no-verify", "-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose",
                            "--progress", "--no-progress", "--porcelain"})
_PUSH_FLAG_FORCE = re.compile(r"^(?:--force(?:-with-lease(?:=.*)?|-if-includes)?|--mirror|--delete|--prune|"
                              r"-[a-zA-Z]*[fd][a-zA-Z]*)$")
_PUSH_DST_OK = re.compile(r"^(?:dev|wf-[a-z0-9.-]+)$")
# A word of these names runs a string it is given, so quoted text beside it is code.
_RUNS_STRING = re.compile(r"^(?:(?:ba|z|da|k|c)?sh|eval|xargs|source|\.|ssh|su|sudo|env|watch|parallel|script|"
                          r"python[0-9.]*|perl|ruby|node|php|lua|awk)$")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _branch(ref: str) -> str:
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def _push_args(words: list[Word]) -> Optional[list[str]]:
    """The words after `git [-C dir] [-c k=v]... push`, or None."""
    texts = [w.text for w in words]
    for i, t in enumerate(texts):
        if t != "git":
            continue
        j = i + 1
        while j + 1 < len(texts) and texts[j] in ("-C", "-c"):
            j += 2
        if j < len(texts) and texts[j] == "push":
            return texts[j + 1:]
    return None


def _judge_push(args: list[str]) -> Optional[Decision]:
    """One push, by its words. Allowed with no approval: refspecs to `origin`
    whose every destination is `dev` (a milestone's landing, or a stage's
    merge commit pushed as `<commit>:refs/heads/dev`) or a `wf-*` work branch
    (backup), with flags that change neither. Everything else is refused."""
    flags = [a for a in args if a.startswith("-")]
    pos = [a for a in args if not a.startswith("-")]
    specs = []
    for p in pos:
        src, sep, dst = p.lstrip("+").rpartition(":")
        specs.append((src if sep else dst, bool(sep), _branch(dst)))
    if any(dst == "main" for _, _, dst in specs):
        return _DENY_MAIN
    if any(_PUSH_FLAG_FORCE.match(f) for f in flags) or any(p.startswith("+") for p in pos) \
            or any(sep and not src for src, sep, _ in specs):
        return _DENY_FORCE
    if any(f not in _PUSH_FLAGS_OK for f in flags) or len(pos) < 2 or pos[0] != "origin":
        return _DENY_PUSH
    for src, sep, dst in specs[1:]:
        if not _PUSH_DST_OK.match(dst):
            return _DENY_PUSH
        if sep and _branch(src) in ("main", "origin/main", "remotes/origin/main"):
            return _DENY_PUSH              # main into dev is the operator's (rule-dev-branch.md rule 8)
    return None


def _substitutions(live: str) -> Optional[list[str]]:
    """The commands a double-quoted text still runs: the inside of each
    `$(...)` and of each backtick pair. None when one does not close, which
    is how a quote nested inside a substitution reads to `lex`."""
    out: list[str] = []
    i, n = 0, len(live)
    while i < n:
        if live.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                depth += (live[j] == "(") - (live[j] == ")")
                j += 1
            if depth:
                return None
            out.append(live[i + 2:j - 1])
            i = j
        elif live[i] == "`":
            j = live.find("`", i + 1)
            if j < 0:
                return None
            out.append(live[i + 1:j])
            i = j + 1
        else:
            i += 1
    return out


def push_decision(command: str, _depth: int = 0) -> Optional[Decision]:
    """The refusal for the first push in `command` that is not allowed, or
    None. A push named inside a quoted argument (a commit message, a note)
    is text and is not judged, except where it can run: inside `$(...)` or
    backticks in double quotes (that part is judged); assigned to a variable;
    or anywhere in a command that names a shell or an interpreter, or whose
    quoted substitution does not close (the whole text is judged)."""
    if not _PUSH.search(" ".join(command.split())):
        return None
    try:
        segments = lex(command)
    except ValueError:
        return _legacy_push_decision(command)
    if _depth > 4:
        return _legacy_push_decision(command)
    runs_strings = any(
        (not w.quoted and _RUNS_STRING.match(w.text.rsplit("/", 1)[-1])) or _substitutions(w.live) is None
        for seg in segments for w in seg)
    for seg in segments:
        args = _push_args(seg)
        if args is not None:
            refused = _judge_push(args)
            if refused is not None:
                return refused
        for w in seg:
            if not (w.quoted and _PUSH.search(w.text)):
                continue
            code = [_ASSIGNMENT.sub("", w.text)] if runs_strings or _ASSIGNMENT.match(w.text) \
                else (_substitutions(w.live) or [])
            for text in code:
                refused = push_decision(text, _depth + 1)
                if refused is not None:
                    return refused
    return None


# The runner's own store is a `kds_server` process of this host, started by
# the store's unit. A session that cleans up its test servers by name takes it
# down with them (2026-12-01: `pkill -x kds_server` in a milestone's session
# stopped the live store for 2 min 19 s).
_STORE_NAME = "kds_server"
_HOME = str(Path.home())
# What `pkill -f` sees of it (deploy/systemd/milestone-runner-store.service).
_STORE_CMDLINE = (f"{_HOME}/bench-runs/orchestration/kdbs-v3.5.2/build/kds_server "
                  f"{_HOME}/bench-runs/orchestration/runtime/store/runner.db "
                  f"--config {_HOME}/workspaces/orchestration/deploy/kds-store.conf "
                  f"--log-dir {_HOME}/bench-runs/orchestration/runtime/store --log-file kds.log")
_DENY_STORE_KILL = Decision(
    "deny", "this selects processes by a name or pattern that the milestone runner's own store matches too - "
            "it is a kds_server process of this host, and killing it stops the runner (2026-12-01). Kill your "
            "own servers by pid or process group (`kill <pid>`, `kill -- -<pgid>`, a pid file), or with "
            "`pkill -f` and a pattern that holds your binary's or data directory's own path. Do not wait for "
            "approval: do it that way and continue.")
_KILLERS = re.compile(r"\b(pkill|killall|pgrep|pidof)\b")
_PKILL_ARG_OPTS = {"-g", "-G", "-P", "-s", "-t", "-u", "-U", "-F", "-c", "--pgroup", "--group", "--parent",
                   "--session", "--terminal", "--euid", "--uid", "--pidfile", "--signal", "--ns", "--nslist",
                   "--cgroup", "-r", "--runstates", "-O", "--older"}


def _matches_store(pattern: str, full: bool, exact: bool) -> bool:
    """Would `pkill`/`pgrep` with this pattern select the runner's store?"""
    target = _STORE_CMDLINE if full else _STORE_NAME
    pattern = re.sub(r"\$\{?HOME\}?|^~(?=/)", _HOME, pattern)     # as the shell would have expanded it
    try:
        rx = re.compile(pattern)
    except re.error:
        return _STORE_NAME in pattern or pattern in target
    return bool(rx.fullmatch(target) if exact else rx.search(target))


def _selects_store(words: list["Word"]) -> Optional[bool]:
    """None: not a process selection by name. Otherwise whether `pkill`,
    `killall`, `pgrep` or `pidof` in these words selects the runner's store."""
    if not words:
        return None
    tool = words[0].text.rsplit("/", 1)[-1]
    if tool not in ("pkill", "killall", "pgrep", "pidof"):
        return None
    full = exact = skip = False
    names: list[str] = []
    for w in words[1:]:
        t = w.text
        if skip:
            skip = False
        elif t.startswith("-") and not w.quoted and len(t) > 1:
            if t in _PKILL_ARG_OPTS or (tool == "killall" and t in ("-s", "-u", "-o", "-y", "-Z")):
                skip = True
            if not t.startswith("--"):
                full, exact = full or "f" in t[1:], exact or "x" in t[1:]
            full, exact = full or t == "--full", exact or t == "--exact"
        else:
            names.append(t)
    if tool in ("killall", "pidof"):
        return any(n.rsplit("/", 1)[-1] == _STORE_NAME for n in names)
    return any(_matches_store(n, full, exact) for n in names)


def store_kill_decision(command: str) -> Optional[Decision]:
    """The refusal for a command that would kill the runner's store by its
    process name: `pkill`/`killall` that select it, or `pgrep`/`pidof` that
    select it in a command that also kills."""
    if not _KILLERS.search(command):
        return None
    try:
        segments = lex(command)
    except ValueError:
        return _DENY_STORE_KILL if re.search(r"\b(pkill|killall)\b[^\n;|&]*\bkds_server\b(?![\w/.-])", command) \
            else None
    kills = any(w.text.rsplit("/", 1)[-1] in ("kill", "xargs") for seg in segments for w in seg[:3])
    for seg in segments:
        sel = _selects_store(seg)
        if sel and (seg[0].text.rsplit("/", 1)[-1] in ("pkill", "killall") or kills):
            return _DENY_STORE_KILL
        for w in seg:                       # kill $(pgrep kds_server), kill "$(pidof kds_server)"
            for text in (_substitutions(w.live) or []):
                inner = store_kill_decision_inner(text)
                if inner:
                    return _DENY_STORE_KILL
    return None


def store_kill_decision_inner(text: str) -> bool:
    try:
        return any(_selects_store(seg) for seg in lex(text))
    except ValueError:
        return _STORE_NAME in text


def bash_decision(command: str) -> Decision:
    cmd = " ".join(command.split())
    if _SECRET_READ.search(cmd):
        return Decision("deny", _SECRET_WHY)
    stripped = strip_heredoc_bodies(command)
    cmd = " ".join(stripped.split())
    refused = push_decision(stripped) or store_kill_decision(stripped)
    if refused is not None:
        return refused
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
    if tool in ("Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit") and \
            _SECRET_PATH.search(" ".join(str(v) for v in inp.values())):
        return Decision("deny", _SECRET_WHY)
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
