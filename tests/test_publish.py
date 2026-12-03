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
from runner.web.publish import Publisher, instructions, publish_decision, tag_problem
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


TAGMSG = "/x/tag-message.txt"


@pytest.mark.parametrize("cmd", ["git tag -a v3.7.0 -F /x/tag-message.txt", "git tag -a v3.7.0 -F /x/tag-message.txt main",
                                 "git tag -d v3.7.0", "git push --atomic origin main refs/tags/v3.7.0",
                                 "git push origin dev", "git merge --no-ff 0123abc -m 'Merge wf-ge into main'"])
def test_with_a_tag_its_commands_are_allowed(cmd):
    assert publish_decision("Bash", {"command": cmd}, ROOT, "v3.7.0", TAGMSG)[0], cmd


@pytest.mark.parametrize("cmd", ["git push origin main", "git push origin main refs/tags/v3.7.0",
                                 "git push --atomic origin main refs/tags/v9", "git push --atomic origin main --tags",
                                 "git push origin refs/tags/v3.7.0", "git push --tags", "git tag -a v9 -F /x/tag-message.txt",
                                 "git tag -a v3.7.0 -m x", "git tag -f v3.7.0", "git tag -d v3.6.4", "git tag v3.7.0",
                                 "git tag -a v3.7.0 -F /etc/passwd", "git push --atomic --force origin main refs/tags/v3.7.0"])
def test_with_a_tag_main_goes_only_with_it_and_no_other_tag_is_touched(cmd):
    assert not publish_decision("Bash", {"command": cmd}, ROOT, "v3.7.0", TAGMSG)[0], cmd


@pytest.mark.parametrize("cmd", ["git tag -a v3.7.0 -F /x/tag-message.txt", "git tag -d v3.7.0", "git tag",
                                 "git push --atomic origin main refs/tags/v3.7.0"])
def test_without_a_tag_no_tag_command_is_allowed(cmd):
    assert not publish_decision("Bash", {"command": cmd}, ROOT)[0], cmd


def test_tag_names():
    for good in ("v3.7.0", "v3.6.5-rc1", "release_2026"):
        assert tag_problem(good) is None, good
    for bad in ("", "-v1", "v1..2", "v1.lock", "v1.", "a b", "v1;rm", "refs/tags/v1", "v$(id)", "x" * 65):
        assert tag_problem(bad), bad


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


ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
       "PATH": "/usr/bin:/bin"}


def commit(seed, name, text, msg):
    (seed / name).write_text(text)
    git(seed, "add", name); git(seed, "commit", "-m", msg)
    return git(seed, "rev-parse", "HEAD")


@pytest.fixture
def branches(origin):
    """main - base; dev = base + 'dev work' + wf-aa merged at AA-S2 (landed on dev only);
    wf-aa went on after that (one commit dev lacks); wf-bb is pushed only; notes is another head."""
    bare, seed = origin
    git(seed, "switch", "-c", "wf-aa", "dev"); aa = commit(seed, "aa", "1", "AA-S2: the cut")
    git(seed, "switch", "dev"); git(seed, "merge", "--no-ff", "wf-aa", "-m", "Merge wf-aa at AA-S2 into dev: the cut landed")
    git(seed, "push", "origin", "dev")
    git(seed, "switch", "wf-aa"); aa2 = commit(seed, "aa2", "2", "AA-S3 (in progress)"); git(seed, "push", "origin", "wf-aa")
    git(seed, "switch", "-c", "wf-bb", "main"); bb = commit(seed, "bb", "1", "BB-S1 stopped: not landed")
    git(seed, "push", "origin", "wf-bb")
    git(seed, "switch", "-c", "notes", "main"); commit(seed, "n", "1", "notes"); git(seed, "push", "origin", "notes")
    git(seed, "switch", "main")
    return bare, seed, {"aa": aa, "aa2": aa2, "bb": bb}


def run_publish(p, steps, picks=None, tag="", message=""):
    """One publish whose session is these git commands, by hand."""
    async def session():
        for a in steps(p.job):
            subprocess.run(["git", *a], cwd=p.root, check=True, capture_output=True, env={**ENV, "HOME": str(p.root)})
    p._session = session

    async def go():
        assert await p.start(picks, tag, message)
        await p._task
    asyncio.run(go())


def as_instructed(job):
    out = [("merge", "--no-ff", c["sha"], "-m", "m") for c in job["merges"]]
    return out + [("push", "origin", "main")]


def test_preview_lists_what_main_lacks(origin, tmp_path):
    bare, seed = origin
    p = Publisher(str(bare), tmp_path / "data")
    v = p.preview()
    assert v["can_publish"] and "1개" in v["lines"][0]
    assert [(c["id"], c["kind"], c["ahead"], c["subject"]) for c in v["candidates"]] == [("dev", "dev", 1, "dev work")]
    git(seed, "switch", "main"); (seed / "c").write_text("3"); git(seed, "add", "c"); git(seed, "commit", "-m", "doc on main")
    git(seed, "push", "origin", "main")
    assert any("되병합" in l for l in p.preview()["lines"])                      # main moved: dev gets main back
    assert Publisher("/nonexistent/x.git", tmp_path / "d2").preview()["can_publish"] is False


