# Contributing a New Rule

This guide is the contract for adding lint rules to this project. It is written for human developers and AI agents alike. Follow it precisely.

## Quick start

```sh
just new-rule ML150
```

This creates two files pre-filled with the right structure:

- `src/ml_lints/rules/ml150.py` — the rule implementation
- `tests/rules/test_ml150.py` — the test file

Edit both, then run:

```sh
just precommit   # lint, type-check, tests, README update
```

---

## Rule code ranges

| Range | Category | Enum value |
|-------|----------|------------|
| ML000, ML001 | File-level integrity / encoding | `RuleCategory.FILE_INTEGRITY` |
| ML1xx | Return type / signature shape | `RuleCategory.RETURN_TYPES` |
| ML1xx | Parameter type shape | `RuleCategory.PARAMETER_TYPES` |
| ML1xx | Type hygiene (NewType casts) | `RuleCategory.TYPE_HYGIENE` |
| ML2xx | Class / dataclass shape | `RuleCategory.CLASS_SHAPE` |
| ML3xx | Scope violations | `RuleCategory.SCOPE` |
| ML4xx | Data trust / external data | `RuleCategory.DATA_TRUST` |
| ML5xx | Localisation / Spelling | `RuleCategory.LOCALISATION` |
| ML6xx | Testing pitfalls | `RuleCategory.TESTING` |
| ML7xx | Time correctness | `RuleCategory.TIME_CORRECTNESS` |

Pick the next unused code in the appropriate range.

---

## The rule contract

Every rule file must:

1. Live at `src/ml_lints/rules/<code>.py` (e.g. `ml150.py`).
2. Define exactly one class decorated with `@register`.
3. Provide a clear rationale in the class docstring. This is used for documentation and CLI help.
4. Declare these four mandatory metadata fields and two example fields:

```python
code: ClassVar[RuleCode] = RuleCode.ML150
category: ClassVar[RuleCategory] = RuleCategory.RETURN_TYPES
summary: ClassVar[str] = "One-line description for the README table"
suggestion: ClassVar[str] = "What the author should do instead"

# Must trigger at least one violation of this rule
bad_example: ClassVar[str] = \"\"\"
def get_data() -> dict: ...
\"\"\"

# Must trigger zero violations of ANY rule
good_examples: ClassVar[list[str]] = [
    \"\"\"
@dataclass(frozen=True)
class Data: ...
\"\"\"
]
```

