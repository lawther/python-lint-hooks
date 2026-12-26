"""Python name scoping: which scope a name belongs to, and everything bound to it there.

`build_scope_tree` walks one module and records every binding of every name against the
scope that owns it, following Python's own rules: a name bound anywhere in a function is
local to all of it, class bodies are invisible to the functions inside them, and `global` /
`nonlocal` send a binding elsewhere. It knows nothing about types; a consumer decides what
each `Binding` means.

A `for` body is recorded as a scope too, although Python has no such thing. Inside the body
the loop variable can only hold what the loop, or the body itself, bound to it, so two loops
that reuse one variable name for different types can still be told apart.
"""

from __future__ import annotations

import ast
import itertools
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, NamedTuple, NewType

if TYPE_CHECKING:
    from collections.abc import Iterator

VariableName = NewType("VariableName", str)

type FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


class ScopeKind(Enum):
    MODULE = auto()
    CLASS = auto()
    FUNCTION = auto()
    """A `def` or a `lambda`."""
    COMPREHENSION = auto()
    LOOP_BODY = auto()


@dataclass(frozen=True)
class Declared:
    """`name: annotation`, as a parameter or a statement."""

    annotation: ast.expr


@dataclass(frozen=True)
class DeclaredVarArgs:
    """`*name: annotation`, where the annotation describes each element."""

    annotation: ast.expr


@dataclass(frozen=True)
class Assigned:
    """`name = value`, with `value` evaluated in `scope`."""

    value: ast.expr
    scope: Scope


@dataclass(frozen=True)
class ElementOf:
    """`for name in iterable`, with `iterable` evaluated in `scope`."""

    iterable: ast.expr
    scope: Scope


@dataclass(frozen=True)
class Opaque:
    """A binding that says nothing about the value: an import, `with ... as`, unpacking."""


type Binding = Declared | DeclaredVarArgs | Assigned | ElementOf | Opaque

_OPAQUE = Opaque()


class _NamedBinding(NamedTuple):
    name: VariableName
    binding: Binding


@dataclass(frozen=True, eq=False)
class Scope:
    """One scope and the names bound in it. Compared by identity.

    Its collections fill up as the tree is built, and are only read after that.
    """

    kind: ScopeKind
    ancestors: tuple[Scope, ...] = ()
    """Enclosing scopes, innermost first."""
    functions: tuple[FunctionNode, ...] = ()
    """The `def` statements this scope sits in, innermost first."""
    bindings: dict[VariableName, list[Binding]] = field(default_factory=dict)
    global_names: set[VariableName] = field(default_factory=set)
    nonlocal_names: set[VariableName] = field(default_factory=set)
    rebound_by_inner_functions: set[VariableName] = field(default_factory=set)
    """Names some function assigns through `global` or `nonlocal`, at a time we cannot know."""

    def add(self, name: VariableName, binding: Binding) -> None:
        self.bindings.setdefault(name, []).append(binding)

    def owner(self) -> Scope:
        """The real Python scope this is part of: itself, unless it is a loop body."""
        return next(scope for scope in (self, *self.ancestors) if scope.kind is not ScopeKind.LOOP_BODY)

    def scopes_binding(self, name: VariableName) -> Iterator[Scope]:
        """Yield the scopes that bind `name` as read from here, nearest first."""
        left_owner = False
        left_function = False
        for scope in (self, *self.ancestors):
            if scope.kind is ScopeKind.LOOP_BODY:
                # A function defined in a loop can run after the loop variable has moved on.
                hidden = left_function or name in scope.owner().rebound_by_inner_functions
            else:
                hidden = left_owner and scope.kind is ScopeKind.CLASS
                left_owner = True
                left_function = left_function or scope.kind is ScopeKind.FUNCTION
            if name in scope.global_names:
                module = scope.ancestors[-1]
                if name in module.bindings:
                    yield module
                return
            if not hidden and name in scope.bindings:
                yield scope


@dataclass(frozen=True)
class ScopeTree:
    """The scope each call in a module is evaluated in."""

    scope_of_call: dict[ast.Call, Scope]


class _RemoteBinding(NamedTuple):
    """A binding made through `nonlocal`, held until every scope's names are known."""

    source: Scope
    name: VariableName
    binding: Binding


