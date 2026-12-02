"""bin/mlock: a measurement is exclusive, builds are shared, a timeout runs nothing."""
import subprocess
import sys
import time
from pathlib import Path

from runner.executor import Limits, budget_text

MLOCK = str(Path(__file__).resolve().parent.parent / "bin" / "mlock")


def run(mode, cmd, d, wait="5", **kw):
    return subprocess.Popen([sys.executable, MLOCK, mode, "--wait-s", wait, "--", *cmd],
                            env={"RUNNER_MLOCK_DIR": str(d), "PATH": "/usr/bin:/bin"}, **kw)


def test_exit_status_and_no_command(tmp_path):
    assert run("build", ["sh", "-c", "exit 3"], tmp_path).wait() == 3


def test_measure_excludes_build_and_a_long_wait_warns_and_goes_on(tmp_path):
    m = run("measure", ["sleep", "2"], tmp_path)
    time.sleep(0.5)
    marker = tmp_path / "ran"
    b = run("build", ["touch", str(marker)], tmp_path, wait="0.5", stderr=subprocess.PIPE)
    time.sleep(1.2)
    assert b.poll() is None and not marker.exists()      # still waiting after wait-s, not failed
    assert b.wait() == 0 and marker.exists() and m.wait() == 0
    assert b"warning: still waiting" in b.stderr.read()


def test_builds_share(tmp_path):
    a = run("build", ["sleep", "1.5"], tmp_path)
    time.sleep(0.4)
    t = time.monotonic()
    assert run("build", ["true"], tmp_path, wait="1").wait() == 0 and time.monotonic() - t < 1
    a.wait()


def test_measure_waits_for_build_and_is_not_starved(tmp_path):
    a = run("build", ["sleep", "1.5"], tmp_path)
    time.sleep(0.4)
    m = run("measure", ["true"], tmp_path, wait="10")
    time.sleep(0.4)
    late = run("build", ["true"], tmp_path, wait="10")     # arrives after the measurement: waits behind it
    t = time.monotonic()
    assert m.wait() == 0 and late.wait() == 0
    assert time.monotonic() - t < 5 and a.wait() == 0


def test_prompt_states_the_lock():
    assert "mlock measure" not in budget_text(Limits())
    txt = budget_text(Limits(measure_lock="/x/bin/mlock"))
    assert "/x/bin/mlock measure -- " in txt and "/x/bin/mlock build -- " in txt and "minutes per stage" in txt and "only 10%" in txt
