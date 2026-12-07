"""PROJECTS: what the runner works on.

A project is a main repository, whose `origin/<branch>` holds the register and
the work orders the board reads, and any number of sub repositories the
project's sessions also use. Each repository is named by its URL; a directory
of it on this host is optional and is where its skills are read from.

- The store keeps one row a project, a repository and a skill (store.py), and
  each project's milestones, status and history in tables of its own
  (`ProjectStore`). The queues and their workers are the runner's, not a
  project's: a queue item and a run carry their project.
- A `Site` is a project as the main process holds it: its view of the store,
  its mirror, its syncer and its milestone status.
- The project "in scope" is the one a request works on: the one the operator
  chose in the header (a setting of the whole runner, kept in the store), or
  the one a request names (the assistant, a session's msync). `Scoped` objects
  stand for "the scoped project's store / status" in the web code.
- Skills: a repository's own (`.claude/skills/<name>/SKILL.md` and
  `.claude/commands/<name>.md`) are registered as they are found; the operator
  adds others on the Repos page, kept as files under the runner's data
  directory. The project's orchestration session (runner/assistant.py) reads
  them and coordinates with them.

A store without the project tables (the tests' fakes) gives one project that
is the whole store: nothing is scoped and nothing can be added.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .repo import Mirror, RepoError

log = logging.getLogger("runner.projects")

KEY = r"[a-z][a-z0-9-]{1,15}"
SKILL_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}"
BRANCH = r"[A-Za-z0-9][A-Za-z0-9._/-]{0,62}"
ROLES = ("main", "sub")
SKILL_PLACES = ((".claude/skills", "skill"), (".claude/commands", "command"))
SKILL_MAX_CHARS = 60_000            # a skill's text as the orchestration session is given it
MANUAL_MAX_CHARS = 40_000           # a skill written on the Repos page
SCAN_EVERY_S = 300                  # a repository with a directory here: read again this often
FETCH_EVERY_S = 1800                # one read through a fetch of its URL
AUTOPILOT_STATES = ("off", "on", "done")
GOAL_STATES = ("open", "done", "dropped")
GOAL_MAX_CHARS = 3000
AP_EVERY_MIN_S, AP_EVERY_DEFAULT_S, AP_EVERY_MAX_S = 60, 300, 3600

_scope: ContextVar[Optional[str]] = ContextVar("runner_project", default=None)
_URL = re.compile(r"(?:https://|ssh://(?:[A-Za-z0-9._-]+@)?)[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._~/-]+"
                  r"|git@[A-Za-z0-9.-]+:[A-Za-z0-9._~/-]+")


def now() -> datetime:
    return datetime.now(timezone.utc)


def check_key(key: str) -> str:
    key = str(key or "").strip().lower()
    if not re.fullmatch(KEY, key):
        raise ValueError("a project's key is 2 to 16 of a-z, 0-9 and -, starting with a letter")
    return key


def check_url(url: str) -> str:
    """A repository URL git may fetch: https, ssh or the scp form. Nothing that names a helper or a local
    path (ext::, file://, an option)."""
    url = str(url or "").strip()
    if len(url) > 500 or not _URL.fullmatch(url) or ".." in url:
        raise ValueError("a repository's URL is https://host/path, ssh://host/path or git@host:path")
    return url


def repo_name(url: str) -> str:
    name = re.sub(r"\.git$", "", url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1])
    return re.sub(r"[^A-Za-z0-9._-]", "-", name)[:60] or "repo"


def web_url(url: str) -> Optional[str]:
    """The repository's page, for a link: the https form without .git, when the URL has one."""
    m = re.fullmatch(r"git@([A-Za-z0-9.-]+):(.+)", url)
    if m:
        url = f"https://{m.group(1)}/{m.group(2)}"
    if not url.startswith("https://"):
        return None
    return re.sub(r"\.git$", "", url.rstrip("/"))


def check_branch(branch: str) -> str:
    branch = str(branch or "").strip()
    if not re.fullmatch(BRANCH, branch) or ".." in branch or branch.endswith(("/", ".lock")):
        raise ValueError("a branch name is letters, digits, . _ / and -")
    return branch


