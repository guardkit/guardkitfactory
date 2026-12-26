"""The code search runner's retry after a Probe abort, with a stand-in Probe.

These tests need no pinned program: a small shell script stands in for Probe
and exits the way Probe 0.6.0-rc341 did (a panic on stderr, then SIGABRT), so
they run everywhere, including where the real programs are not installed.
What the real programs do is tested in ``test_code_search.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from guardkitfactory import code_search


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"},
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "users.py").write_text(
        "class UserStore:\n"
        "    def __init__(self):\n"
        "        self.users = {}\n"
        "\n"
        "    def deactivate(self, user_id):\n"
        "        self.users[user_id].active = False\n"
        "\n"
        "def count_active(store):\n"
        "    return sum(1 for u in store.users.values() if u.active)\n"
    )
    (root / "tests" / "test_users.py").write_text(
        "from src.users import UserStore, count_active\n"
        "\n"
        "def test_count_active_ignores_inactive():\n"
        "    assert count_active(UserStore()) == 0\n"
    )
    (root / "src" / "broken.py").write_text("def oops(:\n    return 1\n")
    (root / "notes.dart").write_text("int countActive() => 0;\n")
    (root / "schema.sql").write_text("CREATE TABLE users (id int, active bool);\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _fake_toolkit(script: Path) -> dict:
    return {
        "dir": str(script.parent), "ok": True, "problems": [],
        "tools": {name: {"path": str(script), "version": t.version, "ok": True}
                  for name, t in code_search.PINNED_TOOLS.items()},
    }


def _fake_program(tmp_path: Path, body: str) -> Path:
    folder = tmp_path / "fakebin"
    folder.mkdir(exist_ok=True)
    script = folder / "prog"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return script


#: One block in Probe's JSON shape, for the stand-in Probe below.
_PROBE_ONE_BLOCK = json.dumps({
    "results": [{"file": "src/users.py", "lines": [8, 9], "code": "def count_active(store):",
                 "bm25_score": 1.0, "node_type": "function_definition",
                 "language": "python", "matched_keywords": ["count"]}],
    "limits": {"max_bytes": 1048576, "total_bytes": 24, "max_results": 20,
               "max_tokens": None, "total_tokens": 0},
})


def _aborting_probe(tmp_path: Path, panic_file: str) -> tuple[Path, Path]:
    """A stand-in Probe that, unless run with the Markdown ignores, prints a
    panic naming ``panic_file`` and stops itself with SIGABRT, as Probe
    0.6.0-rc341 did; with them it prints one block. Each call's arguments go
    on one line of the returned log."""
    calls = tmp_path / "calls.log"
    script = _fake_program(
        tmp_path,
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        'case "$*" in\n'
        '  *"--ignore *.md --ignore *.markdown") ;;\n'
        "  *) echo \"thread '<unnamed>' (7) panicked at src/language/"
        f"{panic_file}:240:69:\" >&2\n"
        "     echo 'end byte index 50 is not a char boundary' >&2\n"
        "     kill -ABRT $$ ;;\n"
        "esac\n"
        f"echo '{_PROBE_ONE_BLOCK}'\n",
    )
    return script, calls


def test_a_markdown_abort_is_searched_again_without_markdown(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script, calls = _aborting_probe(tmp_path, "markdown.rs")
    monkeypatch.setattr(code_search, "toolkit", lambda: _fake_toolkit(script))
    answer = code_search.run("search", repo, query="count active users")
    first, second = calls.read_text().splitlines()
    assert "--ignore" not in first
    assert second == first + " --ignore *.md --ignore *.markdown"
    assert answer["status"] == "partial", answer
    assert any("Markdown files were left out" in r for r in answer["truncation"]), answer
    assert any("panicked at src/language/markdown.rs" in d for d in answer["diagnostics"])
    assert [r["path"] for r in answer["results"]] == ["src/users.py"]


def test_an_abort_elsewhere_is_not_searched_again(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script, calls = _aborting_probe(tmp_path, "yaml.rs")
    monkeypatch.setattr(code_search, "toolkit", lambda: _fake_toolkit(script))
    answer = code_search.run("search", repo, query="count active users")
    assert len(calls.read_text().splitlines()) == 1
    assert answer["status"] == "tool_error", answer
    assert answer["note"] == "Probe's output was not JSON (exit -6)"
    assert not any("Markdown files were left out" in r for r in answer["truncation"])
