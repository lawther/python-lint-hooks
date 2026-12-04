"""CLI entry point for ml-lint."""

from __future__ import annotations

import argparse
import inspect
import sys
import textwrap
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import pathspec
from pydantic import BaseModel, ConfigDict, Field

from ml_lints.rules import all_rules
from ml_lints.runner import check_paths
from ml_lints.violation import RuleCode, Violation


def _split_comma_list(value: str) -> list[str]:
    """Parse one `--flag value` occurrence into a list of trimmed, non-empty items.

    Used as the `type=` for --select/--ignore/--exclude and their extend- variants,
    each combined with `action="append"`. A single token per occurrence (rather than
    `nargs="+"`) avoids an argparse ambiguity where a multi-token option greedily
    swallows a following `nargs="*"` positional (e.g. the `paths` argument) when the
    flag is given before it on the command line.
    """
    return [item.strip() for item in value.split(",") if item.strip()]


def _flatten_groups(groups: list[list[str]] | None) -> list[str] | None:
    if groups is None:
        return None
    return [item for group in groups for item in group]


# Ruff's default exclusion list
RUFF_DEFAULT_EXCLUDE = [
    ".bzr",
    ".direnv",
    ".eggs",
    ".git",
    ".git-rewrite",
    ".hg",
    ".mypy_cache",
    ".nox",
    ".pants.d",
    ".pytype",
    ".ruff_cache",
    ".svn",
    ".tox",
    ".venv",
    "__pypackages__",
    "_build",
    "buck-out",
    "build",
    "dist",
    "node_modules",
    "venv",
]


class _HooksConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    exclude: list[str] = Field(default_factory=lambda: RUFF_DEFAULT_EXCLUDE)
    extend_exclude: list[str] = Field(default_factory=list, alias="extend-exclude")
    respect_gitignore: bool = Field(default=True, alias="respect-gitignore")
    force_exclude: bool = Field(default=False, alias="force-exclude")
    select: list[str] = Field(default_factory=list)
    extend_select: list[str] = Field(default_factory=list, alias="extend-select")
    ignore: list[str] = Field(default_factory=list)
    extend_ignore: list[str] = Field(default_factory=list, alias="extend-ignore")


