"""Which file an import refers to, judged from file paths alone.

The linter never runs the code it checks, so it cannot ask Python where a module lives.
`ModulePaths` applies Python's own import rules as far as paths allow. When they leave the
answer open it gives none, because a wrong file is worse than no file: the rules built on
this would then reason about someone else's definitions.
"""

from __future__ import annotations

import itertools
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, NewType

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

ModuleComponent = NewType("ModuleComponent", str)
"""Final dotted component of a module name, e.g. 'models' for `pkg.models`."""

Directory = NewType("Directory", str)

_NO_CANDIDATES: tuple[str, ...] = ()

_PACKAGE_FILE = "/__init__.py"
_INSTALL_DIR_NAMES = frozenset({"site-packages", "dist-packages"})


@dataclass(frozen=True)
class ImportedModule:
    """The module part of a `from ... import` statement."""

    dotted_name: str
    """Empty for `from . import x`."""

    level: int
    """How many leading dots the import has; 0 for an absolute import."""


class _Candidate(NamedTuple):
    path: str
    root: Directory
    """The directory that would have to be on `sys.path` for the import to find `path`."""


class _Distance(NamedTuple):
    """How far a directory is from a file. Fewer steps up always wins."""

    up: int
    down: int


def _component(path: str) -> ModuleComponent:
    """Final dotted component of the module `path` holds.

    A package's `__init__.py` is filed under the package's own name, so that
    `pkg.models` finds `<...>/models/__init__.py` alongside `<...>/models.py`.
    Filing it under '__init__' instead would put every package in the project into
    a single bucket that every lookup has to consult, which leaves the scan linear
    in project size for exactly the imports packages are used for.
    """
    trimmed = path.removesuffix(_PACKAGE_FILE) if path.endswith(_PACKAGE_FILE) else path.removesuffix(".py")
    return ModuleComponent(trimmed.rpartition("/")[2])


def _install_dir(path: str) -> Directory | None:
    """The innermost site-packages directory holding `path`, if it is installed."""
    parts = path.split("/")
    for position in range(len(parts) - 1, -1, -1):
        if parts[position] in _INSTALL_DIR_NAMES:
            return Directory("/".join(parts[: position + 1]))
    return None


def _distance(importer: str, directory: Directory) -> _Distance:
    start = importer.split("/")[:-1]
    end = directory.split("/") if directory else []
    shared = sum(1 for _ in itertools.takewhile(lambda pair: pair[0] == pair[1], zip(start, end, strict=False)))
    return _Distance(up=len(start) - shared, down=len(end) - shared)


def _nearest(importer: str, candidates: Iterable[_Candidate]) -> str | None:
    """The candidate whose root is nearest `importer`, or None if two roots are equally near."""
    by_root: dict[Directory, str] = {}
    for path, root in candidates:
        # Python prefers a package to a module of the same name beside it.
        if root not in by_root or path.endswith(_PACKAGE_FILE):
            by_root[root] = path
    ranked = sorted(by_root, key=lambda root: _distance(importer, root))
    if not ranked:
        return None
    nearest = ranked[0]
    if len(ranked) > 1 and _distance(importer, ranked[1]) == _distance(importer, nearest):
        return None
    return by_root[nearest]


class ModulePaths:
    """The files of a project, looked up by the imports that refer to them."""

    def __init__(self) -> None:
        self._paths: set[str] = set()
        self._by_component: dict[ModuleComponent, list[str]] = {}

    def add(self, path: str) -> None:
        if path not in self._paths:
            self._paths.add(path)
            self._by_component.setdefault(_component(path), []).append(path)

    def merge(self, other: ModulePaths) -> None:
        for path in other._paths:
            self.add(path)

    def candidates_for(self, dotted_name: str) -> Sequence[str]:
        """Paths that could be `dotted_name`, before the rest of the name is checked.

        Every path that can satisfy a dotted name shares that name's final component:
        `pkg.models` can only be `<...>/models.py` or `<...>/models/__init__.py`, and both
        are filed under 'models'. Imports are resolved tens of times per file checked, so
        looking at every path instead would make the cost of checking a project grow with
        the square of its size.
        """
        component = ModuleComponent(dotted_name.rpartition(".")[2])
        return self._by_component.get(component, _NO_CANDIDATES)

    def resolve(self, importer: str, imported: ImportedModule) -> str | None:
        """The file `imported` refers to when `importer` imports it, or None if unknown."""
        if imported.level:
            return self._resolve_relative(importer, imported)
        if imported.dotted_name.partition(".")[0] in sys.stdlib_module_names:
            return None
        return self._resolve_absolute(importer, imported.dotted_name)

    def _resolve_relative(self, importer: str, imported: ImportedModule) -> str | None:
        # One dot is the importing file's own directory, and each further dot is one up.
        directories = importer.split("/")[: -imported.level]
        target = "/".join([*directories, *filter(None, imported.dotted_name.split("."))])
        for path in (target + _PACKAGE_FILE, target + ".py"):
            if path in self._paths:
                return path
        return None

    def _resolve_absolute(self, importer: str, dotted_name: str) -> str | None:
        """Search the kinds of place an absolute import can come from, likeliest first."""
        importer_install = _install_dir(importer)
        source_roots: list[_Candidate] = []
        installed: list[_Candidate] = []
        package_roots: list[_Candidate] = []
        for candidate in self._matches(dotted_name):
            install = _install_dir(candidate.path)
            if candidate.path == importer:
                continue
            if importer_install is not None:
                # Installed code cannot import the project, or another environment.
                if candidate.root == importer_install:
                    installed.append(candidate)
            elif install is not None:
                # Deeper files belong to a package, and are only importable through it.
                if candidate.root == install:
                    installed.append(candidate)
            elif self._is_package(candidate.root):
                package_roots.append(candidate)
            else:
                source_roots.append(candidate)
        for group in (source_roots, installed, package_roots):
            if group:
                return _nearest(importer, group)
        return None

    def _matches(self, dotted_name: str) -> Iterable[_Candidate]:
        base = dotted_name.replace(".", "/")
        for path in self.candidates_for(dotted_name):
            stem = base + (_PACKAGE_FILE if path.endswith(_PACKAGE_FILE) else ".py")
            # The separator matters: `mydb/models.py` ends with the characters of
            # `db/models.py` without being that module.
            if path == stem:
                yield _Candidate(path, Directory(""))
            elif path.endswith("/" + stem):
                yield _Candidate(path, Directory(path[: -len(stem) - 1]))

    def _is_package(self, directory: Directory) -> bool:
        return directory + _PACKAGE_FILE in self._paths
