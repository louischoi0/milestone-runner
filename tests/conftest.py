import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Tests never write into the live runtime directory: every config.load() in a test points at a throwaway
# data dir (on disk, not /tmp, per the host's placement rule), removed at the end of the session.
import atexit
import os
import shutil
import tempfile

_base = Path.home() / "bench-runs" / "orchestration" / "test-data"
_base.mkdir(parents=True, exist_ok=True)
_data = tempfile.mkdtemp(prefix="run-", dir=_base)
os.environ["RUNNER_DATA_DIR"] = _data
atexit.register(shutil.rmtree, _data, True)