If your rule scans string/comment *content* rather than AST structure (as ML500 and
ML501 do), its own `bad_example` will trigger the rule when the rule's own module is
linted — that's the point of the example, not a bug to work around by rewording it away.
Add `# ml-lints: noqa: <code>` at the top of the file (see README's "Suppressing a rule
for a whole file") rather than trying to dodge the trigger.

5. Emit violations **only** via `self.report()` — never by appending to `self.violations` directly.
5. **Not recurse** inside hook methods — the runner handles tree traversal.

`just new-rule` handles adding `RuleCode.ML150` to the enum in `violation.py` automatically. The file is auto-discovered at import time via `pkgutil.iter_modules`.

---

## Hook methods

Rules use `enter_<NodeType>` / `leave_<NodeType>` hooks, **not** `ast.NodeVisitor.visit_*`. The runner calls these as it walks the AST once.

```python
def enter_FunctionDef(self, node: ast.FunctionDef) -> None:
    # called when the walker enters a FunctionDef
    # inspect node here; call self.report() if violated
    # do NOT recurse — no self.generic_visit(), no ast.walk()

def leave_FunctionDef(self, node: ast.FunctionDef) -> None:
    # called after all children of node have been visited
    # use this for state cleanup (e.g. decrementing a depth counter)
```

`enter_*` and `leave_*` are symmetric. Use `leave_*` whenever you need to clean up state pushed in `enter_*`.

### Async functions

Async functions are a separate node type (`ast.AsyncFunctionDef`). If your rule applies to both, alias the hook methods:

```python
enter_AsyncFunctionDef = enter_FunctionDef  # type: ignore[assignment]
leave_AsyncFunctionDef = leave_FunctionDef  # type: ignore[assignment]
```

---

## File-level rules (ML000 is the one exception)

Every rule above assumes the file parsed: `check_file` builds one AST, then dispatches
`enter_*`/`leave_*` hooks to every registered rule over that single tree. A file that
cannot be decoded or parsed produces no tree, so nothing in that model can express
"this file itself is the problem" — there is nothing to walk.

`ML000` (`src/ml_lints/rules/ml000_file_integrity.py`) is that one exception. It is
still a normal `@register`-decorated `Rule` with the usual metadata (`code`, `category`,
`summary`, `suggestion`, `bad_example`, `good_examples`) — so `--explain`, the README
table, and `--select`/`--ignore` all treat it like any other rule — but it defines no
`enter_*`/`leave_*` hooks. It is inert during a normal walk; instead, `check_paths`
catches `check_file`'s `OSError` / `SyntaxError` / `UnicodeDecodeError` and constructs
its `Violation` directly, bypassing the AST dispatch entirely.

One consequence: the generic `bad_example` harness in `tests/test_rule_examples.py`
writes the example as UTF-8 text, so it can only exercise the `SyntaxError` branch (a
snippet with a genuine syntax error). It cannot exercise the `UnicodeDecodeError` or
`OSError` branches — those need dedicated tests in `tests/rules/test_ml000.py` that
write raw bytes or point at a path that cannot be opened.

Do not use ML000 as a precedent for a new rule that merely wants to skip its own
AST walk — it exists solely because there is no tree to walk. Every other rule must
use `enter_*`/`leave_*` hooks as described above.

`ML001` (`src/ml_lints/rules/ml001_utf8_clean.py`) is a normal AST-walking rule — it
does get a tree, since the file parsed — but it's still a whole-file property: it
fires once, from `enter_Module`, checking `CheckContext.encoding` (the codec
`tokenize.open()` actually used) rather than any node's structure. Its trigger is a
PEP 263 declaration or a UTF-8 BOM, which PEP 263 only recognises on the file's first
two physical lines — so the shared `PRELUDE` in `test_rule_examples.py`, which is
always prepended ahead of `bad_example`, would put that content past line 2 and the
example could never fire. Set `uses_prelude: ClassVar[bool] = False` on a rule like
this to have the harness test its `bad_example`/`good_examples` standalone instead.

---

## Tracking function nesting depth

Some rules only apply to top-level functions (e.g. return-type rules ignore inner/nested functions). Track depth yourself — the base class does not do it automatically:

```python
def __init__(self, context: CheckContext) -> None:
    super().__init__(context)
    self._function_depth: int = 0


def enter_FunctionDef(self, node: ast.FunctionDef) -> None:
    if self._function_depth == 0:
        # only fires for top-level functions
        ...
    self._function_depth += 1


def leave_FunctionDef(self, node: ast.FunctionDef) -> None:
    self._function_depth -= 1


enter_AsyncFunctionDef = enter_FunctionDef  # type: ignore[assignment]
leave_AsyncFunctionDef = leave_FunctionDef  # type: ignore[assignment]
```

---

## Emitting violations

Call `self.report()` — it handles noqa suppression automatically:

```python
self.report(
    node.lineno,
    node.col_offset + 1,
    f"Function '{node.name}' does something bad",
)
```

For multi-line annotations where the `# noqa` comment may appear on a different line than the violation, pass explicit `noqa_lines`:

```python
self.report(
    finding.line,
    finding.col,
    message,
    noqa_lines=list(range(annotation_start, annotation_end + 1)),
)
```

**Never** call `has_noqa()` directly — use `self.report()`.

---

## Using the shared type analyzer

For any rule that needs to determine whether a type annotation is "forbidden" (bare dict, bare tuple, dict of primitives, etc.), use `ForbiddenTypeAnalyzer` from `ml_lints.analyzers.forbidden_types`. Do not re-implement the analysis.

```python
from ml_lints.analyzers.forbidden_types import ForbiddenTypeAnalyzer

analyzer = ForbiddenTypeAnalyzer()
analyzer.analyze(node)  # node is an ast.expr (e.g. a return annotation)
findings = analyzer.findings  # list[ForbiddenTypeFinding]
```

Each `ForbiddenTypeFinding` has `.code` (e.g. `"ML102"`), `.line`, and `.col`. Consumers use it in two ways:

- **ML100-104**: filter findings by `.code == self.code` and report each one.
- **ML105, ML201**: use `bool(analyzer.findings)` as a yes/no signal that the annotation is forbidden.

---

## Testing requirements

Every rule needs a test file at `tests/rules/test_<code>.py` with at minimum:

| Test | What it checks |
|------|----------------|
| Positive | A snippet that **should** trigger the rule |
| Negative | A valid snippet that **must not** be flagged |
| noqa suppression | The rule is silenced by `# noqa: <CODE>` |

Use the shared helpers from `tests/conftest.py`:

```python
from tests.conftest import check, codes


def test_something_flagged(tmp_path: Path) -> None:
    violations = check("def foo() -> dict: ...\n", tmp_path)
    assert codes(violations) == ["ML100"]
```

`check(code, tmp_path)` writes the snippet to a temp file and runs the full runner against it (all registered rules). Assert on the specific codes you expect — do not assume other rules are silent.

---

## Checking a rule against real code

Unit tests prove a rule fires on the snippet you wrote for it. They cannot tell you
how often it fires on code nobody wrote for it — and a rule with a high false-positive
rate is worse than no rule, because people learn to ignore it.

Before shipping a new rule, or widening an existing one, sweep it across a corpus of
Python checkouts outside this repo:

```sh
just corpus-lint ML701                    # one rule
just corpus-lint                          # every rule
just corpus-lint --no-third-party ML701   # one rule, over the projects' own source only
```

The corpus is each project's own source, meaning the files git tracks, plus the packages in
its virtualenv. Third-party code is swept by default because it is the code least like your
own, which makes it the harshest and most useful false-positive detector. Leave it out with
`--no-third-party` when the question is how noisy a rule is on your own projects: the hit
rate over everything mostly describes other people's code.

Over about 2,000 own files and 42,000 third-party ones, with 8 workers, one rule takes about
half a minute and every rule about two minutes. ML108 and ML109 take over a minute, because
they need an index of every project. Own source alone takes a few seconds. Name the rule you
are working on when you have one, because a report of one rule's findings is the one you can
actually read through.

This prints a per-rule hit count and rate, a spread of sampled findings with their
source lines, and writes the complete set to `.corpus-out/latest.txt`. Read the samples
and judge each one: a true positive is code you would actually want changed, a false
positive is the rule misfiring.

When you are **changing** a rule that already fires, the useful question is not what it
finds but what your change changed:

```sh
just corpus-diff ML701
```

That sweeps twice — once with HEAD's copy of the rule, once with your working tree —
and reports only the findings that appeared, disappeared, or were reworded. HEAD is
swept in a temporary git worktree, so your uncommitted work is never touched.

### Setting up the corpus

The corpus lives in sibling checkouts, which not every machine has, so its location is
per-machine and not committed:

```sh
cp .corpus.toml.example .corpus.toml
```

Then edit the roots. Each root is one project, indexed independently — do not point a
root at a directory that merely contains several checkouts, or cross-module NewType
resolution (ML108, ML109) will resolve across projects that never import each other.

A root must be a git checkout. Linked worktrees inside it are never swept: they are copies
of the project, and a second copy of every module makes imports ambiguous, which silences
ML108 and ML109. A third-party file that several virtualenvs share is checked once, except by
those two rules, whose findings depend on the project around the file.

Set `include-venvs = false` to leave third-party code out of every sweep, as
`--no-third-party` does for one.

Neither recipe is a gate. They depend on checkouts outside this repo, so `just precommit`
and CI do not call them, and neither fails on findings — findings are the point.

---

## README table

The rules table in `README.md` is generated automatically from the `summary` and `suggestion` fields on each rule class. It is regenerated during `just precommit` (auto-staged). You can also regenerate manually:

```sh
just docs-rules
```

Do not edit the table by hand — your changes will be overwritten.

---

## Complete example

A minimal rule that flags functions returning `list` at the top level:

```python
"""ML150 — function returns a bare list.

`list` with no type parameter gives callers no information about element type.
Use a typed list[T] or a custom collection instead.
"""

from __future__ import annotations

import ast
from typing import ClassVar

from ml_lints.rules import CheckContext, Rule, RuleCategory, RuleCode, register


@register
class ML150(Rule):
    code: ClassVar[RuleCode] = RuleCode.ML150
    category: ClassVar[RuleCategory] = RuleCategory.RETURN_TYPES
    summary: ClassVar[str] = "Function returns a bare `list`"
    suggestion: ClassVar[str] = "Use `list[T]` with an explicit element type"

    def __init__(self, context: CheckContext) -> None:
        super().__init__(context)
        self._function_depth: int = 0

    def enter_FunctionDef(self, node: ast.FunctionDef) -> None:
        if self._function_depth == 0 and node.returns is not None:
            if isinstance(node.returns, ast.Name) and node.returns.id == "list":
                self.report(
                    node.returns.lineno,
                    node.returns.col_offset + 1,
                    f"Function '{node.name}' returns bare list; use list[T] instead",
                )
        self._function_depth += 1

    def leave_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function_depth -= 1

    enter_AsyncFunctionDef = enter_FunctionDef  # type: ignore[assignment]
    leave_AsyncFunctionDef = leave_FunctionDef  # type: ignore[assignment]
```
