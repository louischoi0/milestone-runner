"""The header's publish icon: the permission rule of the publish session, origin checks on local repositories,
and the routes. The Claude session itself is replaced by plain git steps."""

import asyncio
import dataclasses
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from runner import config as config_mod
from runner.web.app import create_app
from runner.web.publish import Publisher, publish_decision
from tests.test_chat import ASSISTANT, BROWSER, ChatStore, Sched

ROOT = Path("/x/clone")


@pytest.mark.parametrize("cmd", ["git fetch origin", "git switch main", "git merge --ff-only origin/main",
                                 "git merge --no-ff origin/dev -m \"Merge dev into main\"", "git push origin main",
                                 "git push origin dev", "git status", "git log --oneline -5", "git merge --abort",
                                 "git add -A", "git commit -m 'resolve register'", "scripts/test.sh"])
def test_allowed_commands(cmd):
    assert publish_decision("Bash", {"command": cmd}, ROOT)[0], cmd


@pytest.mark.parametrize("cmd", ["git push --force origin main", "git push -f origin main", "git push origin main --force",
                                 "git push origin +main", "git push origin dev:main", "git push origin wf-x", "git push",
                                 "git push --delete origin dev", "git push origin main --no-verify", "git reset --hard HEAD~1",
                                 "git branch -D dev", "git -C /tmp push origin main", "git -c core.hooksPath=x merge dev",
                                 "git fetch origin && git push origin main", "git status; rm -rf /", "git log | sh",
                                 "git status > /etc/x", "git status $(id)", "git status `id`", "rm -rf .", "curl http://x",
                                 "bash -c 'git push origin main'", "git config alias.x '!sh'", "git stash", "git remote add x y",
                                 "git log --output=/tmp/x", "git commit --no-verify -m x", "git mv a b"])
def test_refused_commands(cmd):
    assert not publish_decision("Bash", {"command": cmd}, ROOT)[0], cmd


def test_files_are_only_inside_the_clone():
    assert publish_decision("Edit", {"file_path": str(ROOT / "docs/a.md")}, ROOT)[0]
    assert not publish_decision("Edit", {"file_path": str(ROOT / ".git/hooks/pre-push")}, ROOT)[0]
    assert not publish_decision("Write", {"file_path": "/etc/passwd"}, ROOT)[0]
    assert not publish_decision("WebFetch", {}, ROOT)[0]


# -- origin checks on local repositories ----------------------------------------------

def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(cwd)}).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    bare, seed = tmp_path / "origin.git", tmp_path / "seed"
    git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    git(tmp_path, "clone", str(bare), str(seed))
    git(seed, "switch", "-c", "main")
    (seed / "a").write_text("1")
    git(seed, "add", "a"); git(seed, "commit", "-m", "base"); git(seed, "push", "origin", "main")
    git(seed, "switch", "-c", "dev"); (seed / "b").write_text("2")
    git(seed, "add", "b"); git(seed, "commit", "-m", "dev work"); git(seed, "push", "origin", "dev")
    return bare, seed


def test_preview_counts_what_main_lacks(origin, tmp_path):
    bare, seed = origin
    p = Publisher(str(bare), tmp_path / "data")
    v = p.preview()
    assert v["can_publish"] and "1개" in v["lines"][0] and any("dev work" in l for l in v["lines"])
    git(seed, "switch", "main"); (seed / "c").write_text("3"); git(seed, "add", "c"); git(seed, "commit", "-m", "doc on main")
    git(seed, "push", "origin", "main")
    assert any("되병합" in l for l in p.preview()["lines"])                      # main moved: dev gets main back
    assert Publisher("/nonexistent/x.git", tmp_path / "d2").preview()["can_publish"] is False


def test_the_result_is_read_from_origin_not_from_the_session(origin, tmp_path, monkeypatch):
    bare, seed = origin
    p = Publisher(str(bare), tmp_path / "data")

    async def lying_session():                    # says nothing, pushes nothing
        p._add("PUBLISH-RESULT: ok abc")
    monkeypatch.setattr(p, "_session", lying_session)

    async def go():
        assert await p.start() and not await p.start()               # one at a time
        await p._task
    asyncio.run(go())
    assert p.state == "failed" and "does not contain" in p.error and "FAILED" in p.status()["lines"][-1]

    q = Publisher(str(bare), tmp_path / "data2")

    async def real_steps():                        # what the session does, by hand
        for a in (("switch", "main"), ("merge", "--no-ff", "origin/dev", "-m", "Merge dev into main"), ("push", "origin", "main")):
            q.root.exists() and subprocess.run(["git", *a], cwd=q.root, check=True, capture_output=True,
                                              env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                                                   "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
    monkeypatch.setattr(q, "_session", real_steps)

    async def go2():
        await q.start(); await q._task
    asyncio.run(go2())
    assert q.state == "ok" and q.result["dev_in_main"] and q.error is None
    assert (tmp_path / "data2" / "publish" / "last.log").read_text().count("verified on origin") == 1


# -- the routes -------------------------------------------------------------------------

class FakePub:
    def __init__(self): self.started = 0; self.busy = False
    def preview(self): return {"can_publish": True, "lines": ["1 commit"], "state": "idle"}
    async def start(self):
        if self.busy: return False
        self.started += 1; self.busy = True; return True
    def status(self, since=0): return {"state": "running", "lines": ["x"][since:], "total": 1, "error": None, "result": None}


def test_routes_need_the_key_and_start_once():
    pub = FakePub()
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token="t" * 32)
    c = TestClient(create_app(cfg, ChatStore(), None, start_sync=False, scheduler=Sched(), publisher=pub))
    for m, path in (("get", "/api/publish/preview"), ("post", "/api/publish"), ("get", "/api/publish/status")):
        assert getattr(c, m)(path, follow_redirects=False).status_code in (401, 303)
        assert getattr(c, m)(path, headers=ASSISTANT, follow_redirects=False).status_code in (401, 303)   # not the assistant's
    assert c.get("/api/publish/preview", headers=BROWSER).json()["can_publish"]
    assert c.post("/api/publish", headers=BROWSER).json() == {"ok": True}
    assert c.post("/api/publish", headers=BROWSER).status_code == 409 and pub.started == 1
    assert c.get("/api/publish/status?since=1", headers=BROWSER).json()["lines"] == []
