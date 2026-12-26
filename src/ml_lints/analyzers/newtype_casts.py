"""Shared analyzer for NewType cast hygiene rules (ML108, ML109).

Tracks the static type of names visible at a call site and decides whether
`T(x)` is a redundant cast. The analyzer is intentionally conservative:
when the static type of the argument cannot be resolved, the call is left
alone and the consuming rule emits no violation.

A cast is also exempt when it *is* a function's declared conversion —
`def f(x: U) -> T: return T(x)`. See `_is_designated_converter_return`.

A name's type is the one type that every binding of it in its scope agrees on. A value read
from a name came from one of those bindings, so agreement is enough and neither statement
order nor branches need modelling. When a binding cannot be resolved, or two disagree, the
type is unknown -- and the name still hides any outer variable it shares a name with.
"""

from __future__ import annotations

import ast
import itertools
from dataclasses import dataclass
from enum import Enum, auto
from functools import cached_property
from typing import TYPE_CHECKING

from ml_lints.analyzers.newtype_index import BuiltinBase
from ml_lints.analyzers.scopes import (
    Assigned,
    Binding,
    Declared,
    DeclaredVarArgs,
    ElementOf,
    Opaque,
    Scope,
    ScopeKind,
    VariableName,
    build_scope_tree,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from ml_lints.analyzers.newtype_index import NewTypeId, NewTypeIndex, ResolvedSymbol


_WIDENING_BUILTINS = frozenset({"str", "int", "float", "bool", "bytes", "bytearray", "complex"})

# Containers whose generic single parameter is the iteration element.
_SINGLE_PARAM_ITERABLES = frozenset(
    {
        "list",
        "List",
        "set",
        "Set",
        "frozenset",
        "FrozenSet",
        "Iterable",
        "Iterator",
        "AsyncIterable",
        "AsyncIterator",
        "Sequence",
        "MutableSequence",
        "Collection",
        "Reversible",
        "Container",
    },
)

# Containers whose first generic parameter is the iteration element (mappings).
_MAPPING_ITERABLES = frozenset({"dict", "Dict", "Mapping", "MutableMapping"})

# Containers requiring tuple[T, ...] form (homogeneous variadic tuple).
_TUPLE_NAMES = frozenset({"tuple", "Tuple"})


def _extract_homogeneous_tuple_element(slice_expr: ast.expr) -> ast.expr | None:
    """Return T from a `tuple[T, ...]` slice expression; None for fixed-arity tuples."""
    min_homogeneous_tuple_arity = 2
    if not isinstance(slice_expr, ast.Tuple) or len(slice_expr.elts) != min_homogeneous_tuple_arity:
        return None
    second = slice_expr.elts[1]
    if isinstance(second, ast.Constant) and second.value is Ellipsis:
        return slice_expr.elts[0]
    return None


def _direct_return_call_ids(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[int]:
    """Collect `id()` of each Call returned directly by `node`, ignoring nested functions."""
    found: set[int] = set()
    stack: list[ast.AST] = list(node.body)
    while stack:
        current = stack.pop()
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            continue
        if isinstance(current, ast.Return) and isinstance(current.value, ast.Call):
            found.add(id(current.value))
        stack.extend(ast.iter_child_nodes(current))
    return frozenset(found)


def _parameter_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    args = node.args
    names = {arg.arg for arg in itertools.chain(args.posonlyargs, args.args, args.kwonlyargs)}
    return frozenset(names)


class CastKind(Enum):
    """How a `T(x)` call relates to the static type of its argument."""

    SELF = auto()  # T(x) where x is statically of type T (no-op)
    CROSS_SAME_BASE = auto()  # T(x) where x is statically of type U, U != T, same base


@dataclass(frozen=True)
class CastFinding:
    """Result of classifying a `T(x)` call."""

    kind: CastKind
    constructor: NewTypeId
    arg_newtype: NewTypeId
    line: int
    col: int


@dataclass(frozen=True)
class ResolvedType:
    """A name's statically-known type, resolved in the namespace it was bound under.

    Exactly one of the four fields is populated when the resolution succeeded;
    the all-None instance represents an unresolved type (which the analyzer
    treats as "we don't know — don't flag anything").
    """

    newtype: NewTypeId | None = None
    class_id: ResolvedSymbol | None = None
    iter_elem_newtype: NewTypeId | None = None
    iter_elem_class: ResolvedSymbol | None = None

    @property
    def is_empty(self) -> bool:
        return (
            self.newtype is None
            and self.class_id is None
            and self.iter_elem_newtype is None
            and self.iter_elem_class is None
        )


_EMPTY = ResolvedType()


def _agreed(types: Iterable[ResolvedType]) -> ResolvedType:
    """The type all of `types` share, or the unresolved type if they differ."""
    distinct = set(types)
    return distinct.pop() if len(distinct) == 1 else _EMPTY


class NewTypeCastAnalyzer:
    """Scope-aware classifier for NewType cast calls within a single file."""

    def __init__(self, module_path: str, index: NewTypeIndex, tree: ast.Module) -> None:
        self._module = module_path
        self._index = index
        self._tree = tree
        self._types: dict[Scope, dict[VariableName, ResolvedType]] = {}

    @cached_property
    def _scope_of_call(self) -> dict[ast.Call, Scope]:
        """Built on demand: most files never call a NewType."""
        return build_scope_tree(self._tree).scope_of_call

    # ------------------------------------------------------------------
    # Call classification
    # ------------------------------------------------------------------

    def classify_call(self, node: ast.Call) -> CastFinding | None:
        """Return a CastFinding if `node` is a redundant NewType cast.

        Returns None when:
          - the callee is not a known NewType,
          - the call uses keyword args or doesn't have exactly one positional arg,
          - the argument is a plain literal or an explicit widening call,
          - the argument's static type cannot be determined,
          - the constructor and argument NewTypes have different bases.
        """
        constructor = self._resolve_call_target(node)
        if constructor is None or node.keywords or len(node.args) != 1:
            return None
        scope = self._scope_of_call[node]
        arg = node.args[0]
        if self._is_literal(arg) or self._is_widening_call(arg):
            return None
        arg_identity = self._resolve_expression(arg, scope).newtype
        if arg_identity is None:
            return None

        if arg_identity == constructor:
            kind = CastKind.SELF
        else:
            ctor_base = self._index.canonical_base(constructor)
            arg_base = self._index.canonical_base(arg_identity)
            if ctor_base == BuiltinBase.UNKNOWN or ctor_base != arg_base:
                return None
            if self._is_designated_converter_return(node, constructor, scope):
                return None
            kind = CastKind.CROSS_SAME_BASE
        return CastFinding(kind, constructor, arg_identity, node.lineno, node.col_offset + 1)

    def _is_designated_converter_return(self, node: ast.Call, constructor: NewTypeId, scope: Scope) -> bool:
        """Is this cast the whole point of the function it sits in?

        True for `def f(x: U) -> T: return T(x)` — a function whose signature *is* the
        conversion, converting one of its own parameters into the NewType it declares it
        returns. Cross-casts are worth flagging because they are scattered and unexplained;
        a named converter is the deliberate opposite, and is what a project should be
        pushed towards when two NewTypes genuinely must stay distinct. Flagging it too
        would leave `# noqa` as the only way to express the intent.

        Deliberately narrow: the cast must be the function's direct return value, and its
        argument must be a parameter of that same function. A cast buried mid-body, or one
        converting something the function fetched from elsewhere, stays reportable.
        """
        if not scope.functions:
            return False
        function = scope.functions[0]
        if id(node) not in _direct_return_call_ids(function):
            return False
        arg = node.args[0]
        if not isinstance(arg, ast.Name) or arg.id not in _parameter_names(function):
            return False
        if function.returns is None:
            return False
        declared = self._resolve_in_module(self._module, function.returns)
        return declared.newtype == constructor

    # ------------------------------------------------------------------
    # Resolution: name → ResolvedType
    # ------------------------------------------------------------------

    def _lookup_name(self, name: VariableName, scope: Scope) -> ResolvedType:
        return self._first_known_type(name, scope.scopes_binding(name))

    def _first_known_type(self, name: VariableName, scopes: Iterator[Scope]) -> ResolvedType:
        for scope in scopes:
            resolved = self._type_in_scope(name, scope)
            match scope.kind:
                case ScopeKind.LOOP_BODY:
                    # The enclosing scope's answer holds in the loop too, and may rest on
                    # an annotation that the loop body does not repeat.
                    if not resolved.is_empty:
                        return resolved
                case ScopeKind.CLASS:
                    # Until a class body binds a name, reading it gives the outer variable.
                    outer = list(scopes)
                    if not outer:
                        return resolved
                    return _agreed([resolved, self._first_known_type(name, iter(outer))])
                case ScopeKind.MODULE | ScopeKind.FUNCTION | ScopeKind.COMPREHENSION:
                    return resolved
        return _EMPTY

    def _type_in_scope(self, name: VariableName, scope: Scope) -> ResolvedType:
        """The type every binding of `name` in `scope` agrees on."""
        types = self._types.setdefault(scope, {})
        if name not in types:
            # Bindings can refer to each other (`a = b; b = a`). A name met again while
            # it is being resolved counts as unknown, which ends the recursion.
            types[name] = _EMPTY
            types[name] = self._agreed_binding_type(scope.bindings[name])
        return types[name]

    def _agreed_binding_type(self, bindings: list[Binding]) -> ResolvedType:
        # A type checker holds every assignment to the declared type, so a declaration we
        # can resolve settles the matter whatever the other bindings look like.
        declared = {
            self._resolve_binding(binding) for binding in bindings if isinstance(binding, Declared | DeclaredVarArgs)
        }
        if declared - {_EMPTY}:
            return _agreed(declared)
        return _agreed(self._resolve_binding(binding) for binding in bindings)

    def _resolve_binding(self, binding: Binding) -> ResolvedType:
        match binding:
            case Declared(annotation):
                return self._resolve_in_module(self._module, annotation)
            case DeclaredVarArgs(annotation):
                return self._iterable_of(self._resolve_in_module(self._module, annotation))
            case Assigned(value, scope):
                return self._resolve_expression(value, scope)
            case ElementOf(iterable, scope):
                container = self._resolve_expression(iterable, scope)
                return ResolvedType(newtype=container.iter_elem_newtype, class_id=container.iter_elem_class)
            case Opaque():
                return _EMPTY

    @staticmethod
    def _iterable_of(element: ResolvedType) -> ResolvedType:
        return ResolvedType(iter_elem_newtype=element.newtype, iter_elem_class=element.class_id)

    # ------------------------------------------------------------------
    # Resolution: expression → ResolvedType
    # ------------------------------------------------------------------

    def _resolve_expression(self, expr: ast.expr, scope: Scope) -> ResolvedType:
        match expr:
            case ast.Name():
                return self._lookup_name(VariableName(expr.id), scope)
            case ast.Attribute():
                return self._resolve_attribute(expr, scope)
            case ast.Call():
                return self._resolve_call(expr, scope)
            case ast.NamedExpr():
                return self._resolve_expression(expr.value, scope)
            case ast.IfExp():
                return _agreed(self._resolve_expression(branch, scope) for branch in (expr.body, expr.orelse))
            case _:
                return _EMPTY

    def _resolve_attribute(self, node: ast.Attribute, scope: Scope) -> ResolvedType:
        owner = self._resolve_expression(node.value, scope)
        if owner.class_id is None:
            return _EMPTY
        class_module, class_name = owner.class_id
        annotation = self._index.get_class_field_annotation(class_module, class_name, node.attr)
        if annotation is None:
            return _EMPTY
        return self._resolve_in_module(class_module, annotation)

    def _resolve_call(self, node: ast.Call, scope: Scope) -> ResolvedType:
        """The type a call produces: a function's declared return, or an instance."""
        if not isinstance(node.func, ast.Name) or not self._reads_module_symbol(node.func, scope):
            return _EMPTY
        target = self._index.find_function_module(self._module, node.func.id)
        if target is None:
            return self._resolve_name_in_module(self._module, node.func.id)
        defining_module, original_name = target
        annotation = self._index.get_function_return_annotation(defining_module, original_name)
        if annotation is None:
            return _EMPTY
        return self._resolve_in_module(defining_module, annotation)

    @staticmethod
    def _reads_module_symbol(func: ast.expr, scope: Scope) -> bool:
        """Does `func` name something at module level, where the index can describe it?"""
        if not isinstance(func, ast.Name):
            return False
        owners = (found.owner() for found in scope.scopes_binding(VariableName(func.id)))
        return all(owner.kind is ScopeKind.MODULE for owner in itertools.islice(owners, 1))

    def _resolve_call_target(self, node: ast.Call) -> NewTypeId | None:
        if not isinstance(node.func, ast.Name):
            return None
        constructor = self._index.resolve_local_name(self._module, node.func.id)
        # The index is consulted first because it is cheap and rejects almost every call.
        if constructor is None or not self._reads_module_symbol(node.func, self._scope_of_call[node]):
            return None
        return constructor

    # ------------------------------------------------------------------
    # Resolution: annotation expression in some module's namespace
    # ------------------------------------------------------------------

    def _resolve_in_module(self, namespace_module: str, annotation: ast.expr) -> ResolvedType:
        """Resolve an annotation expression in the namespace of `namespace_module`.

        Recognises three forms:
          * a bare Name that is a project NewType,
          * a bare Name that is a project class,
          * a Subscript over a recognised iterable container whose element is one of
            the two above.
        """
        if isinstance(annotation, ast.Name):
            return self._resolve_name_in_module(namespace_module, annotation.id)
        if isinstance(annotation, ast.Subscript):
            element_annotation = self._extract_element_annotation(annotation)
            if element_annotation is None:
                return _EMPTY
            return self._iterable_of(self._resolve_in_module(namespace_module, element_annotation))
        return _EMPTY

    def _resolve_name_in_module(self, namespace_module: str, name: str) -> ResolvedType:
        newtype = self._index.resolve_local_name(namespace_module, name)
        if newtype is not None:
            return ResolvedType(newtype=newtype)
        class_id = self._index.find_class_module(namespace_module, name)
        if class_id is not None:
            return ResolvedType(class_id=class_id)
        return _EMPTY

    @staticmethod
    def _extract_element_annotation(annotation: ast.Subscript) -> ast.expr | None:
        if not isinstance(annotation.value, ast.Name):
            return None
        container = annotation.value.id
        slice_expr = annotation.slice
        if container in _SINGLE_PARAM_ITERABLES:
            return slice_expr
        if container in _MAPPING_ITERABLES:
            return slice_expr.elts[0] if isinstance(slice_expr, ast.Tuple) and slice_expr.elts else None
        if container in _TUPLE_NAMES:
            return _extract_homogeneous_tuple_element(slice_expr)
        return None

    @staticmethod
    def _is_literal(expr: ast.expr) -> bool:
        return isinstance(expr, ast.Constant)

    @staticmethod
    def _is_widening_call(expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        func = expr.func
        return isinstance(func, ast.Name) and func.id in _WIDENING_BUILTINS
