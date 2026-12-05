"""Keep every test run away from the live Console's data folder.

bridge.py picks its data folder at import: MIST_CONSOLE_DATA_DIR, or the
repo's own data/ when that is not set. app.py takes the folder from bridge and
starts its threads at import (the chat-list saver, the usage pollers, the
import scan). Each test file sets the variable for itself, but the first
import of bridge in the process decides, and test_api_fallback.py imports
bridge with nothing set. On 2026-12-05 a run of the whole suite thus loaded
the live sessions.json, wrote it back with test flags, added two test rows to
metrics.jsonl and a test chat to retention.json.

pytest loads this file before it imports any test module, so the variable is
set before the first import of bridge, in a run of one file or of all files.
"""
import os
import sys
import tempfile

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE_DATA = os.path.realpath(os.path.join(REPO, "data"))

os.environ["MIST_CONSOLE_DATA_DIR"] = tempfile.mkdtemp(prefix="mist-console-tests-")


def pytest_collection_finish(session):  # noqa: ARG001
    """Stop before the first test if any module still points at live data."""
    for name in ("bridge", "app", "remote", "share", "bookmarks", "embeds", "search"):
        mod = sys.modules.get(name)
        folder = getattr(mod, "DATA_DIR", None)
        if folder and os.path.realpath(folder) == LIVE_DATA:
            pytest.exit(f"{name}.DATA_DIR is the live data folder ({LIVE_DATA}); "
                        "no test may run on it", returncode=3)
