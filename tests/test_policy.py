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


# ---- the push rules, word by word (runs 2026-11-30 to 2026-12-01: 36 of 42 push commands refused) ----

@pytest.mark.parametrize("cmd", [
    "git push --no-verify origin dev",
    "git push --no-verify -u origin wf-fq",
    "git push -q origin HEAD:refs/heads/dev",
    "git push origin refs/heads/wf-fq",
])
def test_a_flag_that_moves_nothing_does_not_refuse_a_dev_or_work_branch_push(cmd):
    assert bash_decision(cmd).action == "allow"


@pytest.mark.parametrize("cmd", [
    "git push origin dev 2>&1 | tail -3",
    "git push -u origin wf-fq 2>&1 | tail -3",
    "git push origin dev > /tmp/push.log 2>&1",
    "git push origin dev &> /tmp/push.log",
    "timeout 60 git push --no-verify -u origin wf-fq 2>&1 | tail -3",
    "git push origin dev\necho done",
    "git push origin dev # the milestone's landing",
])
def test_a_redirection_a_pipe_or_a_following_line_does_not_refuse_the_push(cmd):
    assert bash_decision(cmd).action == "allow"


@pytest.mark.parametrize("cmd", [
    'git push --no-verify origin "$merge":refs/heads/dev',            # rule-dev-branch.md, "a confirmed stage"
    "git push origin 2d0bf0cedc56b85e09e70aa325047ab115ea0731:refs/heads/dev",
    "git push origin HEAD:wf-fq",
])
def test_a_merge_commit_pushed_to_dev_by_its_id_is_allowed(cmd):
    assert bash_decision(cmd).action == "allow"


@pytest.mark.parametrize("cmd", [
    "git push origin dev wf-dy",
    '(git push origin HEAD:refs/heads/dev wf-ek:refs/heads/wf-ek > /tmp/wf-ek/push.log 2>&1; echo "exit=$?")',
])
def test_dev_and_the_work_branch_in_one_push_are_allowed(cmd):
    assert bash_decision(cmd).action == "allow"


def test_the_stage_merge_as_run_fq_wrote_it_is_allowed():
    cmd = ('git fetch origin dev 2>&1 | tail -1; tree=$(git merge-tree --write-tree origin/dev HEAD) ; rc=$?; '
           'echo "merge-tree rc=$rc tree=$(echo "$tree" | head -1)"; if [ $rc -eq 0 ]; then '
           'merge=$(git commit-tree "$tree" -p origin/dev -p HEAD -m "Merge wf-fq at FQ-S1 into dev: templated '
           'transactions registered and called (superblock 43)\n\nThe suite ran on wf-fq at f15887cb4."); '
           'echo "merge=$merge"; echo "$merge" > /tmp/fq/dev-merge.sha; '
           'timeout 60 git push --no-verify origin "$merge":refs/heads/dev 2>&1 | tail -4; '
           'echo "push rc=${PIPESTATUS[0]}"; fi')
    assert bash_decision(cmd).action == "allow"
    assert bash_decision(cmd.replace("refs/heads/dev", "refs/heads/main")).action == "deny"


@pytest.mark.parametrize("cmd", [
    'msync FQ note --stage FQ-S1 --note "merged into local dev. Retry: git push origin dev." 2>&1 | tail -3',
    'git commit -q -m "FQ-S1: the dev step - git push origin dev was refused"',
    "git commit -m 'docs: a session never runs git push origin main'",
    "cat >> log.md <<'EOF'\nRetry: git push origin feature-x\nEOF\ngit add -A",
    'msync EY note --note "land record $(git rev-parse --short=9 HEAD)); git push origin dev refused" 2>&1 | tail -1',
    'echo "dev=$(git rev-parse --short origin/dev)"; pgrep -fa "ctest|git push" | grep -v pgrep',
    "git commit -m 'the close: `git push origin main` is the operator own'",       # single quotes run nothing
])
def test_a_push_named_inside_a_message_or_a_note_is_text(cmd):
    assert bash_decision(cmd).action == "allow"


@pytest.mark.parametrize("cmd", [
    'bash -c "git push origin main"',
    'echo "git push origin main" | sh',
    'ssh host "git push origin main"',
    'x="$(git push origin main)"',
    'echo "done: $(git push origin feature-x)"',
    'git commit -m "the close: `git push origin main` is the operator own"',      # backticks in double quotes run
    'echo "$(echo "a b"; git push origin main)"',                                  # a quote nested in a substitution
    "python3 - <<'EOF'\nimport os; os.system('git push origin feature-x')\nEOF",
    'c="git push origin main"; $c',
    "echo `git push origin main`",
    "(git push origin main)",
    "{ git push origin main; }",
    "echo ok; msync note --note \"x\" && eval 'git push origin main'",
])
def test_quoted_text_that_can_run_is_still_judged_as_a_push(cmd):
    assert bash_decision(cmd).action == "deny"