def _unpacked(target: ast.expr, binding: Binding) -> Iterator[_NamedBinding]:
    """Yield what binding `target` as a whole does to each name in it."""
    if isinstance(target, ast.Name):
        yield _NamedBinding(VariableName(target.id), binding)
        return
    for node in ast.walk(target):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            yield _NamedBinding(VariableName(node.id), _OPAQUE)


def _assigned(target: ast.expr, value: ast.expr, scope: Scope) -> Iterator[_NamedBinding]:
    """Yield the bindings of `target = value`, pairing up `a, b = x, y` element by element."""
    if (
        isinstance(target, ast.Tuple | ast.List)
        and isinstance(value, ast.Tuple | ast.List)
        and len(target.elts) == len(value.elts)
        and not any(isinstance(element, ast.Starred) for element in (*target.elts, *value.elts))
    ):
        for inner_target, inner_value in zip(target.elts, value.elts, strict=True):
            yield from _assigned(inner_target, inner_value, scope)
        return
    yield from _unpacked(target, Assigned(value, scope))


class _ScopeBuilder(ast.NodeVisitor):
    """Visits each expression in the scope Python evaluates it in."""

    def __init__(self) -> None:
        self._module = Scope(ScopeKind.MODULE)
        self._scope = self._module
        self._remote: list[_RemoteBinding] = []
        self.scope_of_call: dict[ast.Call, Scope] = {}

    # ------------------------------------------------------------------
    # Scope bookkeeping
    # ------------------------------------------------------------------

    def _inner_scope(self, kind: ScopeKind, *defs: FunctionNode) -> Scope:
        return Scope(
            kind,
            ancestors=(self._scope, *self._scope.ancestors),
            functions=(*defs, *self._scope.functions),
        )

    def _visit_in(self, scope: Scope, *nodes: ast.AST) -> None:
        outer = self._scope
        self._scope = scope
        self._visit_all(*nodes)
        self._scope = outer

    def _visit_all(self, *nodes: ast.AST) -> None:
        for node in nodes:
            self.visit(node)

    def _bind(self, name: VariableName, binding: Binding) -> None:
        """Bind `name` where a statement or walrus in the current scope would."""
        for scope in (self._scope, *self._scope.ancestors):
            if scope.kind is ScopeKind.COMPREHENSION:
                continue
            if scope.kind is ScopeKind.LOOP_BODY:
                if name in scope.bindings:
                    scope.add(name, binding)
                continue
            if name in scope.global_names:
                self._module.add(name, binding)
                self._module.rebound_by_inner_functions.add(name)
            elif name in scope.nonlocal_names:
                self._remote.append(_RemoteBinding(scope, name, binding))
            else:
                scope.add(name, binding)
            return

    def _bind_all(self, bindings: Iterator[_NamedBinding]) -> None:
        for name, binding in bindings:
            self._bind(name, binding)

    def settle_remote_bindings(self) -> None:
        """Deliver `nonlocal` bindings, which may precede the binding they refer to."""
        for source, name, binding in self._remote:
            for scope in source.ancestors:
                if scope.kind is ScopeKind.FUNCTION and name in scope.bindings:
                    scope.add(name, binding)
                    scope.rebound_by_inner_functions.add(name)
                    break

    # ------------------------------------------------------------------
    # Nodes that open a scope
    # ------------------------------------------------------------------

    def _visit_function(self, node: FunctionNode) -> None:
        self._bind(VariableName(node.name), _OPAQUE)
        self._visit_all(*node.decorator_list, node.args)
        if node.returns is not None:
            self.visit(node.returns)
        scope = self._inner_scope(ScopeKind.FUNCTION, node)
        self._bind_parameters(node.args, scope)
        self._visit_in(scope, *node.type_params, *node.body)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)
        scope = self._inner_scope(ScopeKind.FUNCTION)
        self._bind_parameters(node.args, scope)
        self._visit_in(scope, node.body)

    @staticmethod
    def _bind_parameters(args: ast.arguments, scope: Scope) -> None:
        for arg in itertools.chain(args.posonlyargs, args.args, args.kwonlyargs):
            scope.add(VariableName(arg.arg), _OPAQUE if arg.annotation is None else Declared(arg.annotation))
        if args.vararg is not None:
            annotation = args.vararg.annotation
            scope.add(VariableName(args.vararg.arg), _OPAQUE if annotation is None else DeclaredVarArgs(annotation))
        if args.kwarg is not None:
            scope.add(VariableName(args.kwarg.arg), _OPAQUE)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind(VariableName(node.name), _OPAQUE)
        self._visit_all(*node.decorator_list, *node.bases, *node.keywords)
        self._visit_in(self._inner_scope(ScopeKind.CLASS), *node.type_params, *node.body)

    def _visit_comprehension(self, generators: list[ast.comprehension], *results: ast.expr) -> None:
        scope = self._inner_scope(ScopeKind.COMPREHENSION)
        # Python evaluates the first iterable outside the comprehension, the rest inside it.
        iterable_scope = self._scope
        for generator in generators:
            self._visit_in(iterable_scope, generator.iter)
            for name, binding in _unpacked(generator.target, ElementOf(generator.iter, iterable_scope)):
                scope.add(name, binding)
            iterable_scope = scope
        for generator in generators:
            self._visit_in(scope, generator.target, *generator.ifs)
        self._visit_in(scope, *results)

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, node.elt)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, node.elt)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, node.elt)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        # Unpacking (`{**d for d in dicts}`) leaves one of the two sides empty.
        self._visit_comprehension(node.generators, *(part for part in (node.key, node.value) if part is not None))

    def _visit_for(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        owner = self._scope.owner()
        elsewhere = owner.global_names | owner.nonlocal_names
        body = self._inner_scope(ScopeKind.LOOP_BODY)
        for name, binding in _unpacked(node.target, ElementOf(node.iter, self._scope)):
            self._bind(name, binding)
            if name not in elsewhere:
                body.add(name, binding)
        self._visit_in(body, node.target, *node.body)
        self._visit_all(*node.orelse)

    def visit_For(self, node: ast.For) -> None:
        self._visit_for(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_for(node)

    # ------------------------------------------------------------------
    # Nodes that bind a name
    # ------------------------------------------------------------------

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._bind_all(_assigned(target, node.value, self._scope))
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._bind_all(_unpacked(node.target, Declared(node.annotation)))
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._bind_all(_unpacked(node.target, Assigned(node.value, self._scope)))
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._bind_all(_unpacked(node.target, _OPAQUE))
        self.generic_visit(node)

    def visit_withitem(self, node: ast.withitem) -> None:
        if node.optional_vars is not None:
            self._bind_all(_unpacked(node.optional_vars, _OPAQUE))
        self.generic_visit(node)

    def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
        self._bind_all(_unpacked(node.name, _OPAQUE))
        self.generic_visit(node)

    def visit_alias(self, node: ast.alias) -> None:
        self._bind(VariableName(node.asname or node.name.split(".")[0]), _OPAQUE)

    def _bind_optional_name(self, name: str | None) -> None:
        if name is not None:
            self._bind(VariableName(name), _OPAQUE)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        self._bind_optional_name(node.name)
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        self._bind_optional_name(node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        self._bind_optional_name(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        self._bind_optional_name(node.rest)
        self.generic_visit(node)

    def visit_TypeVar(self, node: ast.TypeVar) -> None:
        self._bind(VariableName(node.name), _OPAQUE)
        self.generic_visit(node)

    def visit_ParamSpec(self, node: ast.ParamSpec) -> None:
        self._bind(VariableName(node.name), _OPAQUE)
        self.generic_visit(node)

    def visit_TypeVarTuple(self, node: ast.TypeVarTuple) -> None:
        self._bind(VariableName(node.name), _OPAQUE)
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        # At module level `global` changes nothing.
        owner = self._scope.owner()
        if owner is not self._module:
            owner.global_names.update(VariableName(name) for name in node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self._scope.owner().nonlocal_names.update(VariableName(name) for name in node.names)

    # ------------------------------------------------------------------
    # What the tree is for
    # ------------------------------------------------------------------

    def visit_Call(self, node: ast.Call) -> None:
        self.scope_of_call[node] = self._scope
        self.generic_visit(node)


def build_scope_tree(module: ast.Module) -> ScopeTree:
    """Record every scope and binding in `module`."""
    builder = _ScopeBuilder()
    builder.visit(module)
    builder.settle_remote_bindings()
    return ScopeTree(builder.scope_of_call)