def check_local_dir(path: str) -> Optional[str]:
    """'' -> None. Otherwise an absolute path of a directory on this host, as its real path."""
    path = str(path or "").strip()
    if not path:
        return None
    if path.startswith("~"):
        path = os.path.expanduser(path)
    if len(path) > 500 or not os.path.isabs(path) or "\0" in path:
        raise ValueError("the directory is an absolute path on this host")
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        raise ValueError(f"no such directory on this host: {path}")
    return real


def dir_state(path: Optional[str], url: str = "") -> dict:
    """What a repository's directory on this host is: for the page."""
    if not path:
        return {"set": False, "ok": False, "note": "no directory on this host"}
    p = Path(path)
    if not p.is_dir():
        return {"set": True, "ok": False, "note": "the directory is not there"}
    if not (p / ".git").exists():
        return {"set": True, "ok": False, "note": "not a git clone"}
    return {"set": True, "ok": True, "note": ""}


# ---- skills ----------------------------------------------------------------

def parse_front(text: str) -> tuple[dict, str]:
    """A skill file's front matter (`key: value` lines between two `---`) and its body."""
    meta: dict = {}
    if not text.startswith("---"):
        return meta, text
    lines = text.split("\n")
    for n in range(1, min(len(lines), 80)):
        if lines[n].strip() == "---":
            for ln in lines[1:n]:
                m = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$", ln)
                if m:
                    meta[m.group(1).lower()] = m.group(2).strip().strip("\"'")
                elif meta and ln.startswith((" ", "\t")):      # a folded value's next line
                    last = next(reversed(meta))
                    meta[last] = (meta[last] + " " + ln.strip()).strip()
            return meta, "\n".join(lines[n + 1:]).lstrip("\n")
    return meta, text


def _describe(meta: dict, body: str) -> str:
    d = meta.get("description") or ""
    if not d or d in (">", "|", ">-", "|-"):
        d = next((ln.strip() for ln in body.split("\n") if ln.strip() and not ln.startswith("#")), "")
    return d[:900]


def skill_of(path: str, text: str, kind: str) -> Optional[dict]:
    """A registry row's fields for one skill file, or None when its place gives no usable name."""
    meta, body = parse_front(text)
    parts = path.split("/")
    name = parts[-2] if kind == "skill" else re.sub(r"\.md$", "", parts[-1])
    if kind == "skill" and re.fullmatch(SKILL_NAME, meta.get("name") or ""):
        name = meta["name"]
    if not re.fullmatch(SKILL_NAME, name):
        return None
    return {"name": name, "kind": kind, "descr": _describe(meta, body), "path": path}


def skill_paths(files: list[str]) -> list[tuple[str, str]]:
    """Of a list of repository paths: the skill files, with their kind."""
    out = []
    for f in sorted(files):
        parts = f.split("/")
        if f.startswith(".claude/skills/") and len(parts) == 4 and parts[3] == "SKILL.md":
            out.append((f, "skill"))
        elif f.startswith(".claude/commands/") and len(parts) == 3 and f.endswith(".md"):
            out.append((f, "command"))
    return out


def scan_dir(root: str) -> list[dict]:
    """The skills of a repository's directory on this host, as it is checked out."""
    base = Path(root)
    files = []
    for place, kind in SKILL_PLACES:
        d = base / place
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*/SKILL.md" if kind == "skill" else "*.md")):
            files.append(f.relative_to(base).as_posix())
    out = []
    for f, kind in skill_paths(files):
        text = read_confined(base, f)
        row = text is not None and skill_of(f, text, kind)
        if row:
            out.append(row)
    return out


def read_confined(base: Path, rel: str, limit: int = 400_000) -> Optional[str]:
    """A file under `base`, only when its real path is still under base (no link out of the tree)."""
    try:
        real = (base / rel).resolve()
        real.relative_to(base.resolve())
        if not real.is_file() or real.stat().st_size > limit:
            return None
        return real.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


# ---- sites -----------------------------------------------------------------

@dataclass
class Site:
    """A project as the main process holds it."""
    key: str
    name: str
    slot: int
    first: bool
    store: Any
    syncer: Any = None
    ms: Any = None
    sync_stop: Any = None

    @property
    def mirror(self):
        return getattr(self.syncer, "mirror", None)


class Scoped:
    """Stands for one attribute of the project in scope (its store, its milestone status)."""

    def __init__(self, sites: "Sites", attr: str):
        object.__setattr__(self, "_sites", sites)
        object.__setattr__(self, "_attr", attr)

    def __getattr__(self, name):
        return getattr(getattr(self._sites.site(), self._attr), name)

    def __bool__(self):
        return getattr(self._sites.site(), self._attr) is not None


