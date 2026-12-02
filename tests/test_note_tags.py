"""Every run is told the English note tags of ckdbs rule-workflow-mode.md ("Note tags")."""

TAGS = ("implemented", "improved", "measured", "benchmark", "experiment", "poc", "error", "hypothesis", "verified",
        "refuted", "discarded", "opened", "paused", "stopped")


def test_every_run_is_told_the_tags():
    from runner.executor import build_prompt
    for sid in ("ALL", "X-S1"):
        p = build_prompt("X", sid, "instructions/x.md", "/w", "wf-x", "")
        assert all(f"[{t}]" in p for t in TAGS)
