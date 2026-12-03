"""PUBLISH: the header icon that merges what the operator ticks into `main` and pushes it.

The dialog lists what origin holds that `main` lacks (candidates): `dev`
itself, each branch merged into `dev` since `main` (a milestone landed on
dev only), and each branch pushed but not on `dev` (a work branch only).
The operator ticks some, may name a tag (the hook below the list), and
presses Confirm: that is the operator's word for this one merge (ckdbs
docs/rules/rule-dev-branch.md rule 8: main <-> dev is the operator's).

A branch merges whole: ticking one brings every commit it holds that main
lacks, so what else a candidate contains is listed with it (`implies`).

A Claude session does the git work in its own clone, by the commit ids the
dialog showed, and may push only `main` and `dev` of origin, never forced;
with a tag, `main` goes only together with it (`git push --atomic`). The
result is not taken from the session's text: afterwards origin's refs are
read and checked. A failure keeps the whole log for the page.

A run's own sessions stay refused a push to main (policy.py); this session
has its own permission callback (publish_decision) and nothing else shares it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

MAX_LINES = 600
MAX_LINE = 600
MAX_TURNS = 40
TOOLS = ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]
READ_GIT = {"status", "log", "diff", "show", "fetch", "rev-parse", "rev-list", "merge-base", "ls-remote", "branch",
            "remote", "diff-tree", "ls-files", "shortlog", "cat-file", "config", "stash"}
WRITE_GIT = {"switch", "checkout", "merge", "add", "commit", "restore", "reset", "push"}
BAD_FLAGS = ("--force", "-f", "--force-with-lease", "--mirror", "--delete", "-d", "--no-verify", "--tags", "--hard")
_OPS = set("();<>|&")


_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_WF_BRANCH = re.compile(r"wf-([a-z]{2,5}-[a-z]{2}-\d{3}|[a-z]{2})(?:-|$)", re.IGNORECASE)
MERGE_INTO_DEV = re.compile(r"Merge (?:remote-tracking )?(?:branch )?'?([A-Za-z0-9._/-]+?)'?(?: at ([A-Za-z0-9._-]+))? into dev\b:?\s*(.*)")
MAX_LANDED = 300


def tag_problem(tag: str) -> Optional[str]:
    """Why this is not a tag name the hook takes; None when it is."""
    if not _TAG_RE.fullmatch(tag) or ".." in tag or tag.endswith((".", ".lock")):
        return "태그 이름은 영문자·숫자로 시작하고 영문자, 숫자, '.', '_', '-'만 쓸 수 있습니다 (64자 이내)."
    return None


def publish_decision(tool: str, inp: dict, root: Path, tag: Optional[str] = None,
                     tag_file: Optional[str] = None) -> tuple[bool, str]:
    """(allowed, reason). Files only inside the clone; Bash only plain git (and scripts/test.sh), no shell operators.
    `tag` is the one tag this publish was asked to make: with it, main is pushed only together with that tag."""
    if tool in ("Read", "Glob", "Grep"):
        return True, ""
    if tool in ("Edit", "Write"):
        p = Path(str(inp.get("file_path") or "")).resolve()
        if root.resolve() in p.parents and ".git" not in p.relative_to(root.resolve()).parts:
            return True, ""
        return False, "files may be written inside the publish clone only"
    if tool != "Bash":
        return False, f"{tool} is not available to the publish session"
    cmd = str(inp.get("command") or "")
    if "$(" in cmd or "`" in cmd or "\n" in cmd.strip():
        return False, "no command substitution or several lines"
    try:
        lx = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        toks = list(lx)
    except ValueError as e:
        return False, f"cannot read the command: {e}"
    if not toks or any(t and set(t) <= _OPS for t in toks):
        return False, "one plain command only: no pipes, ;, &&, redirects"
    if toks[0] == "scripts/test.sh":
        return True, ""
    if toks[0] != "git":
        return False, "only git (and scripts/test.sh) may be run"
    rest = toks[1:]
    if rest[:1] in (["-C"], ["-c"]):         # a path or a config switch changes what git reads or runs
        return False, "git -C / -c is not allowed"
    sub = rest[0] if rest else ""
    args = rest[1:]
    if any(a.startswith(("--output", "--exec", "--upload-pack", "--receive-pack", "--ext-diff", "--textconv")) or a in
           ("--set-upstream-to", "--unset-upstream", "--edit-description") for a in args) or \
            (sub == "branch" and any(a in ("-D", "-d", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy") for a in args)):
        return False, "that git option is not allowed"
    if sub == "tag":
        made = ["-a", tag, "-F", tag_file]
        if tag and tag_file and args in (made, made + ["main"], ["-d", tag]):
            return True, ""
        return False, ("the only tag commands allowed are the one that makes this publish's tag and its local delete"
                       if tag else "this publish has no tag: git tag is not allowed")
    if sub in READ_GIT:
        if sub in ("config", "stash", "remote") and (not args or args[0] not in ("--get", "-l", "--list", "show", "list",
                                                                            "get-url", "-v")):
            return False, f"git {sub} {args[0] if args else ''} is not allowed".replace("  ", " ")
        return True, ""
    if sub not in WRITE_GIT:
        return False, f"git {sub} is not allowed"
    if any(a in BAD_FLAGS or a.startswith("+") or a.startswith("--force") for a in args):
        return False, "forced, destructive or hook-skipping flags are refused"
    if sub == "push":
        if tag:
            together = ["--atomic", "origin", "main", f"refs/tags/{tag}"]
            if args in (together, ["origin", "dev"]):
                return True, ""
            return False, f"main is pushed only together with its tag: `git push {' '.join(together)}`"
        if args in (["origin", "main"], ["origin", "dev"]):
            return True, ""
        return False, "the only pushes allowed are `git push origin main` and `git push origin dev`"
    if sub == "reset":
        return False, "git reset is not allowed"
    return True, ""


SYSTEM = """You merge what the operator ticked into `main` of this repository and push it to origin, for the operator
who pressed Confirm (ckdbs docs/rules/rule-dev-branch.md, rule 8). You work in the clone you are in; it is already on
`main` at origin/main. Run exactly these commands, one command per call, in this order:

