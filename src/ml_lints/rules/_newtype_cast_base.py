"""Shared AST-hook scaffolding for ML108 and ML109.

Both rules share the same call-classification logic via NewTypeCastAnalyzer. This module
owns the hooks so the concrete rule files only have to say which CastKind they care about
and how to phrase the violation.

Filename is prefixed with `_` so the rule auto-discovery in
`ml_lints.rules.__init__` skips it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ml_lints.analyzers.newtype_casts import CastFinding, NewTypeCastAnalyzer
from ml_lints.rules import CheckContext, Rule

if TYPE_CHECKING:
    import ast


class NewTypeCastRuleBase(Rule):
    """Base class for rules that consume NewTypeCastAnalyzer."""

    def __init__(self, context: CheckContext) -> None:
        super().__init__(context)
        self._analyzer: NewTypeCastAnalyzer | None = None

    def enter_Module(self, node: ast.Module) -> None:
        index = self._context.project_index
        if index is not None:
            self._analyzer = NewTypeCastAnalyzer(str(self._context.path.resolve()), index, node)

    def enter_Call(self, node: ast.Call) -> None:
        if self._analyzer is None:
            return
        finding = self._analyzer.classify_call(node)
        if finding is None:
            return
        self._handle_finding(finding)

    def _handle_finding(self, finding: CastFinding) -> None:
        raise NotImplementedError