def test_the_rows_are_dev_what_landed_on_dev_only_and_what_is_a_work_branch_only(branches, tmp_path):
    bare, seed, sha = branches
    p = Publisher(str(bare), tmp_path / "data")
    rows = {c["id"]: c for c in p.preview()["candidates"]}
    assert [c["id"] for c in p.preview()["candidates"]] == ["dev", "landed:wf-aa", "branch:wf-aa", "branch:wf-bb", "branch:notes"]
    landed, work, bb = rows["landed:wf-aa"], rows["branch:wf-aa"], rows["branch:wf-bb"]
    assert (landed["kind"], landed["sha"], landed["stage"], landed["mkey"]) == ("landed", sha["aa"], "AA-S2", "AA")
    assert landed["subject"] == "the cut landed" and (landed["ahead"], landed["not_in_dev"]) == (2, 0)
    assert (work["kind"], work["sha"], work["ahead"], work["not_in_dev"]) == ("work", sha["aa2"], 3, 1)
    assert (bb["kind"], bb["ahead"], bb["not_in_dev"], bb["implies"], bb["conflict"]) == ("work", 1, 1, [], False)
    assert rows["branch:notes"]["kind"] == "other" and rows["branch:notes"]["mkey"] is None
    # a branch merges whole: what a row contains is said with it
    assert rows["dev"]["implies"] == ["landed:wf-aa"] and work["implies"] == ["landed:wf-aa"] and landed["implies"] == []


def test_the_plan_is_what_was_ticked_as_shown(branches, tmp_path):
    bare, seed, sha = branches
    p = Publisher(str(bare), tmp_path / "data")
    assert [c["id"] for c in p.plan()["merges"]] == ["dev"]                       # nothing named: dev, as before the list
    job = p.plan([{"id": "landed:wf-aa", "sha": sha["aa"]}, {"id": "branch:wf-aa", "sha": sha["aa2"]},
                  {"id": "branch:wf-bb", "sha": sha["bb"]}])
    assert [c["id"] for c in job["merges"]] == ["branch:wf-aa", "branch:wf-bb"]    # the landed part comes with wf-aa
    assert job["tag"] is None and job["backmerge"] is False
    text = instructions(job)
    assert f"git merge --no-ff {sha['aa2']} -m \"Merge wf-aa into main\"" in text and "git push origin main" in text
    assert "git tag" not in text and "--atomic" not in text
    with pytest.raises(ValueError, match="바뀌었습니다"):
        p.plan([{"id": "branch:wf-bb", "sha": "0" * 40}])                          # origin moved after the dialog read it
    with pytest.raises(ValueError, match="더 이상 없거나"):
        p.plan([{"id": "branch:wf-zz"}])
    with pytest.raises(ValueError, match="태그 이름"):
        p.plan([{"id": "dev"}], tag="v1;x")
    with pytest.raises(ValueError, match="메시지만"):
        p.plan([{"id": "dev"}], message="words")
    git(seed, "tag", "-a", "v1.0.0", "-m", "v1.0.0"); git(seed, "push", "origin", "v1.0.0")
    with pytest.raises(ValueError, match="이미 있습니다"):
        p.plan([{"id": "dev"}], tag="v1.0.0")
    job = p.plan([{"id": "landed:wf-aa"}], tag="v1.0.1")
    assert job["message"] == "v1.0.1 - main with wf-aa (AA-S2)" and p.latest_tag() == "v1.0.0"
    text = instructions(job, p.tag_file)
    assert f"git tag -a v1.0.1 -F {p.tag_file}" in text and "git push --atomic origin main refs/tags/v1.0.1" in text
    assert "git push origin main\n" not in text and "Merge wf-aa at AA-S2 into main" in text


def test_main_back_into_dev_only_when_everything_ticked_is_on_dev(branches, tmp_path):
    bare, seed, sha = branches
    commit(seed, "c", "3", "doc on main"); git(seed, "push", "origin", "main")
    p = Publisher(str(bare), tmp_path / "data")
    job = p.plan([{"id": "landed:wf-aa"}])
    assert job["backmerge"] and "git switch dev\n  git merge main\n  git push origin dev" in instructions(job)
    assert p.plan([{"id": "landed:wf-aa"}, {"id": "branch:wf-bb"}])["backmerge"] is False


def test_only_what_was_ticked_reaches_main(branches, tmp_path):
    bare, seed, sha = branches
    p = Publisher(str(bare), tmp_path / "data")
    run_publish(p, as_instructed, [{"id": "landed:wf-aa", "sha": sha["aa"]}])
    assert p.state == "ok", p.error
    assert p.result["merged"] == [{"id": "landed:wf-aa", "branch": "wf-aa", "sha": sha["aa"], "in_main": True}]
    assert p.result["tag"] is None and not any("WARNING" in l for l in p.lines)
    inside = lambda s: subprocess.run(["git", "merge-base", "--is-ancestor", s, "main"], cwd=bare).returncode == 0
    assert inside(sha["aa"]) and not inside(sha["aa2"]) and not inside(sha["bb"])
    assert [c["id"] for c in p.preview()["candidates"]] == ["dev", "branch:wf-aa", "branch:wf-bb", "branch:notes"]


