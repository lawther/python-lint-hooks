"""Tests for the cross-file NewType index itself.

Rule-level behaviour lives in tests/rules/test_ml108.py and test_ml109.py; what is
tested here is the index's own resolution, which no single rule test can observe. Which
file an import refers to is tested in test_module_paths.py.
"""

from __future__ import annotations

import ast
import textwrap

import pytest

from ml_lints.analyzers.newtype_index import BuiltinBase, NewTypeId, NewTypeIndex


def _index_of(sources: dict[str, str]) -> NewTypeIndex:
    index = NewTypeIndex()
    for path, source in sources.items():
        index.ingest(path, ast.parse(source))
    index.finalise()
    return index


def test_name_matching_two_modules_resolves_to_nothing() -> None:
    # Two directories can both offer `shared.ids`, and app.py is equally near both, so the
    # index must not guess. Silence is the conservative answer, and the
    # narrowed candidate set must not quietly turn the ambiguity into a pick.
    definition = textwrap.dedent("""\
        from typing import NewType

        EventId = NewType("EventId", str)
    """)
    index = _index_of(
        {
            "/repo/one/shared/ids.py": definition,
            "/repo/two/shared/ids.py": definition,
            "/repo/app.py": "from shared.ids import EventId\n",
        }
    )
    assert index.resolve_local_name("/repo/app.py", "EventId") is None


def test_name_matching_exactly_one_module_resolves_through_the_import() -> None:
    index = _index_of(
        {
            "/repo/one/shared/ids.py": textwrap.dedent("""\
            from typing import NewType

            EventId = NewType("EventId", str)
        """),
            "/repo/app.py": "from shared.ids import EventId\n",
        }
    )
    resolved = index.resolve_local_name("/repo/app.py", "EventId")
    assert resolved is not None
    assert resolved.module == "/repo/one/shared/ids.py"
    assert resolved.name == "EventId"


def test_merged_indexes_match_one_built_whole() -> None:
    # The corpus sweep ingests slices of a project in separate processes. A chain that
    # crosses slices must still resolve, and a name that is ambiguous across slices must
    # still be ambiguous.
    sources = {
        "/p/base.py": 'from typing import NewType\nUserId = NewType("UserId", str)\n',
        "/p/api.py": "from base import UserId\n",
        "/p/a/dup.py": 'from typing import NewType\nThing = NewType("Thing", str)\n',
        "/p/b/dup.py": 'from typing import NewType\nThing = NewType("Thing", str)\n',
        "/p/user.py": "from api import UserId\nfrom dup import Thing\n",
    }
    merged = NewTypeIndex()
    for path, source in sources.items():
        part = NewTypeIndex()
        part.ingest(path, ast.parse(source))
        merged.merge(part)
    merged.finalise()

    user_id = NewTypeId("/p/base.py", "UserId")
    assert merged.resolve_local_name("/p/user.py", "UserId") == user_id
    assert merged.canonical_base(user_id) is BuiltinBase.STR
    assert merged.resolve_local_name("/p/user.py", "Thing") is None


def test_merge_after_finalise_raises() -> None:
    finalised = NewTypeIndex()
    finalised.finalise()
    with pytest.raises(RuntimeError, match="Cannot merge"):
        NewTypeIndex().merge(finalised)


def test_relative_imports_are_followed_through_a_package() -> None:
    # Without its dot, `.models` could be either models.py.
    index = _index_of(
        {
            "/p/pkg/models.py": 'from typing import NewType\nUserId = NewType("UserId", str)\n',
            "/p/pkg/__init__.py": "from .models import UserId\n",
            "/p/pkg/app.py": "from . import UserId\n",
            "/p/other/models.py": "",
        }
    )
    assert index.resolve_local_name("/p/pkg/app.py", "UserId") == NewTypeId("/p/pkg/models.py", "UserId")


def test_module_import_replaces_an_imported_symbol() -> None:
    index = _index_of(
        {
            "/p/ids.py": 'from typing import NewType\nUserId = NewType("UserId", str)\n',
            "/p/app.py": "from ids import UserId\nimport other as UserId\n",
        }
    )
    assert index.resolve_local_name("/p/app.py", "UserId") is None