{steps}

Rules: never force, never skip hooks, never rewrite history, never push anything but what is listed above.
The merges are given by commit id: merge those ids and nothing else. A merge that says "Already up to date" is fine.
A conflict you can resolve with certainty (generated registers, a line both sides touched the same way, a file one side
moved and the other edited) you resolve and commit; a conflict that needs a judgment about what the code should do, you
abort (`git merge --abort`), push nothing, and say so. If any step fails, stop, push nothing further, and say what failed
with the exact error text.
If a push is rejected, run `git fetch origin`, then `git merge origin/main`, and push once more{retag}; if it is rejected
again, stop.
Say in one line before each step what you are doing. Your last line must be exactly one of
`PUBLISH-RESULT: ok <sha of main>` or `PUBLISH-RESULT: failed <one-line reason>`. The page checks origin itself."""


def merge_message(c: dict) -> str:
    if c["kind"] == "dev":
        return "Merge dev into main"
    return f"Merge {c['branch']}{' at ' + c['stage'] if c.get('stage') else ''} into main"


def instructions(plan: dict, tag_file: Optional[Path] = None) -> str:
    """The session's system prompt for one publish: the plan as commands."""
    steps = [f'git merge --no-ff {c["sha"]} -m "{merge_message(c)}"' for c in plan["merges"]]
    tag = plan.get("tag")
    if tag:
        steps += [f"git tag -a {tag} -F {shlex.quote(str(tag_file))}", f"git push --atomic origin main refs/tags/{tag}"]
    else:
        steps.append("git push origin main")
    if plan.get("backmerge"):
        steps += ["git switch dev", "git merge main", "git push origin dev"]
    retag = f" (first `git tag -d {tag}` and make the tag again, so that it is on the new main)" if tag else ""
    return SYSTEM.format(steps="\n".join("  " + x for x in steps), retag=retag)


def _git(root: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=timeout, env=env)


