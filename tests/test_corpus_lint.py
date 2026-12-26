"""Tests for which files the corpus sweep checks, and how often."""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from scripts.corpus_lint import CorpusRoot, FileCollector, RootResolution, RuleCodeStr, sweep

if TYPE_CHECKING:
    from pathlib import Path

_SITE_PACKAGES = ".venv/lib/python3.14/site-packages"

_BARE_DICT = "def f() -> dict: ...\n"  # ML100, which needs only the file itself
_SELF_CAST = """\
from typing import NewType
UserId = NewType("UserId", str)
def f(user: UserId) -> None:
    UserId(user)
"""  # ML108, which reads the project's index


@pytest.fixture(autouse=True)
def _outside_any_git_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    # These tests run in the pre-commit hook, where git exports GIT_INDEX_FILE and friends.
    # Inherited, they would point the git commands below at this repository.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _git(cwd: Path, *args: str) -> None:
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "core.hooksPath=/dev/null")
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)


def _project(path: Path, package_source: str) -> CorpusRoot:
    """A committed project with one source file, and a venv holding one package."""
    _write(path / "app.py", "x = 1\n")
    _write(path / _SITE_PACKAGES / "pkg.py", package_source)
    _git(path, "init", "--quiet")
    _git(path, "add", "app.py")
    _git(path, "commit", "--quiet", "-m", "test")
    return CorpusRoot(name=path.name, path=path.resolve())


def _names(root: CorpusRoot, paths: list[Path]) -> list[str]:
    return [str(path.relative_to(root.path)) for path in paths]


def test_own_source_is_what_git_tracks(tmp_path: Path) -> None:
    root = _project(tmp_path / "one", _BARE_DICT)
    _write(root.path / "vendored" / "copy.py", "")

    files = FileCollector(third_party=True).collect(root)

    assert _names(root, files.own) == ["app.py"]
    assert _names(root, files.third_party) == [f"{_SITE_PACKAGES}/pkg.py"]


def test_worktrees_are_not_entered(tmp_path: Path) -> None:
    root = _project(tmp_path / "one", _BARE_DICT)
    worktree = root.path / ".claude" / "worktrees" / "feature"
    _git(root.path, "worktree", "add", "--quiet", "--detach", str(worktree))
    # Different content, so only the worktree check can be what keeps it out.
    _write(worktree / _SITE_PACKAGES / "other.py", "y = 2\n")

    files = FileCollector(third_party=True).collect(root)

    assert not [path for path in files.every_file() if path.is_relative_to(worktree.resolve())]


def test_a_root_that_is_itself_a_worktree_is_swept(tmp_path: Path) -> None:
    main = _project(tmp_path / "one", _BARE_DICT)
    worktree = tmp_path / "feature"
    _git(main.path, "worktree", "add", "--quiet", "--detach", str(worktree))
    _write(worktree / _SITE_PACKAGES / "pkg.py", _BARE_DICT)
    root = CorpusRoot(name="feature", path=worktree.resolve())

    files = FileCollector(third_party=True).collect(root)

    assert _names(root, files.every_file()) == ["app.py", f"{_SITE_PACKAGES}/pkg.py"]


def test_third_party_can_be_left_out(tmp_path: Path) -> None:
    root = _project(tmp_path / "one", _BARE_DICT)

    files = FileCollector(third_party=False).collect(root)

    assert _names(root, files.every_file()) == ["app.py"]


def test_root_outside_git_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # An empty listing would read as a project with no findings.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(SystemExit):
        FileCollector(third_party=True).collect(CorpusRoot(name="plain", path=tmp_path))


@pytest.mark.parametrize("jobs", [1, 2])
@pytest.mark.parametrize(
    ("source", "code", "expected"),
    [
        pytest.param(_BARE_DICT, "ML100", 1, id="file-only-rule-checks-content-once"),
        pytest.param(_SELF_CAST, "ML108", 2, id="project-wide-rule-checks-every-copy"),
    ],
)
def test_identical_third_party_files(tmp_path: Path, source: str, code: str, expected: int, jobs: int) -> None:
    roots = RootResolution([_project(tmp_path / name, source) for name in ("one", "two")], [])

    result = sweep(roots, [RuleCodeStr(code)], third_party=True, quiet=True, jobs=jobs)

    assert [finding.code for finding in result.findings] == [code] * expected
    assert (result.own_files, result.third_party_files, result.repeated_files) == (2, 1, 1)