def test_the_tag_goes_with_main_and_is_checked_on_origin(branches, tmp_path):
    bare, seed, sha = branches
    p = Publisher(str(bare), tmp_path / "data")

    def tagged(job):
        return [("merge", "--no-ff", c["sha"], "-m", "m") for c in job["merges"]] + [
            ("tag", "-a", job["tag"], "-F", str(p.tag_file)), ("push", "--atomic", "origin", "main", f"refs/tags/{job['tag']}")]
    run_publish(p, tagged, [{"id": "dev"}], tag="v2.0.0", message="v2.0.0 - what is built")
    assert p.state == "ok", p.error
    assert p.result["tag"] == {"name": "v2.0.0", "commit": p.result["main"], "on_main": True}
    assert git(bare, "tag", "-l", "--format=%(contents:subject)", "v2.0.0") == "v2.0.0 - what is built"
    assert git(bare, "cat-file", "-t", "v2.0.0") == "tag"                          # annotated

    q = Publisher(str(bare), tmp_path / "data2")                                   # main pushed, the tag not: a failure
    run_publish(q, as_instructed, [{"id": "branch:wf-bb"}], tag="v2.0.1")
    assert q.state == "failed" and "tag v2.0.1 is not an annotated tag on origin/main" in q.error
    assert q.result["tag"]["on_main"] is False


def test_what_a_failed_publish_left_in_the_clone_does_not_ride_along(branches, tmp_path):
    bare, seed, sha = branches
    p = Publisher(str(bare), tmp_path / "data")
    run_publish(p, lambda job: [("merge", "--no-ff", job["merges"][0]["sha"], "-m", "m"), ("tag", "-a", "v5", "-m", "x")],
                [{"id": "branch:wf-bb"}], tag="v5")                              # merged and tagged in the clone, never pushed
    assert p.state == "failed" and "does not contain what was to be published: wf-bb" in p.error
    run_publish(p, as_instructed, [{"id": "landed:wf-aa"}])
    assert p.state == "ok", p.error
    assert subprocess.run(["git", "merge-base", "--is-ancestor", sha["bb"], "main"], cwd=bare).returncode == 1
    run_publish(p, lambda job: as_instructed(job)[:1] + [("tag", "-a", "v5", "-F", str(p.tag_file)),
                                                         ("push", "--atomic", "origin", "main", "refs/tags/v5")],
                [{"id": "branch:wf-bb"}], tag="v5")                              # the leftover local v5 is not in the way
    assert p.state == "ok", p.error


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
    run_publish(q, as_instructed)
    assert q.state == "ok" and q.result["dev_in_main"] and q.error is None
    assert (tmp_path / "data2" / "publish" / "last.log").read_text().count("verified on origin") == 1


# -- the routes -------------------------------------------------------------------------

class FakePub:
    def __init__(self): self.started = 0; self.busy = False
    def preview(self): return {"can_publish": True, "lines": ["1 commit"], "state": "idle",
                               "candidates": [{"id": "branch:wf-zz", "mkey": "ZZ", "sha": "a" * 40}]}
    async def start(self, picks=None, tag="", message=""):
        if tag == "bad name": raise ValueError("태그 이름")
        if self.busy: return False
        self.started += 1; self.busy = True; self.asked = (picks, tag, message); return True
    def status(self, since=0): return {"state": "running", "lines": ["x"][since:], "total": 1, "error": None, "result": None}


def test_routes_need_the_key_and_start_once():
    pub = FakePub()
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token="t" * 32)
    c = TestClient(create_app(cfg, ChatStore(), None, start_sync=False, scheduler=Sched(), publisher=pub))
    for m, path in (("get", "/api/publish/preview"), ("post", "/api/publish"), ("get", "/api/publish/status")):
        assert getattr(c, m)(path, follow_redirects=False).status_code in (401, 303)
        assert getattr(c, m)(path, headers=ASSISTANT, follow_redirects=False).status_code in (401, 303)   # not the assistant's
    v = c.get("/api/publish/preview", headers=BROWSER).json()
    assert v["can_publish"] and "milestone" in v["candidates"][0]
    for bad in ({"picks": []}, {"picks": "dev"}, {"picks": ["dev"]}):
        assert c.post("/api/publish", headers=BROWSER, json=bad).status_code == 400
    assert c.post("/api/publish", headers=BROWSER, json={"picks": [{"id": "dev"}], "tag": "bad name"}).status_code == 400
    picks = [{"id": "landed:wf-zz", "sha": "a" * 40}]
    assert c.post("/api/publish", headers=BROWSER, json={"picks": picks, "tag": "v1.2.3", "message": "m"}).json() == {"ok": True}
    assert pub.asked == (picks, "v1.2.3", "m") and pub.started == 1
    assert c.post("/api/publish", headers=BROWSER).status_code == 409 and pub.started == 1
    assert c.get("/api/publish/status?since=1", headers=BROWSER).json()["lines"] == []