@pytest.mark.parametrize("cmd", [
    "git push origin HEAD:main 2>&1 | tail -3",
    'git push --no-verify origin "$merge":refs/heads/main',
    "git push origin dev main",
    "git push origin dev # ok\ngit push origin main",
])
def test_a_push_to_main_is_refused_whatever_stands_around_it(cmd):
    d = bash_decision(cmd)
    assert d.action == "deny" and "main" in d.reason


@pytest.mark.parametrize("cmd", [
    "git push origin :wf-dy",                      # an empty source deletes
    "git push -fu origin wf-dy",
    "git push --no-verify origin +HEAD:dev",
    "git push --prune origin dev",
    "git push --force-if-includes origin dev",
    "git push --mirror origin",
])
def test_deletes_and_forces_are_refused_in_every_spelling(cmd):
    d = bash_decision(cmd)
    assert d.action == "deny" and "rule 5" in d.reason


@pytest.mark.parametrize("cmd", [
    "git push origin main:dev",                    # main into dev is the operator's
    "git push origin refs/heads/main:refs/heads/dev",
    "git push upstream dev",
    "git push origin",
    "git push origin dev feature-x",
    'git push origin "$branch"',
    "git push --tags origin dev",
    "git push --all origin",
    "git push --receive-pack=/tmp/x origin dev",
    "git push --repo=elsewhere origin dev",
    "git push origin HEAD:feature-x 2>&1 | tail -3",
])
def test_every_other_push_is_denied_with_the_local_fallback(cmd):
    d = bash_decision(cmd)
    assert d.action == "deny" and "local" in d.reason


def test_a_command_the_lexer_cannot_read_falls_back_to_the_stricter_text_rules():
    assert bash_decision("git push origin 'unclosed").action == "deny"
    assert bash_decision("echo 'unclosed; git push origin main").action == "deny"
    assert bash_decision("git push origin dev; echo 'unclosed").action == "allow"    # what the text rules allowed
    assert bash_decision("git push --no-verify origin dev; echo 'unclosed").action == "deny"   # stricter, not looser


def test_lex_splits_commands_and_drops_redirections():
    from runner.policy import lex
    words = lambda c: [[w.text for w in seg] for seg in lex(c)]
    assert words("a b && c | d; e\nf") == [["a", "b"], ["c"], ["d"], ["e"], ["f"]]
    assert words('git push origin "$m":refs/heads/dev 2>&1 >/dev/null') == [["git", "push", "origin", "$m:refs/heads/dev"]]
    assert words("echo 'a b' \"c d\" e\\ f # g") == [["echo", "a b", "c d", "e f"]]
    assert words("x=$(git status)") == [["x=$"], ["git", "status"]]
    with pytest.raises(ValueError):
        lex('echo "open')


def test_a_push_beside_a_held_command_still_waits_for_the_operator():
    assert bash_decision("git push origin dev && sudo reboot").action == "ask"
    assert bash_decision("git push origin dev 2>&1 | tail -3; git reset --hard HEAD").action == "ask"


# -- the runner's store is a kds_server too -----------------------------------

@pytest.mark.parametrize("cmd", [
    "kill -9 -- -2828496 2>/dev/null; kill -9 2828496 2>/dev/null; pkill -x kds_server 2>/dev/null; sleep 2",
    "pkill kds_server", "pkill -9 kds_server", "pkill -f kds_server", "pkill -x 'kds_server'", "pkill kds",
    "pkill -u ukjin -x kds_server", "pkill server", "pkill -f bench-runs/orchestration", 'pkill -f "$HOME/bench-runs"',
    "killall kds_server", "killall -9 kds_server", "/usr/bin/killall -q kds_server",
    "kill $(pgrep kds_server)", "kill -9 $(pidof kds_server)", 'kill "$(pgrep -f kds_server)"',
    "kill `pgrep -x kds_server`", "pgrep kds_server | xargs kill", "pgrep -f runner.db | xargs -r kill -9",
])
def test_killing_kds_server_by_name_is_refused_because_the_store_is_one(cmd):
    d = bash_decision(cmd)
    assert d.action == "deny" and "runner's own store" in d.reason and "by pid" in d.reason


@pytest.mark.parametrize("cmd", [
    "pkill -f 'bench-runs/gb/bin-copy/kds_server_spike'", "pkill -x kds_server_spike", "killall kds_server_spike",
    'pkill -f "$HOME/bench-runs/gb/bin-copy/kds_server "', "pkill -f 'kds_server /home/ukjin/bench-runs/gb/data'",
    "pkill -f '[k]ds_server .*--port 15471'", "pkill -f 'run_series.sh pilot2'", "pkill -f 'gb_s0_premise.py run'",
    "pgrep -af kds_server", "pidof kds_server", "ps -eo pid,cmd | grep kds_server | grep -v grep",
    "kill 12345", "kill -- -$(cat driver.pid)", "kill -9 $(cat build/kds_server.pid)",
    "git commit -m 'never pkill kds_server by name'", "echo 'pkill -x kds_server' >> notes.md",
])
def test_killing_ones_own_servers_by_pid_or_by_path_is_allowed(cmd):
    assert bash_decision(cmd).action == "allow"