class Sites:
    def __init__(self, cfg, store, syncer=None, ms_class=None):
        from .msstate import MsState
        MsState = ms_class or MsState
        self.cfg, self.root = cfg, store
        self.legacy = not callable(getattr(store, "has_projects", None))
        self.sites: dict[str, Site] = {}
        self.first_key = "main"
        self._current: Optional[str] = None
        self._lock = threading.RLock()
        self._last_id = 0
        self.started = False            # the syncers run (the app's start-up)
        self._MsState = MsState
        if self.legacy:
            self.sites[self.first_key] = Site(self.first_key, "main", 0, True, store, syncer, MsState(store))
            return
        self._load(syncer)

    # -- ids -----------------------------------------------------------------

    def new_id(self) -> int:
        with self._lock:
            self._last_id = max(int(time.time() * 1000), self._last_id + 1)
            return self._last_id

    # -- the projects ----------------------------------------------------------

    def _load(self, syncer) -> None:
        rows = self.root.project_rows()
        if not any(r["slot"] == 0 for r in rows):
            self._make_first()
            rows = self.root.project_rows()
        for r in rows:
            self._site_of(r, syncer if r["slot"] == 0 else None)
            self._goal_from_row(r)
        self.first_key = next(r["key"] for r in rows if r["slot"] == 0)
        cur = None
        with contextlib.suppress(Exception):
            cur = self.root.setting("project")
        self._current = cur if cur in self.sites else self.first_key

    def _make_first(self) -> None:
        """The project the runner had before projects: its main repository is the configured one, and its
        tables are the store's own."""
        cfg = self.cfg
        name = repo_name(cfg.repo_url)
        key = re.sub(r"[^a-z0-9-]", "-", name.lower())[:16].strip("-")
        if not re.fullmatch(KEY, key):
            key = "main"
        t = now()
        self.root.project_insert({"id": self.new_id(), "key": key, "name": name, "slot": 0, "created_at": t,
                                  "goal": "", "autopilot": "off", "ap_every": AP_EVERY_DEFAULT_S})
        local = os.environ.get("RUNNER_CKDBS_DIR") or str(Path.home() / "workspaces" / name)
        self.root.repo_insert({"id": self.new_id(), "project": key, "role": "main", "name": name,
                               "url": cfg.repo_url, "branch": cfg.branch,
                               "local_dir": local if os.path.isdir(local) else None, "added_at": t})
        log.info("project %s made from the configured repository %s", key, cfg.repo_url)

    def _site_of(self, row: dict, syncer=None) -> Site:
        from .sync import Syncer
        first = row["slot"] == 0
        view = self.root.view(row["key"], row["slot"], first)
        if not first:
            view.ensure_schema()
            if syncer is None:
                main = self.main_repo(row["key"])
                if main is not None:
                    mirror = Mirror(self.cfg.data_dir / "mirrors" / f"{row['key']}.git", main["url"], main["branch"])
                    syncer = Syncer(self.cfg, view, mirror)
        site = Site(row["key"], row["name"], row["slot"], first, view, syncer, self._MsState(view))
        self.sites[row["key"]] = site
        return site

    def rows(self) -> list[dict]:
        if self.legacy:
            s = self.sites[self.first_key]
            return [{"id": 1, "key": s.key, "name": s.name, "slot": 0, "goal": "", "autopilot": "off",
                     "ap_model": None, "ap_every": AP_EVERY_DEFAULT_S, "ap_note": None, "ap_tick_at": None}]
        return self.root.project_rows()

    def row(self, key: Optional[str] = None) -> dict:
        key = key or self.key()
        for r in self.rows():
            if r["key"] == key:
                return r
        raise KeyError(f"no project {key}")

    def create(self, key: str, name: str, url: str, branch: str, local_dir: str = "") -> Site:
        """A new project with its main repository. Its tables are made, and its first sync starts."""
        if self.legacy:
            raise ValueError("this store has no projects")
        key, url, branch = check_key(key), check_url(url), check_branch(branch or "dev")
        local = check_local_dir(local_dir)
        name = (str(name or "").strip() or key)[:100]
        with self._lock:
            rows = self.root.project_rows()
            if any(r["key"] == key for r in rows):
                raise ValueError(f"there is a project {key} already")
            slot = max((r["slot"] for r in rows), default=0) + 1
            t = now()
            self.root.project_insert({"id": self.new_id(), "key": key, "name": name, "slot": slot, "created_at": t,
                                      "goal": "", "autopilot": "off", "ap_every": AP_EVERY_DEFAULT_S})
            self.root.repo_insert({"id": self.new_id(), "project": key, "role": "main", "name": repo_name(url),
                                   "url": url, "branch": branch, "local_dir": local, "added_at": t})
            site = self._site_of(self.row(key))
        if self.started:
            self.start_site(site)
        log.info("project %s made: %s (%s)", key, url, branch)
        return site

    def rename(self, key: str, name: str) -> None:
        name = str(name or "").strip()[:100]
        if not name:
            raise ValueError("a project needs a name")
        self.root.project_update(key, name=name, updated_at=now())
        self.sites[key].name = name

    # -- the project in scope ------------------------------------------------

    def current(self) -> str:
        return self._current or self.first_key

    def set_current(self, key: str) -> None:
        if key not in self.sites:
            raise KeyError(f"no project {key}")
        self._current = key
        if not self.legacy:
            self.root.setting_put("project", key, now())

    def key(self) -> str:
        k = _scope.get()
        return k if k in self.sites else self.current()

    def site(self, key: Optional[str] = None) -> Site:
        return self.sites[key if key in self.sites else self.key()]

    def site_for(self, project: Optional[str]) -> Site:
        """The site a queue item's or a run's `project` names (None or '' = the first project)."""
        return self.sites.get(project or self.first_key) or self.sites[self.first_key]

    @contextlib.contextmanager
    def scope(self, key: Optional[str]):
        """Within it, the project in scope is `key` (None or unknown: the first project)."""
        token = _scope.set(key if key in self.sites else self.first_key)
        try:
            yield self.sites[_scope.get()]
        finally:
            _scope.reset(token)

    def enter(self, key: Optional[str]) -> None:
        """Sets the scope for the rest of this context (a request)."""
        _scope.set(key if key in self.sites else self.current())

    def stamp(self, key: Optional[str] = None) -> Optional[str]:
        """What a row of the queues or the runs carries for a project: None for the first."""
        key = key or self.key()
        return None if key == self.first_key else key

    # -- syncers ---------------------------------------------------------------

    def start_site(self, site: Site) -> None:
        if site.syncer is not None and site.sync_stop is None and hasattr(site.syncer, "start"):
            _, site.sync_stop = site.syncer.start()

    def start(self) -> None:
        self.started = True
        for s in list(self.sites.values()):
            self.start_site(s)
        if not self.legacy:
            self._scan_stop = threading.Event()
            threading.Thread(target=self._scan_loop, name="skills-scan", daemon=True).start()

    def stop(self) -> None:
        for s in self.sites.values():
            if s.sync_stop is not None:
                s.sync_stop.set()
        if getattr(self, "_scan_stop", None) is not None:
            self._scan_stop.set()

    # -- repositories ----------------------------------------------------------

    def repos(self, key: Optional[str] = None) -> list[dict]:
        if self.legacy:
            return []
        rows = self.root.repo_rows(key or self.key())
        rows.sort(key=lambda r: (r["role"] != "main", r["id"]))
        return rows

    def main_repo(self, key: Optional[str] = None) -> Optional[dict]:
        return next((r for r in self.repos(key) if r["role"] == "main"), None)

    def repo(self, rid: int) -> dict:
        r = None if self.legacy else self.root.repo_row(int(rid))
        if r is None:
            raise KeyError("no such repository")
        return r

    def repo_add(self, url: str, branch: str = "", local_dir: str = "", key: Optional[str] = None) -> dict:
        """A sub repository of the project. Its main repository is given when the project is made."""
        if self.legacy:
            raise ValueError("this store has no projects")
        key = key or self.key()
        url, local = check_url(url), check_local_dir(local_dir)
        if any(r["url"] == url for r in self.repos(key)):
            raise ValueError("the project has this repository already")
        branch = check_branch(branch) if branch.strip() else "main"
        rid = self.new_id()
        self.root.repo_insert({"id": rid, "project": key, "role": "sub", "name": repo_name(url), "url": url,
                               "branch": branch, "local_dir": local, "added_at": now()})
        return self.repo(rid)

    def repo_edit(self, rid: int, changes: dict) -> dict:
        r = self.repo(rid)
        upd: dict = {}
        if "local_dir" in changes:
            upd["local_dir"] = check_local_dir(changes["local_dir"])
        if "branch" in changes and str(changes["branch"]).strip():
            upd["branch"] = check_branch(changes["branch"])
        if "url" in changes and str(changes["url"]).strip() and changes["url"] != r["url"]:
            if r["role"] == "main":
                raise ValueError("a project's main repository keeps its URL: its milestones are read from it; "
                                 "make another project for another repository")
            upd["url"] = check_url(changes["url"])
            upd["name"] = repo_name(upd["url"])
        if r["role"] == "main" and "branch" in upd and upd["branch"] != r["branch"]:
            raise ValueError("a project's main repository keeps its branch: its milestones are read from it")
        if upd:
            self.root.repo_update(r["id"], **upd)
        return self.repo(rid)

    def repo_remove(self, rid: int) -> None:
        r = self.repo(rid)
        if r["role"] == "main":
            raise ValueError("a project's main repository cannot be removed")
        for k in self.root.skill_rows(repo=r["id"]):
            if k["source"] == "manual":
                self._manual_file(k).unlink(missing_ok=True)
        self.root.repo_delete(r["id"])

    def repo_mirror(self, r: dict) -> Mirror:
        """Where a repository's `origin/<branch>` is fetched to when it has no directory here: the project's
        own mirror for its main repository, one of its own for a sub repository."""
        site = self.sites.get(r["project"])
        if r["role"] == "main" and site is not None and site.mirror is not None and hasattr(site.mirror, "ls_tree"):
            return site.mirror
        return Mirror(self.cfg.data_dir / "mirrors" / r["project"] / f"{r['id']}.git", r["url"], r["branch"])

    def describe(self, key: Optional[str] = None) -> dict:
        """The project for a worker and for the orchestration session: its repositories and where they are
        on the main server."""
        key = key or self.key()
        site = self.sites[key]
        rs = [{"id": r["id"], "role": r["role"], "name": r["name"], "url": r["url"], "branch": r["branch"],
               "dir": r.get("local_dir")} for r in self.repos(key)]
        return {"project": key, "name": site.name, "first": site.first,
                "main": next((r for r in rs if r["role"] == "main"), None),
                "subs": [r for r in rs if r["role"] != "main"]}

    # -- skills ----------------------------------------------------------------

    def skills(self, key: Optional[str] = None, repo: Optional[int] = None, enabled_only: bool = False) -> list[dict]:
        if self.legacy:
            return []
        rows = self.root.skill_rows(repo=repo) if repo is not None else self.root.skill_rows(key or self.key())
        rows.sort(key=lambda k: (k["name"].lower(), k["id"]))
        return [k for k in rows if k["enabled"] or not enabled_only]

    def skill(self, sid: int) -> dict:
        k = None if self.legacy else self.root.skill_row(int(sid))
        if k is None:
            raise KeyError("no such skill")
        return k

    def _manual_root(self) -> Path:
        return Path(self.cfg.data_dir) / "skills"

    def _manual_file(self, k: dict) -> Path:
        f = (self._manual_root() / k["path"]).resolve()
        f.relative_to(self._manual_root().resolve())        # ValueError: not the runner's file
        return f

    def skill_text(self, k: dict) -> str:
        """The skill's file, front matter and all. '' when it cannot be read now."""
        if k["source"] == "manual":
            try:
                return self._manual_file(k).read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                return ""
        r = self.repo(k["repo"])
        if r.get("local_dir"):
            return read_confined(Path(r["local_dir"]), k["path"]) or ""
        try:
            m = self.repo_mirror(r)
            return m.show(m.head(), k["path"]) or ""
        except (RepoError, OSError):
            return ""

    def scan(self, rid: int, fetch: bool = True) -> dict:
        """Reads a repository's skills and brings the registry in line: a skill found is registered (on),
        one whose text changed keeps its switch, one that is gone is taken out. A repository with a directory
        here is read there, as it is checked out; another through a fetch of its URL."""
        r = self.repo(rid)
        t = now()
        try:
            if r.get("local_dir"):
                if not os.path.isdir(r["local_dir"]):
                    raise RepoError("the directory is not there")
                found = scan_dir(r["local_dir"])
            else:
                m = self.repo_mirror(r)
                sha = m.fetch() if fetch else m.head()
                found = []
                for path, kind in skill_paths(m.ls_tree(sha, ".claude")):
                    row = skill_of(path, m.show(sha, path) or "", kind)
                    if row:
                        found.append(row)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:480]
            self.root.repo_update(r["id"], scan_at=t, scan_error=err)
            return {"error": err, "added": [], "removed": [], "skills": 0}
        have = {(k["kind"], k["name"]): k for k in self.root.skill_rows(repo=r["id"]) if k["source"] == "repo"}
        manual = {k["name"] for k in self.root.skill_rows(repo=r["id"]) if k["source"] == "manual"}
        added, removed, seen = [], [], set()
        for f in found:
            ident = (f["kind"], f["name"])
            if ident in seen or f["name"] in manual:
                continue
            seen.add(ident)
            old = have.get(ident)
            if old is None:
                self.root.skill_insert({"id": self.new_id(), "project": r["project"], "repo": r["id"], **f,
                                        "source": "repo", "enabled": True, "updated_at": t})
                added.append(f["name"])
            elif old["descr"] != f["descr"] or old["path"] != f["path"]:
                self.root.skill_update(old["id"], descr=f["descr"], path=f["path"], updated_at=t)
        for ident, old in have.items():
            if ident not in seen:
                self.root.skill_delete(old["id"])
                removed.append(old["name"])
        self.root.repo_update(r["id"], scan_at=t, scan_error=None)
        if added or removed:
            log.info("skills of %s/%s: added %s, removed %s", r["project"], r["name"], added, removed)
        return {"error": None, "added": added, "removed": removed, "skills": len(seen)}

    def _scan_loop(self) -> None:
        while not self._scan_stop.is_set():
            try:
                for r in self.root.repo_rows():
                    age = (now() - r["scan_at"]).total_seconds() if r.get("scan_at") else None
                    if r.get("local_dir") or age is None or age >= FETCH_EVERY_S:
                        self.scan(r["id"])
            except Exception:
                log.exception("the skills scan failed")
            self._scan_stop.wait(SCAN_EVERY_S)

    def skill_write(self, rid: int, name: str, descr: str, body: str, sid: Optional[int] = None) -> dict:
        """Adds a skill written on the page to a repository, or rewrites one (sid)."""
        r = self.repo(rid)
        name, descr, body = str(name or "").strip(), " ".join(str(descr or "").split()), str(body or "")
        if not re.fullmatch(SKILL_NAME, name):
            raise ValueError("a skill's name is letters, digits, . _ and -")
        if not descr or len(descr) > 900:
            raise ValueError("a skill needs a description (at most 900 characters): what it does and when to use it")
        if not body.strip() or len(body) > MANUAL_MAX_CHARS:
            raise ValueError(f"a skill needs its text (at most {MANUAL_MAX_CHARS} characters)")
        rows = self.root.skill_rows(repo=r["id"])
        if any(k["name"] == name and k["id"] != sid for k in rows):
            raise ValueError(f"this repository has a skill {name} already")
        rel = f"{r['project']}/{r['id']}/{name}/SKILL.md"
        f = (self._manual_root() / rel)
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(f"---\nname: {name}\ndescription: {descr}\n---\n\n{body.strip()}\n", encoding="utf-8")
        tmp.replace(f)
        t = now()
        if sid is None:
            sid = self.new_id()
            self.root.skill_insert({"id": sid, "project": r["project"], "repo": r["id"], "name": name,
                                    "kind": "skill", "descr": descr, "source": "manual", "path": rel,
                                    "enabled": True, "updated_at": t})
        else:
            old = self.skill(sid)
            if old["source"] != "manual" or old["repo"] != r["id"]:
                raise ValueError("only a skill written here can be rewritten here")
            if old["name"] != name:
                raise ValueError("a skill keeps its name; remove it and add another")
            self.root.skill_update(sid, descr=descr, updated_at=t)
        return self.skill(sid)

    def skill_remove(self, sid: int) -> None:
        k = self.skill(sid)
        if k["source"] != "manual":
            raise ValueError("a repository's own skill is taken out by deleting it in the repository; "
                             "switch it off here instead")
        with contextlib.suppress(OSError, ValueError):
            shutil.rmtree(self._manual_file(k).parent)
        self.root.skill_delete(k["id"])

    def skill_enable(self, sid: int, on: bool) -> None:
        self.root.skill_update(self.skill(sid)["id"], enabled=bool(on), updated_at=now())

    def catalog(self, key: Optional[str] = None) -> list[dict]:
        """The project's skills that are on, with their repository: what the orchestration session is told."""
        names = {r["id"]: r["name"] for r in self.repos(key)}
        return [{"id": k["id"], "name": k["name"], "kind": k["kind"], "repo": names.get(k["repo"], "?"),
                 "source": k["source"], "description": k["descr"]}
                for k in self.skills(key, enabled_only=True)]

    # -- goals (the Goals page) -------------------------------------------------
    #
    # A project has a list of goals in the operator's order. The autopilot works on the first open one; when it
    # says that one is reached, the goal is closed and the next open one is worked on. project.goal holds the
    # text of the one worked on now (what the autopilot and the assistant are told), kept in step here.

    def _goal_from_row(self, r: dict) -> None:
        """A project's goal from before the goal list becomes its first goal."""
        text = (r.get("goal") or "").strip()
        if not text:
            return
        try:
            if not self.root.goal_rows(r["key"]):
                self.root.goal_insert({"id": self.new_id(), "project": r["key"], "pos": 1, "text": text,
                                       "created_at": now()})
        except Exception:
            log.exception("project %s: its goal could not be moved to the goal list", r["key"])

    def goals(self, key: Optional[str] = None) -> list[dict]:
        if self.legacy:
            return []
        return self.root.goal_rows(key or self.key())

    def goal(self, gid: int) -> dict:
        g = None if self.legacy else self.root.goal_row(int(gid))
        if g is None:
            raise KeyError("no such goal")
        return g

    def active_goal(self, key: Optional[str] = None) -> Optional[dict]:
        """The goal the autopilot works on: the first open one."""
        return next((g for g in self.goals(key) if g["state"] == "open"), None)

    def _goals_changed(self, key: str) -> None:
        g = self.active_goal(key)
        text = g["text"] if g else ""
        if (self.row(key).get("goal") or "") != text:
            self.root.project_update(key, goal=text, updated_at=now())

    @staticmethod
    def _goal_text(text) -> str:
        text = str(text or "").strip()
        if not text:
            raise ValueError("write the goal")
        if len(text) > GOAL_MAX_CHARS:
            raise ValueError(f"a goal is at most {GOAL_MAX_CHARS} characters")
        return text

    def goal_add(self, key: str, text: str, first: bool = False) -> dict:
        if self.legacy:
            raise ValueError("this store has no projects")
        text = self._goal_text(text)
        with self._lock:
            rows = self.root.goal_rows(key)
            if first:
                pos = min((g["pos"] for g in rows), default=1) - 1
            else:
                pos = max((g["pos"] for g in rows), default=0) + 1
            gid = self.new_id()
            self.root.goal_insert({"id": gid, "project": key, "pos": pos, "text": text, "created_at": now()})
            self._goals_changed(key)
        return self.goal(gid)

    def goal_edit(self, gid: int, text=None, state=None, note=None) -> dict:
        g = self.goal(gid)
        upd: dict = {}
        if text is not None:
            upd["text"] = self._goal_text(text)
        if state is not None:
            if state not in GOAL_STATES:
                raise ValueError(f"a goal is one of {', '.join(GOAL_STATES)}")
            upd["state"] = state
            upd["done_at"] = now() if state != "open" else None
            if state == "open" and g["state"] != "open":
                # opened again: after the open goals, before nothing the autopilot works on now
                upd["pos"] = max((r["pos"] for r in self.root.goal_rows(g["project"]) if r["state"] == "open"),
                                 default=0) + 1
            if state == "open" and note is None:
                upd["note"] = None
        if note is not None:
            upd["note"] = str(note)[:1000]
        if upd:
            with self._lock:
                self.root.goal_update(g["id"], updated_at=now(), **upd)
                self._goals_changed(g["project"])
        return self.goal(gid)

    def goal_move(self, gid: int, to: int) -> list[dict]:
        """Moves an open goal to index `to` (0 = first) of its project's open goals. The list is numbered again:
        the open goals first, the closed ones after them."""
        g = self.goal(gid)
        if g["state"] != "open":
            raise ValueError("a closed goal has no place in the order: open it again first")
        with self._lock:
            rows = self.root.goal_rows(g["project"])
            opened = [r for r in rows if r["state"] == "open" and r["id"] != g["id"]]
            to = max(0, min(len(opened), int(to)))
            opened.insert(to, g)
            rows = opened + [r for r in rows if r["state"] != "open"]
            for n, r in enumerate(rows, 1):
                if r["pos"] != n:
                    self.root.goal_update(r["id"], pos=n)
            self._goals_changed(g["project"])
        return self.goals(g["project"])

    def goal_remove(self, gid: int) -> None:
        g = self.goal(gid)
        with self._lock:
            self.root.goal_delete(g["id"])
            self._goals_changed(g["project"])

    def goal_reached(self, key: str, why: str, gid: Optional[int] = None, reached: bool = True) -> Optional[dict]:
        """The autopilot's word on the goal it worked on. Reached: the goal is done and the next open one is
        worked on (the autopilot stays on; with none left it is done). Not reached without the operator: the
        goal stays open with why, and the autopilot stops. Returns the goal worked on next (None: none)."""
        g = None
        if gid is not None:
            with contextlib.suppress(KeyError):
                g = self.goal(gid)
            if g is not None and (g["project"] != key or g["state"] != "open"):
                g = None
        g = g or self.active_goal(key)
        if not reached:
            if g is not None:
                self.goal_edit(g["id"], note="needs the operator: " + why)
            self.autopilot_set(key, state="off", note="Needs you: " + why)
            return g
        if g is not None:
            self.goal_edit(g["id"], state="done", note=why)
        nxt = self.active_goal(key)
        if nxt is None:
            self.autopilot_set(key, state="done", note=why)
        else:
            self.autopilot_set(key, tick_at=None, note=f"Goal reached: {why[:400]} Next goal now.")
        return nxt

    # -- autopilot settings ------------------------------------------------------

    def autopilot_set(self, key: str, **f) -> dict:
        if self.legacy:
            raise ValueError("this store has no projects")
        upd: dict = {}
        if "goal" in f:
            goal = str(f["goal"] or "").strip()
            if len(goal) > 3000:
                raise ValueError("the goal is at most 3000 characters")
            upd["goal"] = goal
        if "every" in f and f["every"] not in (None, ""):
            try:
                every = int(f["every"])
            except (TypeError, ValueError):
                raise ValueError("every is a number of seconds")
            upd["ap_every"] = max(AP_EVERY_MIN_S, min(AP_EVERY_MAX_S, every))
        if "model" in f and f["model"]:
            upd["ap_model"] = str(f["model"])[:30]
        if "state" in f:
            if f["state"] not in AUTOPILOT_STATES:
                raise ValueError(f"autopilot is one of {', '.join(AUTOPILOT_STATES)}")
            upd["autopilot"] = f["state"]
        if "note" in f:
            upd["ap_note"] = f["note"]
        if "tick_at" in f:
            upd["ap_tick_at"] = f["tick_at"]
        if upd:
            self.root.project_update(key, updated_at=now(), **upd)
        return self.row(key)


class ExecScope:
    """The executor (or the hub) as the scoped project sees it: that project's runs, and a start that names
    the project's repositories. Everything else is the executor's own."""

    def __init__(self, ex, sites: Sites):
        object.__setattr__(self, "_ex", ex)
        object.__setattr__(self, "_sites", sites)

    def __getattr__(self, name):
        return getattr(self._ex, name)

    def __setattr__(self, name, value):
        setattr(self._ex, name, value)

    def _mine(self, run) -> bool:
        return (getattr(run, "project", None) or None) == self._sites.stamp()

    @property
    def runs(self) -> dict:
        return {k: r for k, r in self._ex.runs.items() if self._mine(r)}

    def active_runs(self) -> list:
        return [r for r in self._ex.active_runs() if self._mine(r)]

    def active_for(self, mkey: str):
        p = self._sites.stamp()
        return self._ex.active_for(mkey, p) if p else self._ex.active_for(mkey)

    async def start(self, **kw):
        if self._sites.stamp():
            kw["repo"] = await _to_thread(self._sites.describe, self._sites.key())
        return await self._ex.start(**kw)


async def _to_thread(fn, *a):
    import asyncio
    return await asyncio.to_thread(fn, *a)
