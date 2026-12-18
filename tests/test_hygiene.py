import json
import os
import subprocess
import sys

import pytest

from .test_config_clean import REPO_ROOT


SCRIPT = REPO_ROOT / "scripts/check_oss_hygiene.py"


def git(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(
        ["git", "-C", str(repo), *args], env=env, check=True, capture_output=True, timeout=5,
    )


def check_hygiene(repo):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--strict", "--json", "--repo-root", str(repo)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=10,
    )
    return run.returncode, json.loads(run.stdout)


@pytest.fixture
def git_repo(tmp_path):
    git(tmp_path, "init", "-q")
    return tmp_path


@pytest.mark.parametrize(("path", "rule", "contents", "line"), [
    ("boards/local/priv/board.yaml", "private-path", b"name: priv\n", None),
    ("artifact", "binary-file", bytes([0x7F]) + b"ELF\x01\x01", None),
    ("script.txt", "user-path", ("resource=" + "/".join(("", "home", "pytest-user", "file")) + "\n").encode(),
     1),
    ("notes.txt", "blocklist", b"# First line\nUses SyntheticTestTerm here.\n", 2),
], ids=["private-board", "elf", "user-home", "blocklist"])
def test_hygiene_rejects_forbidden_tracked_content(git_repo, path, rule, contents, line):
    blocklist = git_repo / "boards/local/priv/hygiene-blocklist.txt"
    blocklist.parent.mkdir(parents=True)
    blocklist.write_text("# fixture term\n\nsynthetictestterm\n", encoding="utf-8")
    source = git_repo / path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(contents)

    # The same file is outside the gate's scope until it is tracked.
    assert check_hygiene(git_repo) == (0, {"ok": True, "violations": [], "errors": []})
    git(git_repo, "add", "-f", "--", path)

    violation = {"path": path, "rule": rule}
    if line is not None:
        violation["line"] = line
    assert check_hygiene(git_repo) == (1, {"ok": False, "violations": [violation], "errors": []})


def test_hygiene_allows_tracked_local_readme(git_repo):
    readme = git_repo / "boards/local/README.md"
    readme.parent.mkdir(parents=True)
    readme.write_text("Place local board configurations here.\n", encoding="utf-8")
    git(git_repo, "add", "-f", "--", "boards/local/README.md")
    assert check_hygiene(git_repo) == (0, {"ok": True, "violations": [], "errors": []})


def test_current_repository_passes_strict_hygiene():
    assert check_hygiene(REPO_ROOT) == (0, {"ok": True, "violations": [], "errors": []})
