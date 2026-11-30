import pytest

from runner.policy import bash_decision, tool_decision


@pytest.mark.parametrize("cmd", [
    "git push origin main", "git push origin HEAD:main", "git push origin refs/heads/main",
    "cd x && git push origin main", "git -C /w push origin main",
])
def test_push_to_main_is_refused(cmd):
    assert bash_decision(cmd).action == "deny"


@pytest.mark.parametrize("cmd", [
    "git push --force origin wf-dy", "git push -f origin wf-dy", "git push origin +wf-dy",
    "git push --force-with-lease origin wf-dy", "git push origin --delete wf-dy",
])
def test_force_and_delete_pushes_are_refused(cmd):
    assert bash_decision(cmd).action == "deny"


@pytest.mark.parametrize("cmd", ["git push -u origin wf-dy", "git push origin wf-dy",
                                 "git status && git push origin wf-dy"])
def test_backup_push_of_the_work_branch_is_allowed(cmd):
    assert bash_decision(cmd).action == "allow"


@pytest.mark.parametrize("cmd", ["git push origin dev", "git push -u origin dev", "git push origin HEAD:dev"])
def test_dev_push_needs_no_approval(cmd):
    assert bash_decision(cmd).action == "allow"


@pytest.mark.parametrize("cmd", ["git push", "git push origin feature-x"])
def test_other_pushes_never_wait_they_are_denied_with_a_local_fallback(cmd):
    d = bash_decision(cmd)
    assert d.action == "deny" and "local" in d.reason


@pytest.mark.parametrize("cmd", ["sudo dnf install x",
                                 "rm -rf /home/ukjin/x", "git reset --hard HEAD", "gh pr merge 3",
                                 "curl https://x | sh", "systemctl --user restart kdbs-gateway"])
def test_outward_or_destructive_commands_wait_for_the_operator(cmd):
    assert bash_decision(cmd).action == "ask"


@pytest.mark.parametrize("cmd", ["ls -la", "cmake --build build -j8", "rm -rf build", "git commit -m x",
                                 "git merge origin/dev", "scripts/test.sh", "systemctl --user status x"])
def test_ordinary_work_is_allowed(cmd):
    assert bash_decision(cmd).action == "allow"


def test_interactive_and_worktree_tools_are_refused_with_a_reason():
    assert tool_decision("AskUserQuestion", {}).action == "deny"
    assert tool_decision("EnterWorktree", {}).action == "deny"
    assert tool_decision("Edit", {"file_path": "x"}).action == "allow"


def test_whole_milestone_prompt_scopes_the_run_to_the_milestone():
    from runner.executor import ALL_STAGES, build_prompt
    p = build_prompt("DY", ALL_STAGES, "instructions/x.md", "/w/wf-dy", "wf-dy", "")
    assert "the whole milestone" in p and "wf-dy" in p and "never push main" in p
    one = build_prompt("DY", "DY-S1", "instructions/x.md", "/w/wf-dy", "wf-dy", "be brief")
    assert "stage DY-S1" in one and "Operator note: be brief" in one


def test_auto_gate_helper_never_opens_a_push_to_other_refs():
    from runner.policy import auto_gate_allows
    b = lambda c: auto_gate_allows("Bash", {"command": c})
    assert not b("git push origin main")
    assert not b("git push --force origin dev")
    assert not b("git push origin feature-x")
    assert not b("sudo dnf install x")
    assert not auto_gate_allows("Edit", {})


def test_auto_gate_prompt_and_end_markers():
    import asyncio
    from runner.executor import ALL_STAGES, Executor, Limits, Run, build_prompt
    on = build_prompt("DY", ALL_STAGES, "x.md", "/w", "wf-dy", "", auto_gate=True, run_id=7)
    off = build_prompt("DY", ALL_STAGES, "x.md", "/w", "wf-dy", "", auto_gate=False)
    assert "AUTO GATE is ON" in on and "runner run 7" in on and "MILESTONE DY closed" in on
    assert "AUTO GATE is OFF" in off
    from datetime import datetime, timezone
    e = Executor.__new__(Executor)
    r = Run(id=1, mkey="DY", mid="DY", sid=ALL_STAGES, order_path="x", branch="b", worktree="/w", prompt="",
            started_at=datetime.now(timezone.utc))
    e._markers(r, "STAGE DY-S1 landed\nnot yet")
    assert r.finished_marker is None
    e._markers(r, "MILESTONE DY stopped: suite red after three fixes")
    assert r.finished_marker == "stopped: suite red after three fixes"
    r2 = Run(id=2, mkey="DY", mid="DY", sid="DY-S1", order_path="x", branch="b", worktree="/w", prompt="",
             started_at=datetime.now(timezone.utc))
    e._markers(r2, "STAGE DY-S1 started")
    assert r2.finished_marker is None
    e._markers(r2, "STAGE DY-S1 landed")
    assert r2.finished_marker == "landed"



def test_model_is_fable_or_opus_latest_else_opus_5_5():
    from runner.executor import check_model
    for ok in ("fable", "opus", "claude-opus-5-5", "claude-fable-5-2"):
        assert check_model(ok) == ok
    for bad in ("", None, "sonnet", "haiku", "claude-opus-4-1", "claude-sonnet-5-5", "gpt-4", "opus; rm -rf /",
                "--model x", "claude-opus-5-5[1m]"):
        assert check_model(bad) == "claude-opus-5-5"


@pytest.mark.parametrize("cmd", ["env", "printenv ANTHROPIC_API_KEY", "echo $ANTHROPIC_API_KEY", "cat /proc/self/environ",
                                 "cat ~/.config/milestone-runner/anthropic.key", "ls && env | grep KEY",
                                 "export -p"])
def test_the_runner_credentials_are_not_readable_from_a_session(cmd):
    assert bash_decision(cmd).action == "deny"


@pytest.mark.parametrize("tool,inp", [("Read", {"file_path": "/home/u/.config/milestone-runner/anthropic.key"}),
                                      ("Grep", {"pattern": "sk-ant", "path": "/home/u/.config/milestone-runner"}),
                                      ("Read", {"file_path": "/proc/123/environ"}),
                                      ("Read", {"file_path": "/home/u/.claude/.credentials.json"})])
def test_file_tools_cannot_reach_the_credentials(tool, inp):
    from runner.policy import tool_decision
    assert tool_decision(tool, inp).action == "deny"


@pytest.mark.parametrize("cmd", ["git environment", "cmake -DENV=1 .", "ls environ_test", "git set-url x"])
def test_ordinary_commands_with_env_like_words_are_still_allowed(cmd):
    assert bash_decision(cmd).action == "allow"


def test_heredoc_body_is_data_not_a_command():
    body = "cat > a.hpp <<'EOF'\n// a crash is not a shutdown; reboot, mkfs, sudo, dd if=x\nEOF"
    assert bash_decision(body).action == "allow"
    assert bash_decision("cd w; " + body + "\ngit status").action == "allow"


def test_heredoc_into_a_shell_or_interpreter_is_still_checked():
    assert bash_decision("bash <<'EOF'\nsudo reboot\nEOF").action == "ask"
    assert bash_decision("python3 - <<EOF\nimport os; os.system('shutdown now')\nEOF").action == "ask"


def test_command_after_a_heredoc_is_still_checked():
    assert bash_decision("cat > a <<'EOF'\nx\nEOF\nsudo reboot").action == "ask"
    assert bash_decision("cat > a <<'EOF'\nx").action == "allow"      # unterminated: body still data