class _ToolTable(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ml_lints: _HooksConfig | None = Field(default=None, alias="ml-lints")
    ml_lint: _HooksConfig | None = Field(default=None, alias="ml-lint")
    python_lint_hooks: _HooksConfig | None = Field(default=None, alias="python-lint-hooks")

    def get_config(self) -> _HooksConfig:
        return self.ml_lints or self.ml_lint or self.python_lint_hooks or _HooksConfig()


class _PyprojectConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tool: _ToolTable = Field(default_factory=_ToolTable)


@dataclass(frozen=True)
class _RunConfig:
    paths: list[Path]
    exclude: list[str]
    extend_exclude: list[str]
    respect_gitignore: bool
    force_exclude: bool
    select: list[str]
    ignore: list[str]

    @classmethod
    def from_args(cls, args: argparse.Namespace, hooks_config: _HooksConfig) -> _RunConfig:
        # Exclusion logic (matches Ruff's override/additive behaviour)
        exclude = _flatten_groups(getattr(args, "exclude", None))
        if exclude is None:
            exclude = hooks_config.exclude

        extend_exclude = hooks_config.extend_exclude
        cli_extend_exclude = _flatten_groups(getattr(args, "extend_exclude", None))
        if cli_extend_exclude:
            extend_exclude = extend_exclude + cli_extend_exclude

        # Boolean flags
        respect_gitignore = getattr(args, "respect_gitignore", None)
        if respect_gitignore is None:
            respect_gitignore = hooks_config.respect_gitignore

        force_exclude = getattr(args, "force_exclude", None)
        if force_exclude is None:
            force_exclude = hooks_config.force_exclude

        # Selection logic: CLI --select overrides Config select.
        select = _flatten_groups(getattr(args, "select", None))
        if select is None:
            select = hooks_config.select

        # Selection logic: extend-select is additive across CLI and Config.
        extend_select = hooks_config.extend_select
        cli_extend_select = _flatten_groups(getattr(args, "extend_select", None))
        if cli_extend_select:
            extend_select = extend_select + cli_extend_select

        final_select = select + extend_select
        if not final_select:
            # If nothing is selected, default to all ML rules (Ruff selects some by default)
            final_select = ["ML"]

        # Ignore logic: CLI --ignore overrides Config ignore.
        ignore = _flatten_groups(getattr(args, "ignore", None))
        if ignore is None:
            ignore = hooks_config.ignore

        # Ignore logic: extend-ignore is additive across CLI and Config.
        extend_ignore = hooks_config.extend_ignore
        cli_extend_ignore = _flatten_groups(getattr(args, "extend_ignore", None))
        if cli_extend_ignore:
            extend_ignore = extend_ignore + cli_extend_ignore

        final_ignore = ignore + extend_ignore

        return cls(
            paths=[Path(p) for p in args.paths],
            exclude=exclude,
            extend_exclude=extend_exclude,
            respect_gitignore=respect_gitignore,
            force_exclude=force_exclude,
            select=final_select,
            ignore=final_ignore,
        )


def _load_hooks_config(config_path: Path) -> _HooksConfig:
    if not config_path.exists():
        return _HooksConfig()
    with config_path.open("rb") as f:
        return _PyprojectConfig.model_validate(tomllib.load(f)).tool.get_config()


def _find_project_root(path: Path) -> Path:
    abs_path = path.resolve()
    cwd = Path.cwd().resolve()

    # Paths inside (or equal to) the invocation directory share its root, even if a
    # subdirectory happens to carry its own pyproject.toml/.gitignore (e.g. a monorepo
    # sub-package). Otherwise CLI-relative --exclude patterns and gitignore lookups would
    # silently shift to that subdirectory instead of matching what the caller intended.
    # Only genuinely external paths (outside the invocation tree) search from themselves,
    # so linting a sibling repo still picks up that repo's own root and pyproject.toml.
    path_inside_cwd = abs_path == cwd or cwd in abs_path.parents
    start_dir = cwd if path_inside_cwd else (abs_path if abs_path.is_dir() else abs_path.parent)
    for d in (start_dir, *start_dir.parents):
        if (d / ".git").exists() or (d / ".gitignore").exists() or (d / "pyproject.toml").exists():
            return d
    return start_dir


def _load_gitignore_lines(root: Path) -> list[str]:
    gitignore_path = root / ".gitignore"
    if gitignore_path.exists():
        with gitignore_path.open("r", encoding="utf-8") as f:
            return f.readlines()
    return []


def _is_excluded(path: Path, spec: pathspec.PathSpec, gitignore_spec: pathspec.PathSpec, root: Path) -> bool:
    try:
        rel_path = path.resolve().relative_to(root.resolve())
    except ValueError:
        return False

    # pathspec expects posix-style paths
    path_str = rel_path.as_posix()
    if path.is_dir():
        path_str += "/"

    # Check explicit excludes
    if spec.match_file(path_str):
        return True

    # Check gitignore if enabled
    return gitignore_spec.match_file(path_str)


class _EffectiveSpecs(NamedTuple):
    spec: pathspec.PathSpec
    gitignore_spec: pathspec.PathSpec


def _collect_out_of_root_files(path: Path) -> list[Path]:
    if path.is_file() and path.suffix == ".py":
        return [path.resolve()]
    if path.is_dir():
        return [p.resolve() for p in sorted(path.rglob("*.py"))]
    return []


def _compute_effective_specs(
    config: _RunConfig,
    path_str: str,
    full_spec: pathspec.PathSpec,
    full_gitignore_spec: pathspec.PathSpec,
    gitignore_lines: list[str],
) -> _EffectiveSpecs:
    if config.force_exclude:
        return _EffectiveSpecs(spec=full_spec, gitignore_spec=full_gitignore_spec)

    # Ruff behaviour: if not force_exclude, we ignore exclusions matching the search path itself.
    # This allows explicitly passed files/dirs to be linted even if globally excluded.
    all_exclude_patterns = config.exclude + config.extend_exclude
    active_exclude = [
        pat
        for pat in all_exclude_patterns
        if not pathspec.PathSpec.from_lines("gitwildmatch", [pat]).match_file(path_str)
    ]
    active_gitignore = [
        line
        for line in gitignore_lines
        if not pathspec.PathSpec.from_lines("gitwildmatch", [line]).match_file(path_str)
    ]
    return _EffectiveSpecs(
        spec=pathspec.PathSpec.from_lines("gitwildmatch", active_exclude),
        gitignore_spec=pathspec.PathSpec.from_lines("gitwildmatch", active_gitignore),
    )


def _collect_matching_files(
    path: Path,
    specs: _EffectiveSpecs,
    root: Path,
) -> list[Path]:
    if path.is_file() and path.suffix == ".py":
        return [path]
    if not path.is_dir():
        return []
    files: list[Path] = []
    for dir_path, dir_names, file_names in path.walk():
        # Pruning here, rather than filtering each file afterwards, keeps an excluded
        # directory (a virtual environment, an agent worktree) from being walked at all.
        # As in git, a '!' pattern cannot re-include a file beneath an excluded directory.
        dir_names[:] = [name for name in dir_names if not _is_excluded_dir(dir_path / name, specs, root)]
        for name in file_names:
            py_file = dir_path / name
            if py_file.suffix != ".py":
                continue
            py_file_abs = py_file.resolve()
            if not _is_excluded(py_file_abs, specs.spec, specs.gitignore_spec, root):
                files.append(py_file_abs)
    return sorted(files)


def _is_excluded_dir(dir_path: Path, specs: _EffectiveSpecs, root: Path) -> bool:
    # The walk does not follow symlinks, so dir_path stays beneath the resolved root.
    dir_str = f"{dir_path.relative_to(root).as_posix()}/"
    return specs.spec.match_file(dir_str) or specs.gitignore_spec.match_file(dir_str)


class _ProjectConfig(NamedTuple):
    run_config: _RunConfig
    root: Path


class _CollectedFiles(NamedTuple):
    files: list[Path]
    file_enabled_codes: dict[Path, frozenset[RuleCode]]


def _get_project_config(
    p: Path,
    args: argparse.Namespace,
    config_cache: dict[Path, _RunConfig],
) -> _ProjectConfig:
    path = (Path.cwd() / p).resolve()
    root = _find_project_root(path)

    config_path = Path(args.config) if args.config is not None else root / "pyproject.toml"

    # Root is always recomputed per path above (sibling paths can have different roots
    # even under one shared --config), but the parsed config for a given config file is
    # cached since re-reading pyproject.toml for every path would be wasteful.
    config_path_abs = config_path.resolve()
    if config_path_abs not in config_cache:
        hooks_config = _load_hooks_config(config_path)
        config_cache[config_path_abs] = _RunConfig.from_args(args, hooks_config)

    return _ProjectConfig(run_config=config_cache[config_path_abs], root=root)


def _compute_enabled_codes(run_config: _RunConfig) -> frozenset[RuleCode]:
    return frozenset(
        cls.code
        for cls in all_rules()
        if any(cls.code.startswith(s) for s in run_config.select)
        and not any(cls.code.startswith(i) for i in run_config.ignore)
    )


def _collect_files_for_path(
    p: Path,
    config: _RunConfig,
    root: Path,
    full_spec: pathspec.PathSpec,
) -> list[Path]:
    path = (Path.cwd() / p).resolve()

    gitignore_lines = _load_gitignore_lines(root) if config.respect_gitignore else []
    full_gitignore_spec = pathspec.PathSpec.from_lines("gitwildmatch", gitignore_lines)

    try:
        rel_path = path.relative_to(root)
        path_str = rel_path.as_posix()
        if path.is_dir() and path_str != ".":
            path_str += "/"
    except ValueError:
        return _collect_out_of_root_files(path)

    if config.force_exclude and _is_excluded(path, full_spec, full_gitignore_spec, root):
        return []

    specs = _compute_effective_specs(
        config,
        path_str,
        full_spec,
        full_gitignore_spec,
        gitignore_lines,
    )
    return _collect_matching_files(path, specs, root)


def _collect_files(args: argparse.Namespace) -> _CollectedFiles:
    files: list[Path] = []
    file_enabled_codes: dict[Path, frozenset[RuleCode]] = {}
    seen: set[str] = set()

    config_cache: dict[Path, _RunConfig] = {}

    for path_str in args.paths:
        p = Path(path_str)
        proj = _get_project_config(p, args, config_cache)
        all_exclude_patterns = proj.run_config.exclude + proj.run_config.extend_exclude
        full_spec = pathspec.PathSpec.from_lines("gitwildmatch", all_exclude_patterns)

        path_files = _collect_files_for_path(p, proj.run_config, proj.root, full_spec)
        enabled_codes = _compute_enabled_codes(proj.run_config)

        for f in path_files:
            f_str = str(f)
            if f_str not in seen:
                seen.add(f_str)
                files.append(f)
                file_enabled_codes[f] = enabled_codes

    return _CollectedFiles(files=files, file_enabled_codes=file_enabled_codes)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ml-lints",
        description="Check Python files for bare dict/tuple returns and classes defined inside functions.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["."],
        help="Files or directories to check (default: current directory)",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to config file (default: pyproject.toml in target project root)",
    )
    parser.add_argument(
        "--exclude",
        type=_split_comma_list,
        action="append",
        metavar="PATH[,PATH...]",
        help=(
            "Comma-separated list of paths to omit from analysis (repeatable). "
            "WARNING: This completely overrides default exclusions (like .venv, .git, etc.). "
            "Use --extend-exclude to preserve defaults and add new ones."
        ),
    )
    parser.add_argument(
        "--extend-exclude",
        type=_split_comma_list,
        action="append",
        metavar="PATH[,PATH...]",
        dest="extend_exclude",
        help="Like --exclude, but adds additional files and directories on top of those already excluded",
    )
    parser.add_argument(
        "--respect-gitignore",
        action=argparse.BooleanOptionalAction,
        dest="respect_gitignore",
        help="Respect file exclusions via `.gitignore` and other standard ignore files",
    )
    parser.add_argument(
        "--force-exclude",
        action=argparse.BooleanOptionalAction,
        dest="force_exclude",
        help="Enforce exclusions, even for paths passed to Ruff directly on the command-line",
    )
    parser.add_argument(
        "--select",
        type=_split_comma_list,
        action="append",
        metavar="CODE[,CODE...]",
        help=(
            "Comma-separated list of rule codes to enable (repeatable), e.g. ML001. "
            "WARNING: This overrides the default selected rules. "
            "Use --extend-select to preserve defaults and add new ones."
        ),
    )
    parser.add_argument(
        "--extend-select",
        type=_split_comma_list,
        action="append",
        metavar="CODE[,CODE...]",
        dest="extend_select",
        help="Like --select, but adds additional rule codes on top of those already selected",
    )
    parser.add_argument(
        "--ignore",
        type=_split_comma_list,
        action="append",
        metavar="CODE[,CODE...]",
        help=(
            "Comma-separated list of rule codes to ignore (repeatable), e.g. ML200. "
            "WARNING: This overrides the default ignored rules. "
            "Use --extend-ignore to preserve defaults and add new ones."
        ),
    )
    parser.add_argument(
        "--extend-ignore",
        type=_split_comma_list,
        action="append",
        metavar="CODE[,CODE...]",
        dest="extend_ignore",
        help="Like --ignore, but adds additional rule codes on top of those already ignored",
    )
    parser.add_argument(
        "--explain",
        help="Print rationale and examples for a specific rule code (e.g., ML102)",
    )
    args = parser.parse_args()

    if args.explain:
        _explain_rule(args.explain)
        return

    collected = _collect_files(args)
    all_violations: list[Violation] = check_paths(collected.files, collected.file_enabled_codes)

    for violation in sorted(all_violations, key=lambda v: (str(v.path), v.line, v.col)):
        print(violation.format())

    if all_violations:
        counts = Counter(v.code for v in all_violations)
        most_common, _ = counts.most_common(1)[0]
        print(f"\n💡 Tip: For more information and examples, run 'ml-lints --explain {most_common}'")

    sys.exit(1 if all_violations else 0)