class Publisher:
    def __init__(self, repo_url: str, data_dir: Path, cli_path: Optional[str] = None, model: str = "sonnet",
                 busy_runs=lambda: 0):
        self.repo_url, self.cli_path, self.model = repo_url, cli_path, model
        self.root = Path(data_dir) / "publish" / "ckdbs"
        self.logfile = Path(data_dir) / "publish" / "last.log"
        self.busy_runs = busy_runs
        self.state = "idle"                   # idle | running | ok | failed
        self.started_at: Optional[float] = None
        self.ended_at: Optional[float] = None
        self.lines: list[str] = []
        self.error: Optional[str] = None
        self.result: Optional[dict] = None
        self.job: Optional[dict] = None       # the plan of the publish that runs, or ran last
        self.tag_file = Path(data_dir) / "publish" / "tag-message.txt"
        self._task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    # -- reading origin ---------------------------------------------------------

    def _ensure_clone(self) -> None:
        if not (self.root / ".git").exists():
            self.root.parent.mkdir(parents=True, exist_ok=True)
            p = subprocess.run(["git", "clone", "--quiet", self.repo_url, str(self.root)], capture_output=True, text=True,
                               timeout=600, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
            if p.returncode:
                raise RuntimeError(f"clone failed: {p.stderr.strip()[:400]}")

    def refs(self) -> dict:
        """Fetch origin (every head: the candidates are branches) and read origin/main and origin/dev."""
        self._ensure_clone()
        f = _git(self.root, "fetch", "--quiet", "--prune", "origin", timeout=300)
        if f.returncode:
            raise RuntimeError(f"fetch failed: {f.stderr.strip()[:400]}")
        rev = lambda r: _git(self.root, "rev-parse", r).stdout.strip()
        main, dev = rev("origin/main"), rev("origin/dev")
        ahead = int(_git(self.root, "rev-list", "--count", "origin/main..origin/dev").stdout.strip() or 0)
        behind = int(_git(self.root, "rev-list", "--count", "origin/dev..origin/main").stdout.strip() or 0)
        subj = _git(self.root, "log", "--format=%h %s", "-8", "origin/main..origin/dev").stdout.strip().splitlines()
        return {"main": main, "dev": dev, "ahead": ahead, "behind": behind, "subjects": subj}

    def candidates(self) -> list[dict]:
        """What origin holds that origin/main lacks, as the dialog's rows. Call after refs() (it fetches).

        kind  dev     origin/dev itself
              landed  a branch merged into dev since main: the commit that was merged (the merge's second parent),
                      the latest merge of each branch; a milestone on dev only, or its stages so far
              work    a `wf-*` head that is not on dev: pushed as a work branch only
              other   any other head that is not on dev
        ahead: commits main lacks; not_in_dev: of those, the ones dev lacks too; conflict: a merge into main as it
        is now would conflict; implies: the other rows whose commit this one contains."""
        g = lambda *a: _git(self.root, *a).stdout
        rows: list[dict] = []

        def add(cid, kind, branch, sha, date, subject, stage=None):
            # wf-<id>[-...]: the id is two letters or <category>-<ll>-<nnn> (runner/parser.py MID), lower case.
            m = _WF_BRANCH.match(branch)
            mkey = m.group(1).upper() if m else None
            rows.append({"id": cid, "kind": kind, "branch": branch, "mkey": mkey, "stage": stage, "sha": sha,
                         "date": date, "subject": subject[:200]})

        dev = g("rev-parse", "origin/dev").strip()
        add("dev", "dev", "dev", dev, g("log", "-1", "--format=%cI", dev).strip(), g("log", "-1", "--format=%s", dev).strip())
        seen = set()
        for line in g("log", "--first-parent", "--merges", f"-n{MAX_LANDED}", "--format=%P%x00%cI%x00%s",
                      "origin/main..origin/dev").splitlines():
            parents, date, subject = (line.split("\0") + ["", ""])[:3]
            m = MERGE_INTO_DEV.match(subject)
            if not m or len(parents.split()) != 2 or m.group(1) in seen or m.group(1) in ("main", "origin/main"):
                continue
            seen.add(m.group(1))
            add(f"landed:{m.group(1)}", "landed", m.group(1), parents.split()[1], date, m.group(3) or subject, m.group(2))
        for line in g("for-each-ref", "--no-merged", "origin/dev", "--sort=-committerdate",
                      "--format=%(refname)%00%(objectname)%00%(committerdate:iso-strict)%00%(contents:subject)",
                      "refs/remotes/origin").splitlines():
            ref, sha, date, subject = (line.split("\0") + ["", "", ""])[:4]
            name = ref[len("refs/remotes/origin/"):]
            if name in ("HEAD", "main", "dev") or not sha:
                continue
            add(f"branch:{name}", "work" if name.startswith("wf-") else "other", name, sha, date, subject)
        out = []
        for c in rows:
            lacks = set(g("rev-list", c["sha"], "^origin/main").split())
            if not lacks:
                continue                        # main already holds it
            c["ahead"] = len(lacks)
            c["not_in_dev"] = int(g("rev-list", "--count", c["sha"], "^origin/dev", "^origin/main").strip() or 0)
            rc = _git(self.root, "merge-tree", "--write-tree", "origin/main", c["sha"]).returncode
            c["conflict"] = True if rc == 1 else False if rc == 0 else None
            c["_lacks"] = lacks
            out.append(c)
        for c in out:
            c["implies"] = [o["id"] for o in out if o is not c and o["sha"] != c["sha"] and o["sha"] in c["_lacks"]]
        for c in out:
            del c["_lacks"]
        order = {"dev": 0, "landed": 1, "work": 2, "other": 3}
        out.sort(key=lambda c: c["date"], reverse=True)
        out.sort(key=lambda c: order[c["kind"]])
        return out

    def latest_tag(self) -> Optional[str]:
        return (_git(self.root, "tag", "--list", "v*", "--sort=-v:refname").stdout.split() or [None])[0]

    def tag_on_origin(self, tag: str) -> dict:
        """{'sha': the tag's object, 'commit': what it points at (annotated tags only)} as origin has it; {} when absent."""
        p = _git(self.root, "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
        if p.returncode:
            raise RuntimeError(f"ls-remote failed: {p.stderr.strip()[:300]}")
        out = {}
        for line in p.stdout.splitlines():
            sha, _, ref = line.partition("\t")
            out["commit" if ref.endswith("^{}") else "sha"] = sha
        return out

    def preview(self) -> dict:
        try:
            r = self.refs()
            cands = self.candidates()
            latest = self.latest_tag()
        except Exception as e:
            return {"can_publish": False, "lines": [f"origin을 확인하지 못했습니다: {e}"], "state": self.state,
                    "candidates": []}
        lines = [f"origin/main {r['main'][:9]} · origin/dev {r['dev'][:9]}: main에 없는 dev 커밋 {r['ahead']}개."]
        if r["behind"]:
            lines.append(f"main에만 있는 커밋이 {r['behind']}개 있습니다. 고른 것이 모두 dev에 있는 것이면 병합 뒤 dev에도 "
                         "main을 되병합해 푸시합니다. dev에 없는 브랜치를 고르면 되병합은 하지 않습니다.")
        n = self.busy_runs()
        if n:
            lines.append(f"실행 중인 세션이 {n}개 있습니다. 브랜치에 새 커밋이 올라오는 중일 수 있으며, 병합은 지금 보이는 커밋 기준입니다.")
        if self.state == "running":
            lines.append("이미 게시가 진행 중입니다.")
        if not cands:
            lines.append("main이 origin의 모든 브랜치를 이미 포함합니다. 할 일이 없습니다.")
        return {"can_publish": bool(cands) and self.state != "running", "lines": lines, "state": self.state,
                "refs": {"main": r["main"], "dev": r["dev"]}, "candidates": cands, "latest_tag": latest}

    def plan(self, picks: Optional[list] = None, tag: str = "", message: str = "") -> dict:
        """What one publish does, from what the operator ticked: `picks` are {'id', 'sha'} of the dialog's rows
        (none: dev, as the icon did before the list). ValueError, in words for the dialog, when it cannot be done
        as shown: a row gone or moved on origin, a bad or taken tag."""
        r = self.refs()
        cands = {c["id"]: c for c in self.candidates()}
        chosen = []
        for p in picks if picks else [{"id": "dev"}]:
            cid = str((p or {}).get("id") or "")
            c = cands.get(cid)
            if c is None:
                raise ValueError(f"{cid or '(빈 항목)'}: origin에 더 이상 없거나 main이 이미 포함합니다. 창을 다시 여십시오.")
            if p.get("sha") and p["sha"] != c["sha"]:
                raise ValueError(f"{c['branch']}: 창에 보인 뒤 origin에서 바뀌었습니다 ({str(p['sha'])[:9]} → "
                                 f"{c['sha'][:9]}). 창을 다시 여십시오.")
            chosen.append(c)
        inside = {i for c in chosen for i in c["implies"]}
        merges, shas = [], set()
        for c in sorted(chosen, key=lambda c: c["date"]):
            if c["id"] not in inside and c["sha"] not in shas:       # what another ticked row contains comes with it
                merges.append(c)
                shas.add(c["sha"])
        tag = (tag or "").strip()
        message = " ".join((message or "").split())[:400]
        if tag:
            why = tag_problem(tag)
            if why:
                raise ValueError(why)
            if self.tag_on_origin(tag):
                raise ValueError(f"태그 {tag}는 origin에 이미 있습니다. 태그는 옮기지 않습니다.")
            what = ", ".join(c["branch"] + (f" ({c['stage']})" if c.get("stage") else "") for c in merges)
            message = message or f"{tag} - main with {what}"
        elif message:
            raise ValueError("태그 이름 없이 태그 메시지만 있습니다.")
        return {"before": r, "merges": merges, "tag": tag or None, "message": message,
                "backmerge": r["behind"] > 0 and all(c["not_in_dev"] == 0 for c in merges)}

    # -- the session -------------------------------------------------------------

    def status(self, since: int = 0) -> dict:
        return {"state": self.state, "started_at": self.started_at, "ended_at": self.ended_at, "error": self.error,
                "result": self.result, "total": len(self.lines), "lines": self.lines[since:]}

    def _add(self, text: str) -> None:
        for l in str(text).splitlines() or [""]:
            self.lines.append(l[:MAX_LINE])
        del self.lines[:-MAX_LINES]
        try:
            self.logfile.parent.mkdir(parents=True, exist_ok=True)
            with self.logfile.open("a") as f:
                f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {text}\n")
        except OSError:
            pass

    async def start(self, picks: Optional[list] = None, tag: str = "", message: str = "") -> bool:
        """False when a publish is running. ValueError when the request cannot be done as shown (plan)."""
        async with self._lock:
            if self.state == "running":
                return False
            job = await asyncio.to_thread(self.plan, picks, tag, message)
            self.job = job
            self.state, self.error, self.result, self.lines = "running", None, None, []
            self.started_at, self.ended_at = time.time(), None
            try:
                self.logfile.parent.mkdir(parents=True, exist_ok=True)
                self.logfile.write_text("")
            except OSError:
                pass
            self._task = asyncio.create_task(self._run())
            return True

    def _prepare(self, job: dict) -> None:
        """The clone as the session expects it: on `main` at origin/main and `dev` at origin/dev, clean. What an
        earlier publish that failed left behind (a merge made and not pushed, a tag made and not pushed) must not
        ride along with this one."""
        _git(self.root, "merge", "--abort")
        for a in (("reset", "--quiet", "--hard"), ("clean", "-fdq"), ("switch", "--quiet", "-C", "main", "origin/main"),
                  ("branch", "--force", "dev", "origin/dev")):
            p = _git(self.root, *a)
            if p.returncode:
                raise RuntimeError(f"git {' '.join(a)}: {p.stderr.strip()[:300]}")
        if job.get("tag"):
            _git(self.root, "tag", "-d", job["tag"])        # a leftover; origin has none (plan)
            self.tag_file.parent.mkdir(parents=True, exist_ok=True)
            self.tag_file.write_text(job["message"] + "\n")

    def _check(self, job: dict) -> None:
        """Reads origin after the session and sets the result; raises when origin is not what was asked for."""
        before, after = job["before"], self.refs()
        inside = lambda sha: _git(self.root, "merge-base", "--is-ancestor", sha, "origin/main").returncode == 0
        merged = [{"id": c["id"], "branch": c["branch"], "sha": c["sha"], "in_main": inside(c["sha"])}
                  for c in job["merges"]]
        self.result = {"main": after["main"], "dev": after["dev"], "merged": merged, "tag": None,
                       "dev_in_main": inside(before["dev"])}
        missing = [m["branch"] for m in merged if not m["in_main"]]
        if missing or after["main"] == before["main"]:
            raise RuntimeError(f"origin/main ({after['main'][:9]}) does not contain what was to be published: "
                               f"{', '.join(missing) or 'main did not move'}; see the log above")
        self._add(f"verified on origin: main {after['main'][:9]} contains " +
                  ", ".join(f"{m['branch']} {m['sha'][:9]}" for m in merged))
        extra = int(_git(self.root, "rev-list", "--count", "--no-merges", "origin/main", f"^{before['main']}",
                         *[f"^{c['sha']}" for c in job["merges"]]).stdout.strip() or 0)
        if extra:
            self._add(f"WARNING: main gained {extra} commit(s) that are neither merges nor part of what was ticked "
                      "(someone else's push to main, or a conflict resolved by a commit): look at origin/main")
        if job.get("tag"):
            t = self.tag_on_origin(job["tag"])
            self.result["tag"] = {"name": job["tag"], "commit": t.get("commit"), "on_main": t.get("commit") == after["main"]}
            if t.get("commit") != after["main"]:
                raise RuntimeError(f"main was pushed, but tag {job['tag']} is not an annotated tag on origin/main "
                                   f"{after['main'][:9]} (origin has: {t or 'no such tag'})")
            self._add(f"verified on origin: tag {job['tag']} is on main {after['main'][:9]}")
        if job.get("backmerge") and _git(self.root, "merge-base", "--is-ancestor", after["main"], "origin/dev").returncode:
            self._add("WARNING: main is published, but origin/dev does not contain it: the merge back into dev did not "
                      "happen")

    async def _run(self) -> None:
        job = self.job or {}
        try:
            before = job["before"]
            self._add(f"start: origin/main {before['main'][:9]}, origin/dev {before['dev'][:9]}; merging " +
                      ", ".join(f"{c['branch']} {c['sha'][:9]}" for c in job["merges"]) +
                      (f"; tag {job['tag']}" if job.get("tag") else "") +
                      ("; then main back into dev" if job.get("backmerge") else ""))
            await asyncio.to_thread(self._prepare, job)
            await self._session()
            await asyncio.to_thread(self._check, job)
            self.state = "ok"
        except asyncio.CancelledError:
            self.error = "cancelled (the runner stopped); origin may be partly updated: check origin/main"
            self.state = "failed"
            raise
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            self._add("FAILED: " + self.error)
            self.state = "failed"
        finally:
            self.ended_at = time.time()

    async def _session(self) -> None:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow,
                                      PermissionResultDeny, ResultMessage, TextBlock, ToolUseBlock)
        job = self.job or {}

        async def can_use(tool: str, inp: dict, ctx) -> Any:
            ok, why = publish_decision(tool, inp, self.root, job.get("tag"), str(self.tag_file))
            if ok:
                return PermissionResultAllow()
            self._add(f"refused {tool}: {why}  [{str(inp.get('command') or inp.get('file_path') or '')[:160]}]")
            return PermissionResultDeny(message=why)

        opts = ClaudeAgentOptions(
            cwd=str(self.root), tools=TOOLS, allowed_tools=[], can_use_tool=can_use, setting_sources=[],
            system_prompt=instructions(job, self.tag_file), model=self.model, max_turns=MAX_TURNS, cli_path=self.cli_path,
            env={"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "", "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
            stderr=lambda l: self._add("[cli] " + l))
        last = ""
        async with ClaudeSDKClient(options=opts) as client:
            await client.query("Publish to main now, as instructed.")
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            last = b.text
                            self._add(b.text.strip())
                        elif isinstance(b, ToolUseBlock):
                            inp = b.input or {}
                            self._add("$ " + str(inp.get("command") or inp.get("file_path") or b.name))
                elif isinstance(msg, ResultMessage) and msg.is_error:
                    raise RuntimeError(f"the session ended with an error: {msg.result or msg.subtype}")
        m = re.search(r"PUBLISH-RESULT:\s*(ok|failed)\s*(.*)", last)
        if m and m.group(1) == "failed":
            raise RuntimeError("the session reported: " + (m.group(2) or "failed"))
