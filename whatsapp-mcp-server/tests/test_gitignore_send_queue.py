"""Runtime files of the scheduled send queue must never be committable.

send-queue/waq.py moves each queued message (recipient phone number and
text) between state folders next to the script. This repo is public, so
those folders, the queue lock and its log must stay ignored, while the
script itself stays tracked. The bridge token must stay ignored as well.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git_available() -> bool:
    if shutil.which("git") is None:
        return False
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


pytestmark = pytest.mark.skipif(not _git_available(), reason="needs git and a work tree")


def _is_ignored(path: str) -> bool:
    # --no-index: judge the path by .gitignore alone, whether or not it exists
    # or is tracked, so the test also covers files a future commit might add.
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "check-ignore", "--no-index", "-q", path],
        capture_output=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git check-ignore failed for {path}: {result.stderr!r}")
    return result.returncode == 0


@pytest.mark.parametrize(
    "path",
    [
        "send-queue/pending/0a1b2c3d.json",
        "send-queue/sending/0a1b2c3d.json",
        "send-queue/sent/0a1b2c3d.json",
        "send-queue/failed/0a1b2c3d.json",
        "send-queue/held/0a1b2c3d.json",
        "send-queue/.lock",
        "send-queue/queue.log",
        "send-queue/sent/notes.md",
        "send-queue/pending/stray.py",
        "whatsapp-bridge/store/.bridge-token",
    ],
)
def test_send_queue_runtime_files_are_ignored(path):
    assert _is_ignored(path), f"{path} could be committed to a public repo"


@pytest.mark.parametrize("path", ["send-queue/waq.py", "send-queue/README.md"])
def test_send_queue_code_and_docs_stay_tracked(path):
    assert not _is_ignored(path), f"{path} should be tracked, not ignored"
