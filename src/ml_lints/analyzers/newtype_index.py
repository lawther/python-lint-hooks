"""Cross-file index of NewType definitions and annotated symbols.

Built by a project-wide pre-pass before any per-file rule runs. Consumed by
ML108 and ML109 to determine whether a `T(x)` call is a redundant NewType
cast — those rules need to know:

* whether `T` is a NewType (and if so, its canonical base type),
* the static type of `x` when `x` is an attribute access into a class
  defined elsewhere in the project, or a call to a function defined
  elsewhere.

The index stays deliberately conservative. If a name cannot be resolved
through import chains, top-level definitions, or simple `Name`-form
annotations, the index returns `None` and the rule stays silent.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, NamedTuple, NewType

if TYPE_CHECKING:
    from collections.abc import Sequence

ModuleComponent = NewType("ModuleComponent", str)
"""Final dotted component of a module name, e.g. 'models' for `pkg.models`."""

_NO_CANDIDATES: tuple[str, ...] = ()


class BuiltinBase(Enum):
    """Canonical base type for a NewType after chain resolution."""

    STR = auto()
    INT = auto()
    FLOAT = auto()
    BOOL = auto()
    BYTES = auto()
    BYTEARRAY = auto()
    COMPLEX = auto()
    UNKNOWN = auto()


_BUILTIN_BASE_NAMES: dict[str, BuiltinBase] = {
    "str": BuiltinBase.STR,
    "int": BuiltinBase.INT,
    "float": BuiltinBase.FLOAT,
    "bool": BuiltinBase.BOOL,
    "bytes": BuiltinBase.BYTES,
    "bytearray": BuiltinBase.BYTEARRAY,
    "complex": BuiltinBase.COMPLEX,
}


@dataclass(frozen=True)
class NewTypeId:
    """Stable identity for a NewType across the project."""

    module: str  # canonical module key (typically absolute file path)
    name: str  # local name in the defining module


class ResolvedSymbol(NamedTuple):
    """A name resolved to the module that actually defines it.

    Returned by lookups that follow re-export chains: `module` is where `name` is
    ultimately defined, not necessarily the module the caller asked about.
    """

    module: str
    name: str


@dataclass(frozen=True)
class _ModuleInfo:
    """Everything ingested for a single module before finalisation."""

    path: str
    aliases: dict[str, tuple[str, str]] = field(default_factory=dict)
    """local_name → (origin_module_path or '<external>', original_name)"""

    newtype_base_expr: dict[str, ast.expr] = field(default_factory=dict)
    """local_name → the second-argument expression of NewType(...)"""

    class_field_annotations: dict[str, dict[str, ast.expr]] = field(default_factory=dict)
    """class_name → {field_name: annotation expression}"""

    function_returns: dict[str, ast.expr] = field(default_factory=dict)
    """top-level function name → return annotation expression"""


class _ModuleIngestor(ast.NodeVisitor):
    """Single-pass visitor that fills a _ModuleInfo from a parsed AST.

    Only module-level definitions are recorded. Nested NewTypes, classes, and
    functions are deliberately ignored — they are implementation details
    and cannot participate in cross-module resolution.

    "Module-level" means bound in the module namespace, not merely written at
    the outermost indent: `if`/`try` introduce no scope, so a conditional import
    binds a module-level name and is descended into.
    """

    def __init__(self, info: _ModuleInfo) -> None:
        self._info = info

    def visit_Module(self, node: ast.Module) -> None:
        for child in node.body:
            self._handle_top_level(child)

    def _handle_top_level(self, node: ast.stmt) -> None:
        if isinstance(node, ast.Import):
            self._record_plain_import(node)
        elif isinstance(node, ast.ImportFrom):
            self._record_from_import(node)
        elif isinstance(node, ast.Assign):
            self._maybe_record_newtype(node)
        elif isinstance(node, ast.ClassDef):
            self._record_class(node)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns is not None:
            self._info.function_returns[node.name] = node.returns
        elif isinstance(node, ast.If | ast.Try | ast.TryStar):
            self._handle_conditional(node)

    def _handle_conditional(self, node: ast.If | ast.Try | ast.TryStar) -> None:
        """Record definitions inside a conditional block, which bind module-level names.

        `if TYPE_CHECKING:` and `try: import x / except ImportError:` are the standard
        ways to write a conditional import, and neither introduces a scope — a NewType
        imported or defined inside one is a module-level name like any other. Skipping
        these blocks left the index blind to every file written in the TYPE_CHECKING
        idiom, which is most of them once a project adopts `from __future__ import
        annotations`.

        Every branch is walked, including the ones that would not run together: the index
        only needs to know which module a name comes from, and the alternatives of a
        conditional import are by construction the same name from equivalent sources.
        """
        branches: list[list[ast.stmt]] = [node.body, node.orelse]
        if isinstance(node, ast.Try | ast.TryStar):
            branches.extend(handler.body for handler in node.handlers)
            branches.append(node.finalbody)
        for branch in branches:
            for child in branch:
                self._handle_top_level(child)

    def _record_plain_import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            self._info.aliases[local] = ("<external>", alias.name)

    def _record_from_import(self, node: ast.ImportFrom) -> None:
        if node.module is None:
            return
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            self._info.aliases[local] = (node.module, alias.name)

    def _maybe_record_newtype(self, node: ast.Assign) -> None:
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            return
        value = node.value
        if not isinstance(value, ast.Call):
            return
        if not _call_is_newtype(value):
            return
        # NewType("Name", base) — we only care about the base expression.
        min_newtype_args = 2
        if len(value.args) < min_newtype_args:
            return
        target_name = node.targets[0].id
        self._info.newtype_base_expr[target_name] = value.args[1]

    def _record_class(self, node: ast.ClassDef) -> None:
        fields: dict[str, ast.expr] = {}
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                fields[stmt.target.id] = stmt.annotation
        if fields:
            self._info.class_field_annotations[node.name] = fields


def _path_component(path: str) -> ModuleComponent:
    """Final dotted component of the module `path` holds.

    A package's `__init__.py` is filed under the package's own name, so that
    `pkg.models` finds `<...>/models/__init__.py` alongside `<...>/models.py`.
    Filing it under '__init__' instead would put every package in the project into
    a single bucket that every lookup has to consult, which leaves the scan linear
    in project size for exactly the imports packages are used for.
    """
    trimmed = path.removesuffix("/__init__.py") if path.endswith("/__init__.py") else path.removesuffix(".py")
    return ModuleComponent(trimmed.rpartition("/")[2])


def _call_is_newtype(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "NewType"
    if isinstance(func, ast.Attribute):
        return func.attr == "NewType"
    return False


class NewTypeIndex:
    """Project-wide registry of NewType definitions and annotated symbols.

    Usage:

        index = NewTypeIndex()
        index.ingest(module_path, tree)
        ...
        index.finalise()
        # ... rules read from the finalised index ...
    """

    def __init__(self) -> None:
        self._modules: dict[str, _ModuleInfo] = {}
        self._paths_by_component: dict[ModuleComponent, list[str]] = {}
        self._newtype_bases: dict[NewTypeId, BuiltinBase] = {}
        self._finalised = False

    def candidates_for(self, dotted_name: str) -> Sequence[str]:
        """Ingested module paths that could be `dotted_name`, before the exact stem test.

        Every path that can satisfy either stem of a dotted name shares that name's
        final component: `pkg.models` can only be `<...>/models.py` or
        `<...>/models/__init__.py`, and both are filed under 'models'. So the
        candidate set is the handful of modules in the project that happen to carry
        the same name, and it does not grow with the size of the project.
        """
        component = ModuleComponent(dotted_name.rpartition(".")[2])
        return self._paths_by_component.get(component, _NO_CANDIDATES)

    def _resolve_origin_module(self, dotted_name: str) -> str | None:
        """Map a dotted import name (e.g. 'pkg.models') to an ingested module path.

        Returns the unique ingested module whose path ends with `<dotted>.py`
        or `<dotted>/__init__.py` (with dots translated to path separators), so
        that names re-exported from a package's `__init__.py` resolve as well as
        those imported from a plain module. Returns None when there is no match
        or when multiple candidates exist (ambiguous import).

        The candidates come from an index keyed on the module's final component
        rather than from a scan of every ingested module: this is called tens of
        times per file checked, so a scan made the cost of checking a project grow
        with the square of its file count.
        """
        base = dotted_name.replace(".", "/")
        stems = (base + ".py", base + "/__init__.py")
        # `path == stem` covers a relative path that is exactly the module; otherwise a
        # separator must precede it, so that `mydb/models/common.py` is not mistaken for
        # `db.models.common` just because it ends with those characters. Without the
        # boundary such a module looks like a second candidate, the import reads as
        # ambiguous, and the index resolves nothing at all.
        matches = [
            path
            for path in self.candidates_for(dotted_name)
            if any(path == stem or path.endswith("/" + stem) for stem in stems)
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def ingest(self, module_path: str, tree: ast.AST) -> None:
        """Record top-level definitions from one parsed module."""
        if self._finalised:
            msg = "Cannot ingest after finalise()"
            raise RuntimeError(msg)
        if not isinstance(tree, ast.Module):
            return
        info = _ModuleInfo(path=module_path)
        _ModuleIngestor(info).visit_Module(tree)
        self._modules[module_path] = info
        self._paths_by_component.setdefault(_path_component(module_path), []).append(module_path)

    def merge(self, other: NewTypeIndex) -> None:
        """Add every module `other` ingested, as though it had been ingested here.

        Lets the modules of one project be ingested in slices, in separate processes.
        """
        if self._finalised or other._finalised:
            msg = "Cannot merge after finalise()"
            raise RuntimeError(msg)
        self._modules.update(other._modules)
        for component, paths in other._paths_by_component.items():
            self._paths_by_component.setdefault(component, []).extend(paths)

    def finalise(self) -> None:
        """Resolve every NewType's base to a canonical BuiltinBase.

        Chains like `B = NewType("B", A)` where `A = NewType("A", str)` resolve
        through to STR. Unresolvable bases (custom classes, generics) become
        UNKNOWN so the rule simply skips them later.
        """
        if self._finalised:
            return
        for module_path, info in self._modules.items():
            for name in info.newtype_base_expr:
                identity = NewTypeId(module_path, name)
                self._newtype_bases[identity] = self._resolve_newtype_base(identity, set())
        self._finalised = True

    # ------------------------------------------------------------------
    # Lookup API consumed by rules
    # ------------------------------------------------------------------

    def resolve_local_name(self, module: str, name: str) -> NewTypeId | None:
        """Return the NewType identity for `name` as it appears in `module`.

        Handles three cases:
          * `name` is defined locally as a NewType in `module`.
          * `name` is imported — directly or via any number of re-exporting
            modules — from a tracked module that defines it as a NewType.
          * Anything else → None.
        """
        resolved = self._resolve_symbol(module, name, "newtype_base_expr")
        if resolved is None:
            return None
        defining_module, original_name = resolved
        return NewTypeId(defining_module, original_name)

    def get_class_field_annotation(self, class_module: str, class_name: str, field_name: str) -> ast.expr | None:
        """Return the raw annotation expression of `ClassName.field` defined in `class_module`."""
        info = self._modules.get(class_module)
        if info is None:
            return None
        fields = info.class_field_annotations.get(class_name)
        if fields is None:
            return None
        return fields.get(field_name)

    def get_function_return_annotation(self, module: str, function_name: str) -> ast.expr | None:
        """Return the raw return-annotation expression of `function_name` in `module`."""
        info = self._modules.get(module)
        if info is None:
            return None
        return info.function_returns.get(function_name)

    def find_class_module(self, calling_module: str, class_name: str) -> ResolvedSymbol | None:
        """Resolve `class_name` in `calling_module` to where it is actually defined.

        Handles `from x import Foo` and `from x import Foo as Bar` so the returned
        name is what the class is called in its defining module.
        """
        return self._resolve_symbol(calling_module, class_name, "class_field_annotations")

    def find_function_module(self, calling_module: str, function_name: str) -> ResolvedSymbol | None:
        """Resolve `function_name` in `calling_module` to where it is actually defined."""
        return self._resolve_symbol(calling_module, function_name, "function_returns")

    def canonical_base(self, identity: NewTypeId) -> BuiltinBase:
        return self._newtype_bases.get(identity, BuiltinBase.UNKNOWN)

    # ------------------------------------------------------------------
    # Internal resolution
    # ------------------------------------------------------------------

    def _resolve_newtype_base(self, identity: NewTypeId, visited: set[NewTypeId]) -> BuiltinBase:
        if identity in visited:
            return BuiltinBase.UNKNOWN
        visited.add(identity)
        info = self._modules.get(identity.module)
        expr = info.newtype_base_expr.get(identity.name) if info is not None else None
        if not isinstance(expr, ast.Name):
            # Non-trivial bases (subscripts, attributes, strings) are opaque to this index.
            return BuiltinBase.UNKNOWN
        if expr.id in _BUILTIN_BASE_NAMES:
            return _BUILTIN_BASE_NAMES[expr.id]
        next_id = self.resolve_local_name(identity.module, expr.id)
        if next_id is None:
            return BuiltinBase.UNKNOWN
        return self._resolve_newtype_base(next_id, visited)

    def _resolve_symbol(self, calling_module: str, name: str, attr: str) -> ResolvedSymbol | None:
        """Locate `name` (as it appears in `calling_module`) in some module's `attr` mapping.

        `attr` is the _ModuleInfo dict to consult: one of "newtype_base_expr",
        "class_field_annotations", or "function_returns".

        Follows the alias chain as far as it goes, so a name reached through one or
        more re-exporting modules resolves to the same identity as one imported
        straight from the module that defines it. The walk stops at the first module
        that defines the name, at an untracked or external origin, or on revisiting a
        (module, name) pair — circular re-exports terminate rather than spin.
        """
        current_module: str = calling_module
        current_name: str = name
        visited: set[tuple[str, str]] = set()
        while (current_module, current_name) not in visited:
            visited.add((current_module, current_name))
            info = self._modules.get(current_module)
            if info is None:
                return None
            if current_name in getattr(info, attr):
                return ResolvedSymbol(current_module, current_name)
            alias = info.aliases.get(current_name)
            if alias is None or alias[0] == "<external>":
                return None
            origin_dotted, original_name = alias
            origin_module = self._resolve_origin_module(origin_dotted)
            if origin_module is None:
                return None
            current_module = origin_module
            current_name = original_name
        return None
