"""Tests for deciding which file an import refers to."""

from __future__ import annotations

import pytest

from ml_lints.analyzers.module_paths import ImportedModule, ModulePaths

_SITE = "/repo/.venv/lib/python3.14/site-packages"


def _paths(*paths: str) -> ModulePaths:
    found = ModulePaths()
    for path in paths:
        found.add(path)
    return found


def _absolute(name: str) -> ImportedModule:
    return ImportedModule(name, level=0)


@pytest.mark.parametrize("size", [10, 2_000])
def test_lookup_consults_a_candidate_set_that_does_not_grow_with_the_project(size: int) -> None:
    # Imports are resolved tens of times for every file checked, so a walk over every path
    # makes checking a project cost the square of its file count. Asserting the candidate
    # count rather than the elapsed time keeps the guard deterministic: a reintroduced scan
    # fails this at 2,000 modules no matter how fast the machine is.
    paths = _paths(*(f"/repo/pkg/mod_{n}.py" for n in range(size)))
    assert len(paths.candidates_for("pkg.mod_7")) == 1


def test_package_init_is_a_candidate_for_the_package_name_only() -> None:
    # Filing __init__.py under "__init__" would put every package in the project into one
    # bucket that each lookup consults, leaving resolution linear in project size.
    paths = _paths(*(f"/repo/pkg_{n}/__init__.py" for n in range(100)))
    assert list(paths.candidates_for("pkg_7")) == ["/repo/pkg_7/__init__.py"]


@pytest.mark.parametrize(
    ("dotted_name", "level", "expected"),
    [
        pytest.param("models", 1, "/repo/a/pkg/models.py", id="sibling"),
        pytest.param("", 1, "/repo/a/pkg/__init__.py", id="own-package"),
        pytest.param("other.models", 2, "/repo/a/other/models/__init__.py", id="parent"),
        pytest.param("missing", 1, None, id="missing"),
        # `..models` is /repo/a/models.py, which does not exist. The sibling must not stand in.
        pytest.param("models", 2, None, id="wrong-level"),
        pytest.param("models", 20, None, id="beyond-the-top"),
    ],
)
def test_relative_import_is_exact(dotted_name: str, level: int, expected: str | None) -> None:
    paths = _paths(
        "/repo/a/pkg/__init__.py",
        "/repo/a/pkg/models.py",
        "/repo/a/other/models/__init__.py",
        "/repo/b/pkg/models.py",
        f"{_SITE}/vendor/models.py",
    )
    assert paths.resolve("/repo/a/pkg/app.py", ImportedModule(dotted_name, level)) == expected


@pytest.mark.parametrize(
    ("files", "importer", "dotted_name", "expected"),
    [
        pytest.param([f"{_SITE}/pydantic/dataclasses.py"], "/repo/app.py", "dataclasses", None, id="stdlib"),
        pytest.param(
            ["/repo/api/solver/__init__.py", "/repo/api/routes/solver.py"],
            "/repo/api/routes/solver.py",
            "solver",
            "/repo/api/solver/__init__.py",
            id="never-itself",
        ),
        pytest.param(
            [f"{_SITE}/starlette/middleware/opentelemetry.py"],
            "/repo/app.py",
            "opentelemetry",
            None,
            id="inside-an-installed-package",
        ),
        # google is a namespace package: it has no __init__.py to show that it is one.
        pytest.param([f"{_SITE}/google/auth/__init__.py"], "/repo/app.py", "auth", None, id="inside-a-namespace"),
        pytest.param(
            [f"{_SITE}/google/auth/__init__.py"],
            "/repo/app.py",
            "google.auth",
            f"{_SITE}/google/auth/__init__.py",
            id="installed",
        ),
        pytest.param(["/repo/schemas/outcome.py"], f"{_SITE}/anyio/a.py", "outcome", None, id="installed-to-project"),
        pytest.param(
            [f"{_SITE}/attr/a.py", "/other/.venv/lib/site-packages/idna/core.py"],
            f"{_SITE}/attr/a.py",
            "idna.core",
            None,
            id="installed-to-another-environment",
        ),
        pytest.param(
            ["/repo/svc/config.py", f"{_SITE}/config.py"],
            "/repo/app.py",
            "config",
            "/repo/svc/config.py",
            id="source-root-before-installed",
        ),
        # cache/client.py wants the redis library, not the module beside it.
        pytest.param(
            ["/repo/cache/__init__.py", "/repo/cache/redis.py", f"{_SITE}/redis/__init__.py"],
            "/repo/cache/client.py",
            "redis",
            f"{_SITE}/redis/__init__.py",
            id="installed-before-package-directory",
        ),
        # Some projects put an __init__.py in the directory their imports start from.
        pytest.param(
            ["/repo/api/__init__.py", "/repo/api/solver/types.py"],
            "/repo/scripts/bench.py",
            "solver.types",
            "/repo/api/solver/types.py",
            id="package-directory-as-last-resort",
        ),
        pytest.param(
            ["/repo/a/pkg/models.py", "/repo/b/pkg/models.py"],
            "/repo/b/tests/test_models.py",
            "pkg.models",
            "/repo/b/pkg/models.py",
            id="nearest-service",
        ),
        pytest.param(
            ["/repo/src/pkg/models.py", "/repo/.claude/worktrees/x/src/pkg/models.py"],
            "/repo/tests/test_models.py",
            "pkg.models",
            "/repo/src/pkg/models.py",
            id="not-the-worktree",
        ),
        pytest.param(
            ["/repo/src/pkg/models.py", "/repo/.claude/worktrees/x/src/pkg/models.py"],
            "/repo/.claude/worktrees/x/tests/test_models.py",
            "pkg.models",
            "/repo/.claude/worktrees/x/src/pkg/models.py",
            id="from-inside-the-worktree",
        ),
        pytest.param(
            ["/repo/a/pkg/models.py", "/repo/b/pkg/models.py"],
            "/repo/tests/test_models.py",
            "pkg.models",
            None,
            id="equally-near",
        ),
        pytest.param(
            ["/repo/models.py", "/repo/models/__init__.py"],
            "/repo/app.py",
            "models",
            "/repo/models/__init__.py",
            id="package-before-module",
        ),
        pytest.param(["/repo/mydb/models.py"], "/repo/app.py", "db.models", None, id="partial-directory-name"),
        pytest.param(["pkg/models.py"], "app.py", "pkg.models", "pkg/models.py", id="relative-paths"),
    ],
)
def test_absolute_import(files: list[str], importer: str, dotted_name: str, expected: str | None) -> None:
    # The order files are found in must not decide the answer.
    assert _paths(*files).resolve(importer, _absolute(dotted_name)) == expected
    assert _paths(*reversed(files)).resolve(importer, _absolute(dotted_name)) == expected
