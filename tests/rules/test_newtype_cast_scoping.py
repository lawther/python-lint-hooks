"""Tests for how ML108 and ML109 decide which variable a name refers to, and its type.

Every module here shares `_HEADER`, whose module-level `name` is a PackageName. A local
that also happens to be called `name` must never inherit that type.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

import pytest

from ml_lints.violation import RuleCode
from tests.conftest import check, codes

if TYPE_CHECKING:
    from pathlib import Path

_HEADER = """\
from typing import NamedTuple, NewType

PackageName = NewType("PackageName", str)
Other = NewType("Other", str)

class Locked(NamedTuple):
    pkg: PackageName

def make() -> PackageName: ...

name: PackageName = PackageName("x")

"""

_CAST_RULES = frozenset({RuleCode.ML108, RuleCode.ML109})


def _cast_codes(body: str, tmp_path: Path) -> list[RuleCode]:
    violations = check(_HEADER + textwrap.dedent(body), tmp_path)
    return [code for code in codes(violations) if code in _CAST_RULES]


@pytest.mark.parametrize("constructor", ["PackageName", "Other"])
@pytest.mark.parametrize(
    "body",
    [
        pytest.param("def f(name: str):\n    CAST(name)", id="str-parameter"),
        pytest.param("def f(name):\n    CAST(name)", id="bare-parameter"),
        pytest.param("def f(*name):\n    CAST(name)", id="varargs"),
        pytest.param("def f(**name):\n    CAST(name)", id="kwargs"),
        pytest.param("f = lambda name: CAST(name)", id="lambda"),
        pytest.param("def f(raw):\n    name = raw\n    CAST(name)", id="assignment"),
        pytest.param("def f(raw):\n    name: str = raw\n    CAST(name)", id="annotated-assignment"),
        pytest.param("def f(raw):\n    name, _ = raw\n    CAST(name)", id="unpacking"),
        pytest.param("def f(raw):\n    if name := raw:\n        CAST(name)", id="walrus"),
        pytest.param("def f(raw):\n    [name := r for r in raw]\n    CAST(name)", id="walrus-in-comprehension"),
        pytest.param("def f(raw):\n    for name in raw:\n        CAST(name)", id="for"),
        pytest.param("def f(raw):\n    for name, _ in raw:\n        CAST(name)", id="for-unpacking"),
        pytest.param("async def f(raw):\n    async for name in raw:\n        CAST(name)", id="async-for"),
        pytest.param("def f(raw):\n    return [CAST(name) for name in raw]", id="list-comprehension"),
        pytest.param("def f(raw):\n    return {CAST(name) for name, _ in raw}", id="set-comprehension"),
        pytest.param("def f(raw):\n    return {CAST(name): 1 for name in raw}", id="dict-comprehension"),
        pytest.param("def f(raw):\n    with raw as name:\n        CAST(name)", id="with"),
        pytest.param("def f():\n    from os import name\n    CAST(name)", id="import"),
        pytest.param("def f():\n    try: ...\n    except OSError as name:\n        CAST(name)", id="except"),
        pytest.param("def f(raw):\n    match raw:\n        case name:\n            CAST(name)", id="match-as"),
        pytest.param("def f(raw):\n    match raw:\n        case [*name]:\n            CAST(name)", id="match-star"),
        pytest.param("def f(raw):\n    match raw:\n        case {**name}:\n            CAST(name)", id="match-rest"),
        pytest.param("def f():\n    def name(): ...\n    CAST(name)", id="nested-function"),
        pytest.param("def f():\n    class name: ...\n    CAST(name)", id="nested-class"),
        # The closure reads f's `name`, not the module's.
        pytest.param("def f(name: str):\n    def g():\n        CAST(name)", id="closure"),
        # Python decides a name is local from the whole function, not just the lines above.
        pytest.param("def f(raw):\n    while raw:\n        CAST(name)\n        name = raw", id="bound-later"),
    ],
)
def test_local_binding_hides_outer_variable(body: str, constructor: str, tmp_path: Path) -> None:
    # `PackageName` would misfire as ML108 and `Other` as ML109.
    assert _cast_codes(body.replace("CAST", constructor), tmp_path) == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("def f():\n    PackageName(name)", id="outer-variable"),
        pytest.param("def f():\n    global name\n    PackageName(name)", id="global"),
        pytest.param("def f():\n    copy = name\n    PackageName(copy)", id="copied"),
        pytest.param("def f(raw):\n    x = PackageName(raw)\n    PackageName(x)", id="constructed"),
        pytest.param("def f():\n    x = make()\n    PackageName(x)", id="returned"),
        pytest.param("def f(raw):\n    item = Locked(raw)\n    PackageName(item.pkg)", id="instance-attribute"),
        pytest.param("def f(raw):\n    if x := PackageName(raw):\n        PackageName(x)", id="walrus"),
        pytest.param("def f(raw):\n    PackageName(x := PackageName(raw))", id="walrus-argument"),
        pytest.param("def f(raw):\n    x, y = PackageName(raw), raw\n    PackageName(x)", id="paired-unpacking"),
        pytest.param("def f(a):\n    x = name if a else make()\n    PackageName(x)", id="conditional-expression"),
        pytest.param(
            "def f(a):\n    if a:\n        x = name\n    else:\n        x = make()\n    PackageName(x)",
            id="branches-agree",
        ),
        pytest.param("def f(*names: PackageName):\n    for x in names:\n        PackageName(x)", id="varargs-element"),
        # A type checker rejects `x = raw` here, so the declaration still describes x.
        pytest.param("def f(x: PackageName, raw):\n    x = raw\n    PackageName(x)", id="declaration-wins"),
        # Both loops bind x, but inside the first it can only be a PackageName.
        pytest.param(
            "def f(names: list[PackageName], raws: list[str]):\n"
            "    for x in names:\n        PackageName(x)\n"
            "    for x in raws:\n        PackageName(x)",
            id="loops-reusing-a-variable",
        ),
        # Functions do not see the class body they are written in.
        pytest.param(
            "class C:\n    name: str = 'c'\n    def f(self):\n        PackageName(name)", id="class-body-invisible"
        ),
        # A default is evaluated outside the function, before the parameter exists.
        pytest.param("def f(name: str = PackageName(name)): ...", id="parameter-default"),
        # As is the first iterable of a comprehension.
        pytest.param("def f():\n    return [name for name in PackageName(name)]", id="comprehension-iterable"),
        pytest.param("class C:\n    x = make()\n    y = PackageName(x)", id="class-body-variable"),
    ],
)
def test_noop_cast_flagged_when_all_bindings_agree(body: str, tmp_path: Path) -> None:
    assert _cast_codes(body, tmp_path) == ["ML108"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "def f(a, raw):\n    if a:\n        x = name\n    else:\n        x = raw\n    PackageName(x)",
            id="branches-disagree",
        ),
        pytest.param("def f(a, raw):\n    x = name if a else raw\n    PackageName(x)", id="conditional-expression"),
        pytest.param("def f(raw):\n    x = name\n    x += raw\n    PackageName(x)", id="augmented-assignment"),
        pytest.param("def f(raw):\n    x = raw\n    x = PackageName(x)", id="cast-of-previous-value"),
        # Resolving a needs b, which needs a: this must end, and end up unknown.
        pytest.param("def f():\n    a = b\n    b = a\n    PackageName(a)", id="cyclic-assignments"),
        # g may run between the assignment and the cast.
        pytest.param(
            "def f(raw):\n    x = name\n    def g():\n        nonlocal x\n        x = raw\n    PackageName(x)",
            id="nonlocal-rebinding",
        ),
        # The lambda runs after the second loop has replaced x.
        pytest.param(
            "def f(names: list[PackageName], raws):\n"
            "    for x in names:\n        later = lambda: PackageName(x)\n"
            "    for x in raws: ...",
            id="closure-outlives-loop",
        ),
        pytest.param(
            "def f(names: list[PackageName], raw):\n    for x in names:\n        x = raw\n        PackageName(x)",
            id="rebound-in-loop-body",
        ),
        # On the right-hand side `label` is still the module's variable, a plain str.
        pytest.param("label = 'x'\nclass C:\n    label = PackageName(label)", id="class-body-reads-outer"),
        # The local functions replace the module-level symbols of the same name.
        pytest.param("def f(make):\n    PackageName(make())", id="shadowed-function"),
        pytest.param("def f(PackageName):\n    PackageName(name)", id="shadowed-newtype"),
    ],
)
def test_silent_when_bindings_disagree_or_are_unknown(body: str, tmp_path: Path) -> None:
    assert _cast_codes(body, tmp_path) == []


def test_global_rebinding_counts_against_the_module_variable(tmp_path: Path) -> None:
    body = """\
        current = make()

        def replace(raw):
            global current
            current = raw

        def f():
            PackageName(current)
    """
    assert _cast_codes(body, tmp_path) == []
