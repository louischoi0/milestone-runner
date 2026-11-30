"""The header sync icon is add-only: it adds milestones the latest snapshot lacks
and never writes a snapshot or touches what is already indexed."""
import dataclasses
from types import SimpleNamespace

import runner.sync as sync_mod
from runner.sync import Syncer


class FakeMirror:
    def fetch(self): return "c" * 40
    def reader(self, sha): return lambda path: None


class FakeStore:
    def __init__(self, have):
        self.have, self.added, self.snapshots = have, [], 0
    def latest(self): return {"id": 7, "commit": "old"}
    def milestones(self, snap): return [{"key": k} for k in self.have]
    def add_milestones(self, snap, new): self.added.append((snap, [m.key for m in new]))
    def write_snapshot(self, *a, **k): self.snapshots += 1


def make(have, parsed, monkeypatch):
    st = FakeStore(have)
    s = Syncer(SimpleNamespace(mirror_dir=".", repo_url="", branch="dev"), st, FakeMirror())
    s._seed = lambda: None
    monkeypatch.setattr(sync_mod, "parse_all",
                        lambda sha, rd: SimpleNamespace(milestones=[SimpleNamespace(key=k) for k in parsed]))
    return s, st


def test_adds_only_unseen_milestones(monkeypatch):
    s, st = make(["M1", "M2"], ["M1", "M2", "M3", "M4"], monkeypatch)
    r = s.add_new()
    assert r["added"] == ["M3", "M4"] and st.added == [(7, ["M3", "M4"])] and st.snapshots == 0


def test_nothing_new_changes_nothing(monkeypatch):
    s, st = make(["M1", "M2"], ["M1", "M2"], monkeypatch)
    r = s.add_new()
    assert r["added"] == [] and st.added == [] and st.snapshots == 0


def test_removed_or_edited_entries_are_ignored(monkeypatch):
    s, st = make(["M1", "M2"], ["M2"], monkeypatch)    # M1 gone from the register: left as is
    assert s.add_new()["added"] == [] and st.added == []