def _explain_rule(code: str) -> None:
    """Print rationale and examples for a specific rule code."""
    code = code.upper()
    rules = {cls.code: cls for cls in all_rules()}
    if code not in rules:
        print(f"Error: Unknown rule code '{code}'", file=sys.stderr)
        sys.exit(1)

    cls = rules[RuleCode(code)]
    docstring = inspect.getdoc(cls) or "No rationale provided."

    print(f"{cls.code}: {cls.summary}")
    print("=" * (len(cls.code) + len(cls.summary) + 2))
    print(f"\nSuggestion: {cls.suggestion}")
    print(f"Rationale:\n{docstring}")

    try:
        if cls.bad_example:
            print("\nBad Example:")
            print("-" * 12)
            print(textwrap.dedent(cls.bad_example).strip())
    except AttributeError:
        print(f"\nError: Rule {cls.code} is missing mandatory 'bad_example' field.", file=sys.stderr)

    try:
        if cls.good_examples:
            header = "Good Example" if len(cls.good_examples) == 1 else "Good Examples"
            print(f"\n{header}:")
            print("-" * (len(header) + 1))
            for ex in cls.good_examples:
                print(textwrap.dedent(ex).strip())
                print()
    except AttributeError:
        print(f"Error: Rule {cls.code} is missing mandatory 'good_examples' field.", file=sys.stderr)


if __name__ == "__main__":
    main()
